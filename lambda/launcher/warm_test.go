package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
)

const runMain = "LAUNCHER_TEST_RUN_MAIN"

func TestMain(m *testing.M) {
	if os.Getenv(runMain) != "" {
		main()
		return
	}
	os.Exit(m.Run())
}

type functionRig struct {
	mu                         sync.Mutex
	startupCalls, requestCalls []string
	warmed                     []string
	reused                     int
	polled                     bool
	warming                    http.HandlerFunc
	answered                   chan []byte
}

func (f *functionRig) aws(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	r.Body = io.NopCloser(bytes.NewReader(body))
	_ = r.ParseForm()
	var parameter struct{ Name string }
	_ = json.Unmarshal(body, &parameter)
	_, operation, isSSM := strings.Cut(r.Header.Get("X-Amz-Target"), ".")
	call := operation + " " + parameter.Name
	if !isSSM {
		call = r.Form.Get("Action") + " " + r.Form.Get("InstanceId.1")
	}
	f.mu.Lock()
	warming := f.warming
	if f.polled {
		f.requestCalls = append(f.requestCalls, call)
		if slices.Contains(f.warmed, r.RemoteAddr) {
			f.reused++
		}
		warming = nil
	} else {
		f.startupCalls = append(f.startupCalls, call)
		f.warmed = append(f.warmed, r.RemoteAddr)
	}
	f.mu.Unlock()
	if warming != nil {
		warming(w, r)
		return
	}
	if isSSM {
		w.Header().Set("Content-Type", "application/x-amz-json-1.1")
		fmt.Fprint(w, `{"Parameter":{"Value":"{}"}}`)
		return
	}
	fmt.Fprint(w, `<DescribeInstancesResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"><reservationSet>`)
	for i := 1; r.Form.Has(fmt.Sprint("InstanceId.", i)); i++ {
		fmt.Fprintf(w, `<item><instancesSet><item><instanceId>%s</instanceId><instanceState><code>80</code><name>stopped</name></instanceState></item></instancesSet></item>`, r.Form.Get(fmt.Sprint("InstanceId.", i)))
	}
	fmt.Fprint(w, `</reservationSet></DescribeInstancesResponse>`)
}

func (f *functionRig) runtime(w http.ResponseWriter, r *http.Request) {
	if !strings.HasSuffix(r.URL.Path, "/invocation/next") {
		body, _ := io.ReadAll(r.Body)
		w.WriteHeader(http.StatusAccepted)
		f.answered <- body
		return
	}
	f.mu.Lock()
	first := !f.polled
	f.polled = true
	f.mu.Unlock()
	if !first {
		<-r.Context().Done()
		return
	}
	w.Header().Set("Lambda-Runtime-Aws-Request-Id", "first")
	w.Header().Set("Lambda-Runtime-Deadline-Ms", fmt.Sprint(time.Now().Add(time.Minute).UnixMilli()))
	fmt.Fprint(w, `{"version":"2.0","rawPath":"/server","requestContext":{"http":{"method":"GET","path":"/server"}}}`)
}

func (f *functionRig) command(t *testing.T, overrides ...string) (*exec.Cmd, *bytes.Buffer) {
	t.Helper()
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "adapter"), 0o700); err != nil {
		t.Fatal(err)
	}
	for _, name := range adapterFiles {
		data := "# " + name
		if name == "server.json" {
			data = testContent
		}
		if err := os.WriteFile(filepath.Join(root, "adapter", name), []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	aws := httptest.NewServer(http.HandlerFunc(f.aws))
	t.Cleanup(aws.Close)
	binary, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	command := exec.Command(binary)
	command.Env = []string{
		runMain + "=1", "LAMBDA_TASK_ROOT=" + root, "AWS_ENDPOINT_URL=" + aws.URL, "AWS_REGION=us-west-2",
		"AWS_ACCESS_KEY_ID=test", "AWS_SECRET_ACCESS_KEY=test", "AWS_EC2_METADATA_DISABLED=true",
		"AWS_CONFIG_FILE=" + os.DevNull, "AWS_SHARED_CREDENTIALS_FILE=" + os.DevNull,
	}
	value := environment(nil)
	for _, name := range []string{"WORLDS", "MODS_PARAMETER", "ALLOWLIST_PARAMETER", "OPERATORS_PARAMETER", "BACKUP_BUCKET", "BEDROCK_PORT", "CLOUDFLARE_ZONE_ID", "CLOUDFLARE_TOKEN_PARAMETER"} {
		command.Env = append(command.Env, name+"="+value(name))
	}
	command.Env = append(command.Env, overrides...)
	var logged bytes.Buffer
	command.Stderr = &logged
	return command, &logged
}

func TestTheFunctionWarmsUpOnceAndServesWhateverAWSAnswered(t *testing.T) {
	const private = "arn:aws:sts::123456789012:assumed-role/private"
	for name, tc := range map[string]struct {
		warming http.HandlerFunc
		logged  []string
	}{
		"answered": {},
		// The SDK would try a 500 three times.
		"refused": {
			warming: func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(http.StatusInternalServerError)
				if r.Header.Get("X-Amz-Target") != "" {
					fmt.Fprint(w, `{"__type":"InternalServerError","message":"`+private+`"}`)
					return
				}
				fmt.Fprint(w, `<Response><Errors><Error><Code>InternalError</Code><Message>`+private+`</Message></Error></Errors></Response>`)
			},
			logged: []string{`"service":"ec2","aws_code":"InternalError","timed_out":false`, `"service":"ssm","aws_code":"InternalServerError","timed_out":false`},
		},
		"hung": {
			warming: func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() },
			logged:  []string{`"service":"ec2","aws_code":"","timed_out":true`, `"service":"ssm","aws_code":"","timed_out":true`},
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			f := &functionRig{warming: tc.warming, answered: make(chan []byte, 1)}
			runtime := httptest.NewServer(http.HandlerFunc(f.runtime))
			t.Cleanup(runtime.Close)
			command, logged := f.command(t, "AWS_LAMBDA_FUNCTION_NAME=launcher", "AWS_LAMBDA_RUNTIME_API="+strings.TrimPrefix(runtime.URL, "http://"))
			if err := command.Start(); err != nil {
				t.Fatal(err)
			}
			var answer []byte
			select {
			case answer = <-f.answered:
			case <-time.After(20 * time.Second):
			}
			_ = command.Process.Kill()
			_ = command.Wait()

			var response struct {
				StatusCode int
				Body       string
			}
			var body ServerStatus
			if json.Unmarshal(answer, &response) != nil || json.Unmarshal([]byte(response.Body), &body) != nil {
				t.Fatalf("answer %q, log %s", answer, logged)
			}
			if response.StatusCode != 200 || len(body.Worlds) != 2 || body.Worlds[0].State != Stopped || body.Worlds[1].State != Stopped {
				t.Fatalf("%d %s", response.StatusCode, response.Body)
			}
			slices.Sort(f.startupCalls)
			if want := []string{"DescribeInstances " + hostID, "GetParameter " + stateName}; !slices.Equal(f.startupCalls, want) {
				t.Fatalf("warmed up with %q, want %q", f.startupCalls, want)
			}
			if !slices.Contains(f.requestCalls, "GetParameter "+stateName) || !slices.ContainsFunc(f.requestCalls, func(call string) bool { return strings.HasPrefix(call, "DescribeInstances ") }) {
				t.Fatalf("answered from %q", f.requestCalls)
			}
			if len(tc.logged) == 0 && f.reused == 0 {
				t.Fatal("the first request opened connections of its own")
			}
			for _, want := range tc.logged {
				if !strings.Contains(logged.String(), want) {
					t.Fatalf("log %s lacks %s", logged, want)
				}
			}
			if strings.Contains(logged.String(), private) || (len(tc.logged) == 0 && logged.Len() != 0) {
				t.Fatalf("log %s", logged)
			}
		})
	}
}

type hungAWS struct {
	EC2API
	SSMAPI
}

func (hungAWS) DescribeInstances(ctx context.Context, _ *ec2.DescribeInstancesInput, _ ...func(*ec2.Options)) (*ec2.DescribeInstancesOutput, error) {
	<-ctx.Done()
	return nil, ctx.Err()
}

func (hungAWS) GetParameter(ctx context.Context, _ *ssm.GetParameterInput, _ ...func(*ssm.Options)) (*ssm.GetParameterOutput, error) {
	<-ctx.Done()
	return nil, ctx.Err()
}

func TestAHungWarmUpEndsAfterOneSecond(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(ec2types.InstanceStateNameStopped, 0)
		r.launcher.EC2, r.launcher.SSM = hungAWS{}, hungAWS{}
		started := time.Now()
		r.launcher.Warm(context.Background())
		if took := time.Since(started); took != time.Second {
			t.Fatalf("the two reads took %s together, want 1s", took)
		}
	})
}

func TestTheLocalServerDoesNotWarmUp(t *testing.T) {
	f := &functionRig{}
	const invalidListenAddress = "127.0.0.1:-1"
	command, logged := f.command(t, "LAUNCHER_ADDR="+invalidListenAddress)
	var exited *exec.ExitError
	if err := command.Run(); !errors.As(err, &exited) || !strings.Contains(logged.String(), `"msg":"listening"`) {
		t.Fatalf("err=%v log %s", err, logged)
	}
	if len(f.startupCalls) != 0 {
		t.Fatalf("called AWS with %q", f.startupCalls)
	}
}
