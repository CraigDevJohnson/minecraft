package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	ssmtypes "github.com/aws/aws-sdk-go-v2/service/ssm/types"
	"github.com/aws/smithy-go"
)

const (
	hostID        = "i-0123456789abcdef0"
	stateName     = "/minecraft-test/launcher/worlds/survival/state"
	idleStateName = "/minecraft-test/idle-stop/worlds/survival/state"
	address       = "203.0.113.10"
	commandID     = "11111111-2222-3333-4444-555555555555"
	// startCommand starts the survival world with no mod on, nobody on the allowlist and no operator: W10= is []
	// in base64.
	startCommand = `allowlist="$(mktemp)"` + "\n" + `ops="$(mktemp)"` + "\n" + `trap 'rm -f "$allowlist" "$ops"' EXIT` + "\n" +
		`printf '%s' 'W10=' | base64 -d > "$allowlist"` + "\n" +
		`printf '%s' 'W10=' | base64 -d > "$ops"` + "\n" +
		remoteCommand + ` start survival --mods= --allowlist-file "$allowlist" --ops-file "$ops"`
)

var now = time.Date(2026, 10, 11, 16, 0, 0, 0, time.UTC)

func init() { pollEvery = time.Millisecond }

type fakeEC2 struct {
	mu              sync.Mutex
	host            string                       // the one host it describes, starts and stops
	states          []ec2types.InstanceStateName // successive DescribeInstances answers; the last repeats
	launch          time.Time
	ip              string
	err             error
	startErr        error
	stopErr         error
	starts          int
	stops           int
	singleHostCalls int
	// onDescribe runs each time the host is described, before the answer.
	onDescribe func()
	// onStop runs at each StopInstances.
	onStop func()
	// onStart runs at each StartInstances.
	onStart func()
}

func (f *fakeEC2) DescribeInstances(context.Context, *ec2.DescribeInstancesInput, ...func(*ec2.Options)) (*ec2.DescribeInstancesOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.singleHostCalls++
	instance, err := f.describe()
	if err != nil {
		return nil, err
	}
	return &ec2.DescribeInstancesOutput{Reservations: []ec2types.Reservation{{Instances: []ec2types.Instance{instance}}}}, nil
}

func (f *fakeEC2) describe() (ec2types.Instance, error) {
	if f.onDescribe != nil {
		f.onDescribe()
	}
	if f.err != nil {
		return ec2types.Instance{}, f.err
	}
	state := f.states[0]
	if len(f.states) > 1 {
		f.states = f.states[1:]
	}
	instance := ec2types.Instance{InstanceId: aws.String(f.host), State: &ec2types.InstanceState{Name: state}}
	if state == ec2types.InstanceStateNameRunning || state == ec2types.InstanceStateNamePending || state == ec2types.InstanceStateNameStopped {
		instance.LaunchTime = aws.Time(f.launch)
	}
	if state == ec2types.InstanceStateNameRunning {
		instance.PublicIpAddress = aws.String(f.ip)
	}
	return instance, nil
}

func (f *fakeEC2) StartInstances(_ context.Context, input *ec2.StartInstancesInput, _ ...func(*ec2.Options)) (*ec2.StartInstancesOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(input.InstanceIds) != 1 || input.InstanceIds[0] != f.host {
		panic("started another host")
	}
	f.starts++
	if f.onStart != nil {
		f.onStart()
	}
	return &ec2.StartInstancesOutput{}, f.startErr
}

func (f *fakeEC2) StopInstances(_ context.Context, input *ec2.StopInstancesInput, _ ...func(*ec2.Options)) (*ec2.StopInstancesOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(input.InstanceIds) != 1 || input.InstanceIds[0] != f.host {
		panic("stopped another host")
	}
	f.stops++
	if f.onStop != nil {
		f.onStop()
	}
	return &ec2.StopInstancesOutput{}, f.stopErr
}

type fakeSSM struct {
	mu         sync.Mutex
	host       string   // the one host it sends commands to
	writable   []string // the parameters its owner may write
	params     map[string]string
	reads      []string
	getErr     error
	putErr     error
	sendErr    error
	puts       int
	online     []bool // successive SSM ping answers; the last repeats
	commands   []string
	limits     []string                         // each command's executionTimeout
	invocation []ssm.GetCommandInvocationOutput // successive answers; the last repeats
	// onInvocation runs at each GetCommandInvocation, before its answer.
	onInvocation func()
	// onGet runs at each GetParameter, before its answer, and an error it returns is the answer.
	onGet func() error
}

func (f *fakeSSM) GetParameter(_ context.Context, input *ssm.GetParameterInput, _ ...func(*ssm.Options)) (*ssm.GetParameterOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.reads = append(f.reads, aws.ToString(input.Name))
	if f.getErr != nil {
		return nil, f.getErr
	}
	if f.onGet != nil {
		if err := f.onGet(); err != nil {
			return nil, err
		}
	}
	value, ok := f.params[aws.ToString(input.Name)]
	if !ok {
		return nil, &ssmtypes.ParameterNotFound{}
	}
	return &ssm.GetParameterOutput{Parameter: &ssmtypes.Parameter{Value: aws.String(value)}}, nil
}

func (f *fakeSSM) PutParameter(_ context.Context, input *ssm.PutParameterInput, _ ...func(*ssm.Options)) (*ssm.PutParameterOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.puts++
	if f.putErr != nil {
		return nil, f.putErr
	}
	if !slices.Contains(f.writable, aws.ToString(input.Name)) {
		panic("wrote a parameter that is not its own")
	}
	if len(aws.ToString(input.Value)) > 4096 {
		return nil, &smithy.GenericAPIError{Code: "ValidationException", Message: "Standard tier parameters support a maximum parameter value of 4096 characters."}
	}
	f.params[aws.ToString(input.Name)] = aws.ToString(input.Value)
	return &ssm.PutParameterOutput{}, nil
}

func (f *fakeSSM) SendCommand(_ context.Context, input *ssm.SendCommandInput, _ ...func(*ssm.Options)) (*ssm.SendCommandOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if aws.ToString(input.DocumentName) != "AWS-RunShellScript" || len(input.InstanceIds) != 1 || input.InstanceIds[0] != f.host {
		panic("sent a command to another host or document")
	}
	f.commands = append(f.commands, input.Parameters["commands"]...)
	f.limits = append(f.limits, input.Parameters["executionTimeout"]...)
	if f.sendErr != nil {
		return nil, f.sendErr
	}
	return &ssm.SendCommandOutput{Command: &ssmtypes.Command{CommandId: aws.String(commandID)}}, nil
}

func (f *fakeSSM) GetCommandInvocation(context.Context, *ssm.GetCommandInvocationInput, ...func(*ssm.Options)) (*ssm.GetCommandInvocationOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.onInvocation != nil {
		f.onInvocation()
	}
	if len(f.invocation) == 0 {
		return nil, &ssmtypes.InvocationDoesNotExist{}
	}
	answer := f.invocation[0]
	if len(f.invocation) > 1 {
		f.invocation = f.invocation[1:]
	}
	return &answer, nil
}

func (f *fakeSSM) DescribeInstanceInformation(context.Context, *ssm.DescribeInstanceInformationInput, ...func(*ssm.Options)) (*ssm.DescribeInstanceInformationOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	online := len(f.online) > 0 && f.online[0]
	if len(f.online) > 1 {
		f.online = f.online[1:]
	}
	if !online {
		return &ssm.DescribeInstanceInformationOutput{}, nil
	}
	return &ssm.DescribeInstanceInformationOutput{InstanceInformationList: []ssmtypes.InstanceInformation{{InstanceId: aws.String(f.host), PingStatus: ssmtypes.PingStatusOnline}}}, nil
}

type rig struct {
	ec2      *fakeEC2
	ssm      *fakeSSM
	launcher *Launcher
	logged   *bytes.Buffer
	gameUp   bool
	players  int
	pinged   []string
	// mods are the mods that are on for the world, and whitelist and ops the allowlist and operators its starts
	// carry.
	mods          []string
	whitelist     string
	ops           string
	dnsErr        error
	pointedAt     []string
	followUps     int
	followErr     error
	followUpStops int
	followStopErr error
}

// newRig is the survival world on its own host.
func newRig(state ec2types.InstanceStateName, launchedAgo time.Duration) *rig {
	return newWorldRig("survival", "Survival", hostID, state, launchedAgo)
}

// newWorldRig is one world's Launcher with a host, a hostname and a record of its own.
func newWorldRig(world, name, host string, state ec2types.InstanceStateName, launchedAgo time.Duration) *rig {
	record := "/minecraft-test/launcher/worlds/" + world + "/state"
	log, logged := quiet()
	r := &rig{
		logged:    logged,
		ec2:       &fakeEC2{host: host, states: []ec2types.InstanceStateName{state}, launch: now.Add(-launchedAgo), ip: address},
		ssm:       &fakeSSM{host: host, writable: []string{record}, params: map[string]string{record: "{}"}},
		whitelist: "[]",
		ops:       "[]",
	}
	r.launcher = &Launcher{
		Log:    log,
		Config: Config{HostID: host, Instance: world, ServerName: name, PublicHostname: world + ".mc.example.com", BedrockPort: 19132, StateParameter: record},
		EC2:    r.ec2,
		SSM:    r.ssm,
		Ping: func(_ context.Context, target string) (int, error) {
			r.pinged = append(r.pinged, target)
			if r.gameUp {
				return r.players, nil
			}
			return 0, errors.New("no answer")
		},
		PointDNS: func(_ context.Context, target string) error {
			r.pointedAt = append(r.pointedAt, target)
			return r.dnsErr
		},
		FollowUp:     func(context.Context) error { r.followUps++; return r.followErr },
		FollowUpStop: func(context.Context) error { r.followUpStops++; return r.followStopErr },
		CheckArchive: func(context.Context, string) error { return nil },
		Mods:         func(context.Context) ([]string, error) { return r.mods, nil },
		Whitelist:    func(context.Context) ([]byte, error) { return []byte(r.whitelist), nil },
		Ops:          func(context.Context) ([]byte, error) { return []byte(r.ops), nil },
		Now:          func() time.Time { return now },
	}
	return r
}

func (r *rig) setSession(t *testing.T, session Session) {
	t.Helper()
	encoded, err := json.Marshal(session)
	if err != nil {
		t.Fatal(err)
	}
	r.ssm.params[r.launcher.Config.StateParameter] = string(encoded)
}

func (r *rig) session(t *testing.T) Session {
	t.Helper()
	var session Session
	if err := json.Unmarshal([]byte(r.ssm.params[r.launcher.Config.StateParameter]), &session); err != nil {
		t.Fatal(err)
	}
	return session
}

func TestStatusFollowsTheHost(t *testing.T) {
	for _, tc := range []struct {
		host ec2types.InstanceStateName
		want string
	}{
		{ec2types.InstanceStateNameStopped, Stopped},
		{ec2types.InstanceStateNamePending, Starting},
		{ec2types.InstanceStateNameStopping, Stopping},
		{ec2types.InstanceStateNameShuttingDown, Stopping},
		{ec2types.InstanceStateNameTerminated, Unknown},
	} {
		r := newRig(tc.host, time.Hour)
		status, err := r.launcher.Status(context.Background())
		if err != nil || status.State != tc.want {
			t.Fatalf("%s: state=%s err=%v", tc.host, status.State, err)
		}
		if len(r.pinged) != 0 {
			t.Fatalf("%s: pinged a host that is not running", tc.host)
		}
	}
}

func (r *rig) warmAfterStop(t *testing.T) {
	t.Helper()
	r.setSession(t, Session{RequestedAt: now.Add(-time.Minute), LaunchTime: now.Add(-time.Hour), Phase: Stopped, DNS: "current"})
	r.launcher.Warm(t.Context())
	r.ssm.reads = nil
}

func TestStatusConfirmsTheRecordWhenItChangesDuringTheHostRead(t *testing.T) {
	for _, tc := range []struct {
		name    string
		host    ec2types.InstanceStateName
		hostErr error
		before  Session
		after   Session
		want    string
		hidden  bool
	}{
		{
			name: "a retried start has reached EC2", host: ec2types.InstanceStateNamePending,
			before: Session{RequestedAt: now.Add(-3 * time.Minute), Phase: Failed},
			after:  Session{RequestedAt: now, Phase: Starting},
			want:   Starting,
		},
		{
			name: "a stop still owes DNS parking", host: ec2types.InstanceStateNameStopped,
			before: Session{RequestedAt: now, Phase: Stopping},
			after:  Session{RequestedAt: now, Phase: Stopping, DNS: "pending"},
			want:   Stopped, hidden: true,
		},
		{
			name: "a ready game stopped before DNS parking", host: ec2types.InstanceStateNameStopped,
			before: Session{RequestedAt: now, LaunchTime: now, Phase: Ready, DNS: "current"},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Stopping, DNS: "pending"},
			want:   Stopped, hidden: true,
		},
		{
			name: "a ready game stopped and parking failed", host: ec2types.InstanceStateNameStopped,
			before: Session{RequestedAt: now, LaunchTime: now, Phase: Ready, DNS: "current"},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Stopped, DNS: "failed"},
			want:   Stopped, hidden: true,
		},
		{
			name: "the first stop of a manual start is waiting for parking", host: ec2types.InstanceStateNameStopped,
			after: Session{RequestedAt: now, LaunchTime: now, Phase: Stopping, DNS: "pending"},
			want:  Stopped, hidden: true,
		},
		{
			name: "an earlier launch was parked but this one was not", host: ec2types.InstanceStateNameStopped,
			before: Session{RequestedAt: now.Add(-time.Hour), LaunchTime: now.Add(-time.Hour), Phase: Stopped, DNS: "current"},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Stopped, DNS: "failed"},
			want:   Stopped, hidden: true,
		},
		{
			name: "a repeated stop finished DNS parking", host: ec2types.InstanceStateNameStopped,
			before: Session{RequestedAt: now, Phase: Stopped, DNS: "failed"},
			after:  Session{RequestedAt: now, Phase: Stopped, DNS: "current"},
			want:   Stopped,
		},
		{
			name: "DNS failed as the game came up", host: ec2types.InstanceStateNameRunning,
			before: Session{RequestedAt: now, Phase: Starting},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Ready, DNS: "failed"},
			want:   Ready, hidden: true,
		},
		{
			name: "DNS failed before EC2 returned an error", hostErr: errors.New("host unavailable"),
			before: Session{RequestedAt: now, Phase: Starting},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Ready, DNS: "failed"},
			want:   Unknown, hidden: true,
		},
		{
			name: "a stop was accepted while the game answered", host: ec2types.InstanceStateNameRunning,
			before: Session{RequestedAt: now, LaunchTime: now, Phase: Ready, DNS: "current"},
			after:  Session{RequestedAt: now, LaunchTime: now, Phase: Stopping},
			want:   Stopping,
		},
		{
			name: "the first stop of a manually started game", host: ec2types.InstanceStateNameRunning,
			after: Session{RequestedAt: now, LaunchTime: now, Phase: Stopping},
			want:  Stopping,
		},
		{
			name: "a pending start failed", host: ec2types.InstanceStateNamePending,
			before: Session{RequestedAt: now, Phase: Starting},
			after:  Session{RequestedAt: now, Phase: Failed},
			want:   Failed,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(tc.host, 0)
			r.warmAfterStop(t)
			r.ec2.err = tc.hostErr
			r.gameUp = true
			r.setSession(t, tc.before)
			read := make(chan struct{})
			r.ssm.onGet = func() error {
				r.ssm.onGet = nil
				close(read)
				return nil
			}
			r.ec2.onDescribe = func() {
				select {
				case <-read:
				case <-time.After(5 * time.Second):
					t.Fatal("the record read did not start")
				}
				r.ssm.mu.Lock()
				defer r.ssm.mu.Unlock()
				r.setSession(t, tc.after)
			}
			status, err := r.launcher.Status(t.Context())
			if !errors.Is(err, tc.hostErr) || status.State != tc.want || (status.Connection.Java == nil) != tc.hidden || (status.Connection.Bedrock == nil) != tc.hidden {
				t.Fatalf("status %+v, err=%v", status, err)
			}
			if len(r.ssm.reads) != 2 {
				t.Fatalf("missed the confirmation read: %v", r.ssm.reads)
			}
			r.ec2.onDescribe = nil
			r.ssm.reads = nil
			_, _ = r.launcher.Status(t.Context())
			if len(r.ssm.reads) != 1 {
				t.Fatalf("kept guessing after the record changed: %v", r.ssm.reads)
			}
		})
	}
}

func TestStatusHidesTheAddressIfItCannotConfirmDNSParking(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.warmAfterStop(t)
	r.setSession(t, Session{RequestedAt: now, Phase: Stopping})
	unavailable := errors.New("cannot read the parking record")
	r.ssm.onGet = func() error {
		r.ssm.onGet = func() error { return unavailable }
		return nil
	}
	status, err := r.launcher.Status(t.Context())
	if !errors.Is(err, unavailable) || status.State != Unknown || status.Connection != (Connection{}) {
		t.Fatalf("status %+v, err=%v", status, err)
	}
}

func TestReadyOnlyWhenTheGameAnswers(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.gameUp = true
	status, err := r.launcher.Status(context.Background())
	if err != nil || status.State != Ready {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
	if strings.Join(r.pinged, ",") != address+":25565" {
		t.Fatalf("pinged %v", r.pinged)
	}
	want := Connection{Java: &Endpoint{Address: "survival.mc.example.com"}, Bedrock: &Endpoint{Address: "survival.mc.example.com", Port: 19132}}
	got, _ := json.Marshal(status.Connection)
	expected, _ := json.Marshal(want)
	if string(got) != string(expected) || status.Name != "Survival" {
		t.Fatalf("status %+v", status)
	}
}

func TestWorldIdleStopTime(t *testing.T) {
	const launch = `"launch_time":"2026-10-11T15:00:00Z"`
	const since = `"idle_since":"2026-10-11T19:10:00Z"`
	const idle = `{` + launch + `,` + since + `}`
	for _, tc := range []struct {
		name, minutes, record, state, want string
	}{
		{"empty", "30", idle, Ready, "2026-10-11T19:40:00Z"},
		{"other duration", "45", idle, Ready, "2026-10-11T19:55:00Z"},
		{"no duration", "", idle, Ready, ""},
		{"missing parameter", "30", "", Ready, ""},
		{"no marker", "30", `{` + launch + `}`, Ready, ""},
		{"bad time", "30", `{` + launch + `,"idle_since":"soon"}`, Ready, ""},
		{"wrong type", "30", `{` + launch + `,"idle_since":1}`, Ready, ""},
		{"before launch", "30", `{` + launch + `,"idle_since":"2026-10-11T14:00:00Z"}`, Ready, ""},
		{"future marker", "30", `{` + launch + `,"idle_since":"2026-10-11T20:00:00Z"}`, Ready, ""},
		{"different launch", "30", `{"launch_time":"2026-10-11T12:00:00Z",` + since + `}`, Ready, ""},
		{"invalid block", "30", `{` + launch + `,` + since + `,"blocked":true}`, Ready, ""},
		{"blocked", "30", `{` + launch + `,` + since + `,"blocked":"failed"}`, Ready, ""},
		{"draining", "30", `{` + launch + `,` + since + `,"drain_command_id":"x"}`, Stopping, ""},
		{"stopping", "30", `{` + launch + `,"idle_since":false,"stop_requested":true}`, Stopping, ""},
		{"bad drain state", "30", `{` + launch + `,` + since + `,"stop_requested":1}`, Unknown, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorlds(t)
			env, err := loadConfig(environment(map[string]string{"IDLE_MINUTES": tc.minutes}), w.worlds.Manifest)
			if err != nil {
				t.Fatal(err)
			}
			r := w.survival
			r.launcher.Config = env.Worlds[0]
			r.launcher.Now = func() time.Time { return time.Date(2026, 10, 11, 19, 15, 0, 0, time.UTC) }
			r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
			r.ec2.launch = now.Add(-time.Hour)
			r.gameUp = true
			if tc.record != "" {
				r.ssm.params[idleStateName] = tc.record
			}
			var describes int
			r.ec2.onDescribe = func() { describes++ }
			log, _ := quiet()
			server := &Server{Launcher: w.worlds, Log: log}
			check := func(state, want string) {
				t.Helper()
				code, body := serve(t, server, "GET", "/server")
				worlds, ok := body["worlds"].([]any)
				if code != 200 || !ok || len(worlds) != 2 {
					t.Fatalf("GET /server: got %d %v", code, body)
				}
				world := worlds[0].(map[string]any)
				got, present := world["idle_stop_at"]
				_, onOtherWorld := worlds[1].(map[string]any)["idle_stop_at"]
				_, players := world["players"]
				if body["idle_stop_at"] != got || onOtherWorld || players {
					t.Fatalf("unexpected world fields in %v", body)
				}
				if world["state"] != state || present != (want != "") || present && got != want {
					t.Fatalf("got %d %v, want %s with idle_stop_at %q", code, world, state, want)
				}
			}
			check(tc.state, tc.want)
			wantReads := []string{stateName, idleStateName}
			if describes != 1 || !slices.Equal(r.ssm.reads, wantReads) || tc.state == Ready && len(r.pinged) != 1 {
				t.Fatalf("describes=%d parameter reads=%v pings=%d", describes, r.ssm.reads, len(r.pinged))
			}
			if tc.want != "" {
				code, body := serve(t, server, "POST", "/server/start")
				if code != 200 || body["state"] != Ready || body["idle_stop_at"] != tc.want {
					t.Fatalf("repeated start: got %d %v, want idle_stop_at %q", code, body, tc.want)
				}
				r.players = 1
				check(Ready, "")
				r.gameUp = false
				check(Maintenance, "")
			}
		})
	}
}

func TestRunningHostWithoutGame(t *testing.T) {
	cases := []struct {
		name     string
		launched time.Duration
		session  *Session
		idle     string
		want     string
		// decided marks a restore record of this run, which decides before the game is asked.
		decided bool
	}{
		{name: "someone else's start is recent", launched: 2 * time.Minute, want: Starting},
		{name: "someone else's host runs on without a game", launched: time.Hour, want: Maintenance},
		{name: "our start is under way", launched: 3 * time.Minute, session: &Session{RequestedAt: now.Add(-4 * time.Minute), Phase: Starting}, want: Starting},
		{name: "our start ran past its deadline", launched: 20 * time.Minute, session: &Session{RequestedAt: now.Add(-21 * time.Minute), LaunchTime: now.Add(-20 * time.Minute), Phase: Starting}, want: Failed},
		{name: "our start failed", launched: 5 * time.Minute, session: &Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Failed}, want: Failed},
		{name: "our started game was stopped", launched: time.Hour, session: &Session{RequestedAt: now.Add(-61 * time.Minute), LaunchTime: now.Add(-time.Hour), Phase: Ready}, want: Maintenance},
		{name: "an old failure does not follow a later run", launched: time.Hour, session: &Session{RequestedAt: now.Add(-3 * time.Hour), Phase: Failed}, want: Maintenance},
		{name: "a failure tied to an earlier run does not follow", launched: 2 * time.Hour, session: &Session{RequestedAt: now.Add(-5 * time.Hour), LaunchTime: now.Add(-5 * time.Hour), Phase: Failed}, want: Maintenance},
		{name: "the idle stop is draining", launched: time.Hour, idle: `{"launch_time":"2026-10-11T15:00:00Z","drain_command_id":"x"}`, want: Stopping},
		{name: "the idle stop requested the EC2 stop", launched: time.Hour, idle: `{"launch_time":"2026-10-11T15:00:00Z","stop_requested":true}`, want: Stopping},
		{name: "an idle-stop drain of an earlier run", launched: time.Hour, idle: `{"launch_time":"2026-10-11T09:00:00Z","drain_command_id":"x"}`, want: Maintenance},
		{name: "our restore is under way", launched: 3 * time.Minute, session: &Session{RequestedAt: now.Add(-4 * time.Minute), Phase: Restoring, RestoreKey: archiveKey}, want: Starting, decided: true},
		{name: "our restore outlasts a start's deadline", launched: 30 * time.Minute, session: &Session{RequestedAt: now.Add(-31 * time.Minute), LaunchTime: now.Add(-30 * time.Minute), Phase: Restoring, RestoreKey: archiveKey, RestoreCommandID: commandID}, want: Starting, decided: true},
		{name: "our restore ran past its deadline", launched: 45 * time.Minute, session: &Session{RequestedAt: now.Add(-46 * time.Minute), LaunchTime: now.Add(-45 * time.Minute), Phase: Restoring, RestoreKey: archiveKey}, want: Failed, decided: true},
		{name: "our restore failed", launched: 10 * time.Minute, session: &Session{RequestedAt: now.Add(-11 * time.Minute), LaunchTime: now.Add(-10 * time.Minute), Phase: Failed, RestoreKey: archiveKey}, want: Failed, decided: true},
		{name: "a restore tied to an earlier run does not follow", launched: time.Hour, session: &Session{RequestedAt: now.Add(-5 * time.Minute), LaunchTime: now.Add(-3 * time.Hour), Phase: Restoring, RestoreKey: archiveKey}, want: Maintenance},
	}
	for _, tc := range cases {
		r := newRig(ec2types.InstanceStateNameRunning, tc.launched)
		if tc.session != nil {
			r.setSession(t, *tc.session)
		}
		if tc.idle != "" {
			r.launcher.Config.IdleStopStateParameter = idleStateName
			r.ssm.params[idleStateName] = tc.idle
		}
		status, err := r.launcher.Status(context.Background())
		if err != nil || status.State != tc.want {
			t.Fatalf("%s: state=%s err=%v", tc.name, status.State, err)
		}
		if wantPings := map[bool]int{true: 0, false: 2}[tc.idle != "" && tc.want == Stopping || tc.decided]; len(r.pinged) != wantPings {
			t.Fatalf("%s: pinged %d times, want %d", tc.name, len(r.pinged), wantPings)
		}
	}
}

func TestADrainIsStoppingWhileTheGameStillAnswers(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.gameUp = true
	r.launcher.Config.IdleStopStateParameter = idleStateName
	r.ssm.params[idleStateName] = `{"launch_time":"2026-10-11T15:00:00Z","drain_command_id":"x"}`
	status, err := r.launcher.Status(context.Background())
	if err != nil || status.State != Stopping {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
}

func TestUnknownKeepsAFailedDNSHidden(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, 5*time.Minute)
	r.setSession(t, Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Ready, DNS: "failed"})
	r.launcher.Config.IdleStopStateParameter = idleStateName
	r.ssm.params[idleStateName] = "not json"
	status, err := r.launcher.Status(context.Background())
	if err == nil || status.State != Unknown || status.Connection.Java != nil || status.Connection.Bedrock != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
}

func TestMissingIdleStopStateIsNotADrain(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.launcher.Config.IdleStopStateParameter = idleStateName
	status, err := r.launcher.Status(context.Background())
	if err != nil || status.State != Maintenance {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
}

func TestUnreadableAWSIsUnknown(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.ec2.err = errors.New("throttled")
	status, err := r.launcher.Status(context.Background())
	if err == nil || status.State != Unknown {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
	r = newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.ssm.getErr = errors.New("throttled")
	if status, err := r.launcher.Status(context.Background()); err == nil || status.State != Unknown {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
}

func TestFailedDNSHidesTheAddress(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, 5*time.Minute)
	r.gameUp = true
	r.setSession(t, Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Ready, DNS: "failed"})
	status, _ := r.launcher.Status(context.Background())
	if status.State != Ready || status.Connection.Java != nil || status.Connection.Bedrock != nil {
		t.Fatalf("status %+v", status)
	}
	// The next stopped host shows the address again: the hostname is fixed.
	r = newRig(ec2types.InstanceStateNameStopped, 0)
	r.setSession(t, Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Ready, DNS: "failed"})
	if status, _ := r.launcher.Status(context.Background()); status.Connection.Java == nil {
		t.Fatalf("status %+v", status)
	}
}

func TestNoHostIsNoServer(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.launcher.Config.HostID = ""
	if _, err := r.launcher.Status(context.Background()); !errors.Is(err, ErrNoServer) {
		t.Fatalf("err=%v", err)
	}
	if _, _, err := r.launcher.Start(context.Background()); !errors.Is(err, ErrNoServer) {
		t.Fatalf("err=%v", err)
	}
}

func TestStartAStoppedHost(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	status, started, err := r.launcher.Start(context.Background())
	if err != nil || !started || status.State != Starting {
		t.Fatalf("state=%s started=%v err=%v", status.State, started, err)
	}
	if r.ec2.starts != 1 || r.followUps != 1 {
		t.Fatalf("starts=%d followUps=%d", r.ec2.starts, r.followUps)
	}
	if session := r.session(t); session.Phase != Starting || !session.RequestedAt.Equal(now) || !session.LaunchTime.IsZero() {
		t.Fatalf("session %+v", session)
	}
}

func TestTwoStartsWhileTheHostIsStopped(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	other := Session{RequestedAt: now, Phase: Starting}
	reads := 0
	r.ssm.onGet = func() error {
		reads++
		if reads == 2 {
			r.setSession(t, other)
		}
		return nil
	}
	status, started, err := r.launcher.Start(t.Context())
	if err != nil || started || status.State != Starting {
		t.Fatalf("state=%s started=%v err=%v", status.State, started, err)
	}
	if r.ssm.puts != 0 || r.ec2.starts != 0 || r.followUps != 0 || r.session(t) != other {
		t.Fatalf("writes=%d starts=%d followUps=%d", r.ssm.puts, r.ec2.starts, r.followUps)
	}
}

func TestStartRecordsBeforeEC2(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ssm.putErr = errors.New("denied")
	if _, started, err := r.launcher.Start(context.Background()); err == nil || started || r.ec2.starts != 0 {
		t.Fatalf("started=%v starts=%d err=%v", started, r.ec2.starts, err)
	}
}

func TestStartRefusedByEC2FailsOnceTheHostStaysStopped(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ec2.startErr = &smithy.GenericAPIError{Code: "InsufficientInstanceCapacity"}
	status, started, err := r.launcher.Start(context.Background())
	// The refusal is counted, but one stale read can't prove no other start moved the host: the follow-up decides.
	if err == nil || !started || status.State != Starting || r.followUps != 1 || r.session(t).Phase != Starting {
		t.Fatalf("state=%s started=%v err=%v followUps=%d", status.State, started, err, r.followUps)
	}
	// A description lagging a start by seconds doesn't fail it.
	reads := 0
	r.launcher.Now = func() time.Time {
		reads++
		if reads > 3 {
			return now.Add(stoppedGrace)
		}
		return now
	}
	if err := r.launcher.FinishStart(context.Background()); err == nil || !strings.Contains(err.Error(), "did not start") {
		t.Fatalf("err=%v", err)
	}
	if reads <= 3 {
		t.Fatalf("failed after %d reads of the clock", reads)
	}
	if session := r.session(t); session.Phase != Failed || len(r.pointedAt) != 0 {
		t.Fatalf("session %+v pointed=%v", session, r.pointedAt)
	}
}

func TestAnOlderFollowUpThatCannotReadTheHostLeavesARetryAlone(t *testing.T) {
	r := finishRig(t)
	retry := Session{RequestedAt: now.Add(time.Minute), Phase: Starting}
	r.ec2.err = errors.New("throttled")
	r.ec2.onDescribe = func() { r.setSession(t, retry) }
	if err := r.launcher.FinishStart(context.Background()); err == nil {
		t.Fatal("no error")
	}
	if session := r.session(t); session != retry {
		t.Fatalf("session %+v", session)
	}
}

func TestASecondStartRefusedBecauseTheFirstWonKeepsTheStart(t *testing.T) {
	// Both requests saw the host stopped; EC2 refuses the second because the first moved it to pending.
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped, ec2types.InstanceStateNamePending}
	r.ec2.launch = now
	r.ec2.startErr = &smithy.GenericAPIError{Code: "IncorrectInstanceState"}
	status, started, err := r.launcher.Start(context.Background())
	// The start stands. Its follow-up is handed off again, since EC2 may have accepted this start and lost
	// the answer; a second follow-up repeats harmlessly.
	if err != nil || !started || status.State != Starting || r.followUps != 1 {
		t.Fatalf("state=%s started=%v err=%v followUps=%d", status.State, started, err, r.followUps)
	}
	if session := r.session(t); session.Phase != Starting {
		t.Fatalf("session %+v", session)
	}
}

func TestAStartWhoseAnswerWasLostStands(t *testing.T) {
	// No answer from EC2, and a description that may still be stale: the start may have been accepted.
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ec2.startErr = errors.New("connection reset")
	status, started, err := r.launcher.Start(context.Background())
	if err != nil || !started || status.State != Starting || r.followUps != 1 || r.session(t).Phase != Starting {
		t.Fatalf("state=%s started=%v err=%v followUps=%d", status.State, started, err, r.followUps)
	}
}

func TestAStartStuckPendingFailsAndCanBeRetried(t *testing.T) {
	r := newRig(ec2types.InstanceStateNamePending, 16*time.Minute)
	r.setSession(t, Session{RequestedAt: now.Add(-16 * time.Minute), Phase: Starting})
	if status, err := r.launcher.Status(context.Background()); err != nil || status.State != Failed {
		t.Fatalf("state=%s err=%v", status.State, err)
	}
	status, started, err := r.launcher.Start(context.Background())
	if err != nil || !started || status.State != Starting || r.followUps != 1 || r.ec2.starts != 0 {
		t.Fatalf("state=%s started=%v err=%v followUps=%d starts=%d", status.State, started, err, r.followUps, r.ec2.starts)
	}
	// Someone else's pending host is still just starting.
	r = newRig(ec2types.InstanceStateNamePending, 16*time.Minute)
	if status, _ := r.launcher.Status(context.Background()); status.State != Starting {
		t.Fatalf("state=%s", status.State)
	}
}

func TestARefusalMeetingAnotherMembersStartKeepsIt(t *testing.T) {
	// This request is throttled, but another Member's start moved the host on.
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped, ec2types.InstanceStateNamePending}
	r.ec2.launch = now
	r.ec2.startErr = &smithy.GenericAPIError{Code: "RequestLimitExceeded"}
	status, started, err := r.launcher.Start(context.Background())
	if err == nil || !started || status.State != Starting || r.session(t).Phase != Starting {
		t.Fatalf("state=%s started=%v err=%v", status.State, started, err)
	}
}

func TestUnreadableHostKeepsAFailedDNSHidden(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, 5*time.Minute)
	r.setSession(t, Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Ready, DNS: "failed"})
	r.ec2.err = errors.New("throttled")
	status, err := r.launcher.Status(context.Background())
	if err == nil || status.State != Unknown || status.Connection.Java != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
	if status, _, err := r.launcher.Start(context.Background()); err == nil || status.Connection.Java != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
}

func TestLostFollowUpStillReportsTheStart(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.followErr = errors.New("throttled")
	status, started, err := r.launcher.Start(context.Background())
	if err == nil || !started || status.State != Starting {
		t.Fatalf("state=%s started=%v err=%v", status.State, started, err)
	}
}

func TestStartIsIdempotent(t *testing.T) {
	for _, tc := range []struct {
		name    string
		host    ec2types.InstanceStateName
		gameUp  bool
		session *Session
		want    string
	}{
		{name: "pending", host: ec2types.InstanceStateNamePending, want: Starting},
		{name: "stopping", host: ec2types.InstanceStateNameStopping, want: Stopping},
		{name: "ready", host: ec2types.InstanceStateNameRunning, gameUp: true, want: Ready},
		{name: "our start under way", host: ec2types.InstanceStateNameRunning, session: &Session{RequestedAt: now.Add(-2 * time.Minute), LaunchTime: now.Add(-time.Minute), Phase: Starting}, want: Starting},
		{name: "maintenance", host: ec2types.InstanceStateNameRunning, want: Maintenance},
	} {
		r := newRig(tc.host, time.Hour)
		if tc.name == "our start under way" {
			r.ec2.launch = now.Add(-time.Minute)
		}
		r.gameUp = tc.gameUp
		if tc.session != nil {
			r.setSession(t, *tc.session)
		}
		status, started, err := r.launcher.Start(context.Background())
		if err != nil || started || status.State != tc.want || r.ec2.starts != 0 || r.followUps != 0 {
			t.Fatalf("%s: state=%s started=%v starts=%d followUps=%d err=%v", tc.name, status.State, started, r.ec2.starts, r.followUps, err)
		}
	}
}

func TestStartRetriesAFailedGameOnTheRunningHost(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, 5*time.Minute)
	r.setSession(t, Session{RequestedAt: now.Add(-6 * time.Minute), LaunchTime: now.Add(-5 * time.Minute), Phase: Failed})
	status, started, err := r.launcher.Start(context.Background())
	if err != nil || !started || status.State != Starting || r.ec2.starts != 0 || r.followUps != 1 {
		t.Fatalf("state=%s started=%v starts=%d followUps=%d err=%v", status.State, started, r.ec2.starts, r.followUps, err)
	}
	if session := r.session(t); session.Phase != Starting || !session.LaunchTime.Equal(now.Add(-5*time.Minute)) {
		t.Fatalf("session %+v", session)
	}
}

func success(output string) ssm.GetCommandInvocationOutput {
	return ssm.GetCommandInvocationOutput{Status: ssmtypes.CommandInvocationStatusSuccess, StandardOutputContent: aws.String(output)}
}

const readyOutput = `{"application": "running", "backup": "pending", "instance": "survival", "ready": true, "storage": {}}`

func finishRig(t *testing.T) *rig {
	r := newRig(ec2types.InstanceStateNameStopped, 0)
	r.ec2.launch = now.Add(30 * time.Second)
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped, ec2types.InstanceStateNamePending, ec2types.InstanceStateNameRunning}
	r.ssm.online = []bool{false, true}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{{Status: ssmtypes.CommandInvocationStatusInProgress}, success(readyOutput)}
	r.setSession(t, Session{RequestedAt: now, Phase: Starting})
	return r
}

func TestReadyReportsOnlyTheCurrentStartsKeptArchive(t *testing.T) {
	const key = "instances/survival/crafty/keep/" + archiveFile
	w := newWorlds(t)
	r := w.survival
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	r.ssm.online = []bool{true}
	r.setSession(t, Session{RequestedAt: now, LaunchTime: r.ec2.launch, Phase: Starting})
	r.gameUp = true
	log, _ := quiet()
	server := &Server{Launcher: w.worlds, Log: log}
	read := func() map[string]any {
		t.Helper()
		code, body := serve(t, server, "GET", "/server?world=survival")
		if code != 200 || body["state"] != Ready {
			t.Fatalf("%d %v", code, body)
		}
		return body
	}
	if status := read(); status["start_pending"] != true || status["kept_archive"] != nil {
		t.Fatalf("before SSM answered: %v", status)
	}
	if _, body := serve(t, server, "POST", "/server/start"); body["state"] != Ready || body["start_pending"] != true {
		t.Fatalf("already answering before SSM: %v", body)
	}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.Replace(readyOutput, "{", `{"detail":"private","kept_archive":"`+key+`",`, 1))}
	if err := r.launcher.FinishStart(t.Context()); err != nil {
		t.Fatal(err)
	}
	if status := read(); status["start_pending"] != nil || status["kept_archive"] != key || status["detail"] != nil || r.session(t).KeptArchive != key || strings.Contains(r.ssm.params[stateName], "private") {
		t.Fatalf("after SSM answered: %v", status)
	}
	if _, body := serve(t, server, "POST", "/server/start"); body["kept_archive"] != nil {
		t.Fatalf("unchanged start repeated the last result: %v", body)
	}
	r.ec2.launch = now.Add(time.Hour)
	if status := read(); status["kept_archive"] != nil {
		t.Fatalf("earlier run: %v", status)
	}
}

func TestInvalidKeptKeysAreNeverPublished(t *testing.T) {
	for _, key := range []string{archiveKey, "keep/" + archiveFile, "instances/creative/crafty/keep/" + archiveFile,
		"instances/survival/crafty/keep/keep/" + archiveFile, "instances/survival/crafty/keep/../" + archiveFile} {
		r := finishRig(t)
		r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.Replace(readyOutput, "{", `{"kept_archive":"`+key+`",`, 1))}
		if err := r.launcher.FinishStart(t.Context()); err == nil || strings.Contains(err.Error(), key) || r.session(t).KeptArchive != "" {
			t.Fatalf("%q: %v, session %+v", key, err, r.session(t))
		}
		session := r.session(t)
		session.Phase = Ready
		session.KeptArchive = key
		r.setSession(t, session)
		r.gameUp = true
		if status, err := r.launcher.Status(t.Context()); err != nil || status.State != Ready || status.KeptArchive != "" {
			t.Fatalf("%q: %v, status %+v", key, err, status)
		}
	}
}

func TestFinishStartRunsTheWorkstationSteps(t *testing.T) {
	r := finishRig(t)
	if err := r.launcher.FinishStart(context.Background()); err != nil {
		t.Fatal(err)
	}
	if strings.Join(r.pointedAt, ",") != address {
		t.Fatalf("DNS pointed at %v", r.pointedAt)
	}
	if strings.Join(r.ssm.commands, "|") != "set -eu\n"+startCommand {
		t.Fatalf("commands %v", r.ssm.commands)
	}
	session := r.session(t)
	if session.Phase != Ready || session.DNS != "current" || !session.LaunchTime.Equal(now.Add(30*time.Second)) || !session.RequestedAt.Equal(now) {
		t.Fatalf("session %+v", session)
	}
}

func readyWithDisk(percent int) string {
	return strings.Replace(readyOutput, "{}", fmt.Sprintf(`{"used_percent":%d}`, percent), 1)
}

func (r *rig) checkDiskLog(t *testing.T, world, percent string) {
	t.Helper()
	var reading struct {
		World       string          `json:"world"`
		UsedPercent json.RawMessage `json:"used_percent"`
	}
	if err := json.Unmarshal(r.logged.Bytes(), &reading); err != nil {
		t.Fatal(err)
	}
	if reading.World != world || string(reading.UsedPercent) != percent || strings.Contains(r.logged.String(), "private") {
		t.Fatalf("disk log %s, want %s at %s", r.logged, world, percent)
	}
}

func TestFinishStartReportsDiskUseAfterReady(t *testing.T) {
	const key = "instances/survival/crafty/keep/" + archiveFile
	for _, tc := range []struct {
		name, storage, logged, warning string
	}{
		{"empty disk", `{"used_percent":0}`, "0", ""},
		{"below threshold", `{"used_percent":79}`, "79", ""},
		{"threshold", `{"used_percent":80}`, "80", "disk at 80% on survival"},
		{"high", `{"used_percent":85,"other":"private"}`, "85", "disk at 85% on survival"},
		{"full", `{"used_percent":100}`, "100", "disk at 100% on survival"},
		{"absent", "", "null", ""},
		{"wrong shape", `"private"`, "null", ""},
		{"null storage", `null`, "null", ""},
		{"array", `[85]`, "null", ""},
		{"missing reading", `{}`, "null", ""},
		{"null", `{"used_percent":null}`, "null", ""},
		{"string", `{"used_percent":"85"}`, "null", ""},
		{"fraction", `{"used_percent":85.1}`, "null", ""},
		{"decimal", `{"used_percent":80.0}`, "null", ""},
		{"exponent", `{"used_percent":8e1}`, "null", ""},
		{"overflow", `{"used_percent":1e500}`, "null", ""},
		{"large integer", `{"used_percent":99999999999999999999}`, "null", ""},
		{"negative", `{"used_percent":-1}`, "null", ""},
		{"too high", `{"used_percent":101}`, "null", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := finishRig(t)
			output := `{"application":"running","instance":"survival","ready":true,"player":"private","kept_archive":"` + key + `"`
			if tc.storage != "" {
				output += `,"storage":` + tc.storage
			}
			r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(output + "}")}
			err := r.launcher.FinishStart(t.Context())
			if tc.warning == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if err == nil || err.Error() != tc.warning {
				t.Fatalf("got %v, want %q", err, tc.warning)
			}
			if session := r.session(t); session.Phase != Ready || session.KeptArchive != key || session.Detail != "" {
				t.Fatalf("session %+v", session)
			}
			r.gameUp = true
			status, err := r.launcher.Status(t.Context())
			if err != nil || status.State != Ready || status.KeptArchive != key || status.Connection.Java == nil {
				t.Fatalf("status %+v, err %v", status, err)
			}
			r.checkDiskLog(t, "survival", tc.logged)
			visible, err := json.Marshal(status)
			if err != nil {
				t.Fatal(err)
			}
			for _, field := range []string{"used_percent", "storage", "private"} {
				if strings.Contains(string(visible), field) || strings.Contains(r.ssm.params[stateName], field) {
					t.Fatalf("unexpected %q in state %s or status %s", field, r.ssm.params[stateName], visible)
				}
			}
		})
	}
}

func TestFinishStartReportsDiskOnceAfterRestore(t *testing.T) {
	r := restoreRig(t)
	if err := r.launcher.FinishStart(t.Context()); err != nil || r.logged.Len() != 0 {
		t.Fatalf("restore: %v, log %s", err, r.logged)
	}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyWithDisk(85))}
	if err := r.launcher.FinishStart(t.Context()); err == nil || err.Error() != "disk at 85% on survival" {
		t.Fatalf("start: %v", err)
	}
	if err := r.launcher.FinishStart(t.Context()); err != nil || len(r.ssm.commands) != 2 {
		t.Fatalf("repeat: %v, commands %d", err, len(r.ssm.commands))
	}
	r.checkDiskLog(t, "survival", "85")
}

func TestFinishStartLogsNumericDiskUseWithTextLogger(t *testing.T) {
	r := finishRig(t)
	r.launcher.Log = slog.New(slog.NewTextHandler(r.logged, nil))
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyWithDisk(79))}
	if err := r.launcher.FinishStart(t.Context()); err != nil || !strings.Contains(r.logged.String(), "used_percent=79") {
		t.Fatalf("start: %v, log %s", err, r.logged)
	}
}

func TestFinishStartWarnsWithoutAnExplicitLogger(t *testing.T) {
	r := finishRig(t)
	r.launcher.Log = nil
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyWithDisk(80))}
	if err := r.launcher.FinishStart(t.Context()); err == nil || err.Error() != "disk at 80% on survival" || r.session(t).Phase != Ready {
		t.Fatalf("start: %v, session %+v", err, r.session(t))
	}
}

func TestFinishStartReportsBothDiskAndDNSWarnings(t *testing.T) {
	w := newWorlds(t)
	r := w.creative
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	r.ssm.online = []bool{true}
	r.setSession(t, Session{RequestedAt: now, Phase: Starting})
	r.dnsErr = errors.New("private")
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(`{"application":"running","instance":"creative","ready":true,"storage":{"used_percent":85}}`)}
	log, outcome := quiet()
	err := (task{Task: finishStartTask, World: "creative"}).run(t.Context(), w.worlds, log)
	if err == nil || !strings.Contains(err.Error(), "disk at 85% on creative") || !strings.Contains(err.Error(), "DNS was not updated") {
		t.Fatalf("follow-up error %v", err)
	}
	r.checkDiskLog(t, "creative", "85")
	if session := r.session(t); session.Phase != Ready || session.DNS != "failed" || strings.Contains(outcome.String(), "private") {
		t.Fatalf("session %+v, log %s", session, outcome)
	}
}

func TestFinishStartSkipsDiskReportWhenReadyCannotBeSaved(t *testing.T) {
	writeFailed := errors.New("write failed")
	for _, tc := range []struct {
		name      string
		interrupt func(*rig)
		want      error
	}{
		{"already finished", func(r *rig) { r.setSession(t, Session{RequestedAt: now, Phase: Ready}) }, nil},
		{"new owner", func(r *rig) { r.setSession(t, Session{RequestedAt: now.Add(time.Minute), Phase: Starting}) }, errSuperseded},
		{"write failed", func(r *rig) { r.ssm.putErr = writeFailed }, writeFailed},
	} {
		r := finishRig(t)
		r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyWithDisk(85))}
		r.ssm.onInvocation = func() { tc.interrupt(r) }
		err := r.launcher.FinishStart(t.Context())
		if !errors.Is(err, tc.want) || r.logged.Len() != 0 || err != nil && strings.Contains(err.Error(), "disk") {
			t.Fatalf("%s: err=%v, log %s", tc.name, err, r.logged)
		}
	}
}

func TestFinishStartStartsTheGameWhenDNSFails(t *testing.T) {
	r := finishRig(t)
	r.dnsErr = errors.New("token missing")
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyWithDisk(79))}
	if err := r.launcher.FinishStart(t.Context()); err == nil || err.Error() != "the game started but DNS was not updated" {
		t.Fatalf("want only the DNS warning, got %v", err)
	}
	if len(r.ssm.commands) != 1 {
		t.Fatal("the game must still start")
	}
	if session := r.session(t); session.Phase != Ready || session.DNS != "failed" {
		t.Fatalf("session %+v", session)
	}
}

func TestFinishStartRecordsAFailedGame(t *testing.T) {
	high := readyWithDisk(85)
	for _, answer := range []ssm.GetCommandInvocationOutput{
		success(strings.Replace(high, "true", "false", 1)),
		success(strings.Replace(high, "survival", "creative", 1)),
		success(strings.Replace(high, "running", "stopped", 1)),
		success(strings.Replace(high, "{", `{"kept_archive":"invalid",`, 1)),
		success(`{"error": "the server did not become ready; inspect its Crafty console"}`),
		success(`not json`),
		{Status: ssmtypes.CommandInvocationStatusSuccess, ResponseCode: 1, StandardOutputContent: aws.String(high)},
		{Status: ssmtypes.CommandInvocationStatusFailed},
		{Status: ssmtypes.CommandInvocationStatusTimedOut},
	} {
		r := finishRig(t)
		r.ssm.invocation = []ssm.GetCommandInvocationOutput{answer}
		if err := r.launcher.FinishStart(context.Background()); err == nil || strings.Contains(err.Error(), "disk") || r.logged.Len() != 0 {
			t.Fatalf("%+v must fail without a disk report, err=%v, log %s", answer, err, r.logged)
		}
		if session := r.session(t); session.Phase != Failed || session.Detail == "" || session.LaunchTime.IsZero() {
			t.Fatalf("session %+v", session)
		}
	}
}

func TestFinishStartEndsWithinItsStartsDeadline(t *testing.T) {
	// The follow-up waited in Lambda's queue: it gets only what is left of the start's deadline.
	r := finishRig(t)
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	r.launcher.Now = func() time.Time { return now.Add(startDeadline - finishMargin - 20*time.Millisecond) }
	r.ssm.online = []bool{false}
	if err := r.launcher.FinishStart(context.Background()); err == nil || !strings.Contains(err.Error(), "SSM") {
		t.Fatalf("err=%v", err)
	}
	// One that arrives after it does nothing at all.
	r = finishRig(t)
	r.launcher.Now = func() time.Time { return now.Add(startDeadline) }
	if err := r.launcher.FinishStart(context.Background()); err == nil || len(r.pointedAt) != 0 || len(r.ssm.commands) != 0 || r.session(t).Phase != Starting {
		t.Fatalf("err=%v pointed=%v commands=%v", err, r.pointedAt, r.ssm.commands)
	}
}

func TestAFailedFollowUpLeavesALaterStartAlone(t *testing.T) {
	r := finishRig(t)
	later := Session{RequestedAt: now.Add(time.Minute), Phase: Starting}
	r.setSession(t, later)
	if err := r.launcher.fail(context.Background(), Session{RequestedAt: now, Phase: Starting}, errors.New("late")); err == nil {
		t.Fatal("no error")
	}
	if session := r.session(t); !session.RequestedAt.Equal(later.RequestedAt) || session.Phase != Starting {
		t.Fatalf("session %+v", session)
	}
}

func TestARepeatedFollowUpLeavesAFinishedStartReady(t *testing.T) {
	r := finishRig(t)
	finished := Session{RequestedAt: now, LaunchTime: now.Add(30 * time.Second), Phase: Ready, DNS: "current"}
	r.setSession(t, finished)
	if err := r.launcher.fail(context.Background(), Session{RequestedAt: now, Phase: Starting, DNS: "failed"}, errors.New("lock held")); err == nil {
		t.Fatal("no error")
	}
	if session := r.session(t); session != finished {
		t.Fatalf("session %+v", session)
	}
}

func TestARepeatedFollowUpThatCannotReadTheHostLeavesReadyAlone(t *testing.T) {
	r := finishRig(t)
	finished := Session{RequestedAt: now, LaunchTime: now.Add(30 * time.Second), Phase: Ready, DNS: "current"}
	r.setSession(t, finished)
	if err := r.launcher.fail(context.Background(), Session{}, errors.New("throttled")); err == nil {
		t.Fatal("no error")
	}
	if session := r.session(t); session != finished {
		t.Fatalf("session %+v", session)
	}
}

func TestNoGameStartWithoutTimeToFinishIt(t *testing.T) {
	r := finishRig(t)
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	if err := r.launcher.FinishStart(ctx); err == nil || len(r.ssm.commands) != 0 {
		t.Fatalf("err=%v commands=%v", err, r.ssm.commands)
	}
}

func TestAnOlderFollowUpNeverOverwritesARetry(t *testing.T) {
	r := finishRig(t)
	retry := Session{RequestedAt: now.Add(time.Minute), Phase: Starting}
	// The retry is recorded while this older follow-up is between its steps.
	r.launcher.PointDNS = func(context.Context, string) error { r.setSession(t, retry); return nil }
	if err := r.launcher.FinishStart(context.Background()); err == nil || len(r.ssm.commands) != 0 {
		t.Fatalf("err=%v commands=%v", err, r.ssm.commands)
	}
	if session := r.session(t); session != retry {
		t.Fatalf("session %+v", session)
	}
}

func TestUnreadableStateHidesTheAddress(t *testing.T) {
	r := newRig(ec2types.InstanceStateNameRunning, time.Hour)
	r.ssm.getErr = errors.New("throttled")
	if status, err := r.launcher.Status(context.Background()); err == nil || status.Connection.Java != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
	if status, _, err := r.launcher.Start(context.Background()); err == nil || status.Connection.Java != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
	r.ec2.err = errors.New("throttled")
	if status, err := r.launcher.Status(context.Background()); err == nil || status.Connection.Java != nil {
		t.Fatalf("status %+v err=%v", status, err)
	}
}

func TestFinishStartGivesUpAtItsDeadline(t *testing.T) {
	r := finishRig(t)
	r.ssm.online = []bool{false}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if err := r.launcher.FinishStart(ctx); err == nil || !strings.Contains(err.Error(), "SSM") {
		t.Fatalf("err=%v", err)
	}
	if session := r.session(t); session.Phase != Failed {
		t.Fatalf("session %+v", session)
	}
}

func TestFinishStartStopsWhenTheHostStops(t *testing.T) {
	r := finishRig(t)
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNamePending, ec2types.InstanceStateNameStopping}
	if err := r.launcher.FinishStart(context.Background()); err == nil {
		t.Fatal("a stopping host must fail the start")
	}
	if session := r.session(t); session.Phase != Failed || len(r.ssm.commands) != 0 {
		t.Fatalf("session %+v commands %v", session, r.ssm.commands)
	}
}

func TestFinishStartNeedsOurStart(t *testing.T) {
	r := finishRig(t)
	r.setSession(t, Session{})
	if err := r.launcher.FinishStart(context.Background()); err == nil || len(r.ssm.commands) != 0 || len(r.pointedAt) != 0 {
		t.Fatalf("err=%v commands=%v dns=%v", err, r.ssm.commands, r.pointedAt)
	}
}
