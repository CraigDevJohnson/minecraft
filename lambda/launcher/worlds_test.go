package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/fstest"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	"github.com/aws/smithy-go"
)

const (
	creativeHostID = "i-0fedcba9876543210"
	modsName       = "/minecraft-test/launcher/mods"
	allowlistName  = "/minecraft-test/launcher/allowlist"
	operatorsName  = "/minecraft-test/launcher/operators"
	backupBucket   = "minecraft-test-backups"
	// testContent is pinned server content with two worlds. Creative lists one mod that is on by default and one
	// that is off.
	testContent = `{
		"schema_version": 2,
		"mods": {
			"fawe": {"name": "FastAsyncWorldEdit", "version": "2.16.2", "summary": "Bulk building tools."},
			"gsit": {"name": "GSit", "version": "3.8.0", "summary": "Sit on stairs and slabs."}
		},
		"worlds": [
			{"id": "survival", "name": "Survival", "mods": {"gsit": true}},
			{"id": "creative", "name": "Creative", "mods": {"gsit": false, "fawe": true}}
		]
	}`
)

func content(text string) fstest.MapFS {
	return fstest.MapFS{"server.json": &fstest.MapFile{Data: []byte(text)}}
}

// fakeFleet describes several hosts in one call, as EC2 does: in no promised order, here the last one asked for
// first, each in a reservation of its own, and not at all when it cannot describe one of them.
type fakeFleet struct {
	mu      sync.Mutex
	hosts   []*fakeEC2
	err     error
	asked   [][]string
	replies map[string][]ec2types.Instance
}

func (f *fakeFleet) DescribeInstances(_ context.Context, input *ec2.DescribeInstancesInput, _ ...func(*ec2.Options)) (*ec2.DescribeInstancesOutput, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.asked = append(f.asked, input.InstanceIds)
	if f.err != nil {
		return nil, f.err
	}
	var found []ec2types.Reservation
	for _, id := range slices.Backward(input.InstanceIds) {
		i := slices.IndexFunc(f.hosts, func(host *fakeEC2) bool { return host.host == id })
		if i < 0 {
			return nil, &smithy.GenericAPIError{Code: "InvalidInstanceID.NotFound"}
		}
		host := f.hosts[i]
		host.mu.Lock()
		instance, err := host.describe()
		host.mu.Unlock()
		if err != nil {
			return nil, err
		}
		instances, overridden := f.replies[id]
		if !overridden {
			instances = []ec2types.Instance{instance}
		}
		found = append(found, ec2types.Reservation{Instances: instances})
	}
	return &ec2.DescribeInstancesOutput{Reservations: found}, nil
}

// worldsRig is the two worlds of testContent, each on a rig of its own, with the parameters the worlds share.
type worldsRig struct {
	worlds   *Worlds
	fleet    *fakeFleet
	survival *rig
	creative *rig
	shared   *fakeSSM
	bucket   *fakeS3
	// looked are the player lookups made, and sent the follow-ups handed off.
	looked []string
	sent   []task
}

// newWorlds has every host stopped, no mod switched and nobody on the allowlist.
func newWorlds(t *testing.T) *worldsRig {
	t.Helper()
	manifest, err := LoadManifest(content(testContent))
	if err != nil {
		t.Fatal(err)
	}
	w := &worldsRig{
		survival: newRig(ec2types.InstanceStateNameStopped, 0),
		creative: newWorldRig("creative", "Creative", creativeHostID, ec2types.InstanceStateNameStopped, 0),
		shared:   &fakeSSM{writable: []string{modsName, allowlistName, operatorsName}, params: map[string]string{modsName: "{}", allowlistName: "[]", operatorsName: "{}"}},
		bucket:   &fakeS3{},
	}
	w.fleet = &fakeFleet{hosts: []*fakeEC2{w.survival.ec2, w.creative.ec2}, replies: map[string][]ec2types.Instance{}}
	w.worlds = &Worlds{
		Manifest:           manifest,
		Launchers:          map[string]*Launcher{},
		EC2:                w.fleet,
		SSM:                w.shared,
		ModsParameter:      modsName,
		AllowlistParameter: allowlistName,
		OperatorsParameter: operatorsName,
		S3:                 w.bucket,
		BackupBucket:       backupBucket,
		LookupPlayer: func(_ context.Context, edition, name string) (Player, error) {
			w.looked = append(w.looked, edition+":"+name)
			return lookedUp(name)
		},
	}
	w.worlds.Add(w.survival.launcher)
	w.worlds.Add(w.creative.launcher)
	w.worlds.HandOff(func(_ context.Context, t task) error {
		w.sent = append(w.sent, t)
		return nil
	})
	return w
}

// finishStart runs the follow-up of a start of r's world on a host that has come up, with the adapter answering
// that the game is ready.
func finishStart(t *testing.T, r *rig) error {
	t.Helper()
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	r.ec2.launch = now.Add(30 * time.Second)
	r.ssm.online = []bool{true}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.Replace(readyOutput, "survival", r.launcher.Config.Instance, 1))}
	r.setSession(t, Session{RequestedAt: now, Phase: Starting})
	return r.launcher.FinishStart(context.Background())
}

func TestTheRepositoryManifestLoads(t *testing.T) {
	manifest, err := LoadManifest(checkout{os.DirFS(filepath.Join("..", ".."))})
	if err != nil {
		t.Fatal(err)
	}
	// The first world is the one a request that names none means, and the one a page without worlds shows.
	ids := (&Worlds{Manifest: manifest}).Worlds()
	if strings.Join(ids, ",") != "survival,creative,adventure" {
		t.Fatalf("worlds %v", ids)
	}
}

func TestLoadManifestRefusesContentItCouldNotShowOrSend(t *testing.T) {
	mods := `"mods": {"gsit": {"name": "GSit", "version": "3.8.0", "summary": "Sit."}}`
	for name, text := range map[string]string{
		"not JSON":                         "survival",
		"no worlds":                        `{` + mods + `, "worlds": []}`,
		"a world without a name":           `{` + mods + `, "worlds": [{"id": "survival"}]}`,
		"a world without an id":            `{` + mods + `, "worlds": [{"name": "Survival"}]}`,
		"two worlds with one id":           `{` + mods + `, "worlds": [{"id": "survival", "name": "Survival"}, {"id": "survival", "name": "Again"}]}`,
		"a world that lists an unpinned":   `{` + mods + `, "worlds": [{"id": "survival", "name": "Survival", "mods": {"fawe": true}}]}`,
		"a mod without its summary":        `{"mods": {"gsit": {"name": "GSit", "version": "3.8.0"}}, "worlds": [{"id": "survival", "name": "Survival"}]}`,
		"a mod without a version":          `{"mods": {"gsit": {"name": "GSit", "summary": "Sit."}}, "worlds": [{"id": "survival", "name": "Survival"}]}`,
		"a mod id that is not an id":       `{"mods": {"GSit": {"name": "GSit", "version": "3.8.0", "summary": "Sit."}}, "worlds": [{"id": "survival", "name": "Survival"}]}`,
		"a mod id that would end the flag": `{"mods": {"gsit --force": {"name": "GSit", "version": "3.8.0", "summary": "Sit."}}, "worlds": [{"id": "survival", "name": "Survival"}]}`,
	} {
		if _, err := LoadManifest(content(text)); err == nil {
			t.Fatalf("%s must be refused", name)
		}
	}
	// A world's id goes unquoted into the commands run on its host: only the adapter's own names pass.
	for _, id := range []string{"Survival", "survival world", "survival;reboot", "-survival", "1survival", "survival'", strings.Repeat("a", 33)} {
		if _, err := LoadManifest(content(`{` + mods + `, "worlds": [{"id": "` + id + `", "name": "Survival"}]}`)); err == nil {
			t.Fatalf("the world id %q must be refused", id)
		}
	}
	for _, id := range []string{"survival", "survival-2", strings.Repeat("a", 32)} {
		if manifest, err := LoadManifest(content(`{` + mods + `, "worlds": [{"id": "` + id + `", "name": "Survival"}]}`)); err != nil || manifest.Worlds[0].ID != id {
			t.Fatalf("the world id %q: %v", id, err)
		}
	}
	if _, err := LoadManifest(fstest.MapFS{}); err == nil {
		t.Fatal("a launcher without the pinned server content must not start")
	}
}

func TestTheWorldsComeInTheManifestsOrder(t *testing.T) {
	w := newWorlds(t)
	if ids := w.worlds.Worlds(); !slices.Equal(ids, []string{"survival", "creative"}) {
		t.Fatalf("worlds %v", ids)
	}
}

func TestAnUnknownWorldIsRefused(t *testing.T) {
	w := newWorlds(t)
	ctx := context.Background()
	if _, err := w.worlds.Status(ctx, "nether"); !errors.Is(err, ErrUnknownWorld) {
		t.Fatalf("status: err=%v", err)
	}
	if _, started, err := w.worlds.Start(ctx, "nether"); !errors.Is(err, ErrUnknownWorld) || started {
		t.Fatalf("start: started=%v err=%v", started, err)
	}
	if _, stopped, err := w.worlds.Stop(ctx, "nether", true); !errors.Is(err, ErrUnknownWorld) || stopped {
		t.Fatalf("stop: stopped=%v err=%v", stopped, err)
	}
	if _, started, err := w.worlds.Restore(ctx, "nether", archiveFile); !errors.Is(err, ErrUnknownWorld) || started {
		t.Fatalf("restore: started=%v err=%v", started, err)
	}
	log, _ := quiet()
	if err := (task{Task: finishStartTask, World: "nether"}).run(ctx, w.worlds, log); err == nil {
		t.Fatal("a follow-up for an unknown world must fail")
	}
	// A follow-up sent before worlds existed names none: it finishes nothing, least of all the first world's start.
	if err := (task{Task: finishStartTask}).run(ctx, w.worlds, log); err == nil {
		t.Fatal("a follow-up that names no world must fail")
	}
	if err := (task{Task: "finish-everything", World: "survival"}).run(ctx, w.worlds, log); err == nil {
		t.Fatal("an unknown task must fail")
	}
	for _, r := range []*rig{w.survival, w.creative} {
		if r.ec2.starts != 0 || r.ec2.stops != 0 || len(r.ssm.commands) != 0 || r.session(t) != (Session{}) {
			t.Fatalf("an unknown world reached %s", r.launcher.Config.Instance)
		}
	}
}

func TestTwoWorldsStartingAtOnceShareNothing(t *testing.T) {
	w := newWorlds(t)
	ctx := context.Background()
	for _, world := range []string{"creative", "survival"} {
		if status, started, err := w.worlds.Start(ctx, world); err != nil || !started || status.State != Starting {
			t.Fatalf("%s: state=%s started=%v err=%v", world, status.State, started, err)
		}
	}
	// Each start is recorded in its own world's parameter, starts its own host, and hands off a follow-up that
	// names its world.
	if !slices.Equal(w.sent, []task{{finishStartTask, "creative"}, {finishStartTask, "survival"}}) {
		t.Fatalf("follow-ups %v", w.sent)
	}
	if payload, _ := json.Marshal(w.sent[0]); string(payload) != `{"launcher_task":"finish-start","world":"creative"}` {
		t.Fatalf("the follow-up's payload %s", payload)
	}
	// The hosts come up at different times and with different addresses.
	w.survival.ec2.ip, w.creative.ec2.ip = "203.0.113.10", "203.0.113.20"
	for world, r := range map[string]*rig{"survival": w.survival, "creative": w.creative} {
		if r.ec2.starts != 1 || r.session(t).Phase != Starting {
			t.Fatalf("%s: starts=%d session=%+v", world, r.ec2.starts, r.session(t))
		}
		r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNamePending, ec2types.InstanceStateNameRunning}
		r.ec2.launch = now
		r.ssm.online = []bool{true}
		r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.Replace(readyOutput, "survival", world, 1))}
	}
	log, logged := quiet()
	for _, follow := range w.sent {
		if err := follow.run(ctx, w.worlds, log); err != nil {
			t.Fatalf("%+v: %v", follow, err)
		}
	}
	if !strings.Contains(logged.String(), `"world":"creative"`) || !strings.Contains(logged.String(), `"world":"survival"`) {
		t.Fatalf("a follow-up's log line must carry its world: %s", logged.String())
	}
	for world, r := range map[string]*rig{"survival": w.survival, "creative": w.creative} {
		if session := r.session(t); session.Phase != Ready || session.DNS != "current" {
			t.Fatalf("%s: session %+v", world, session)
		}
		// Its own host got its own start, and its own hostname its own host's address.
		if len(r.ssm.commands) != 1 || !strings.Contains(r.ssm.commands[0], remoteCommand+" start "+world+" --mods=") {
			t.Fatalf("%s: commands %q", world, r.ssm.commands)
		}
		if !slices.Equal(r.pointedAt, []string{r.ec2.ip}) || r.launcher.Config.PublicHostname != world+".mc.example.com" {
			t.Fatalf("%s: DNS pointed at %v", world, r.pointedAt)
		}
	}
	// One world stopping leaves the other running.
	w.survival.gameUp, w.creative.gameUp = true, true
	if status, stopped, err := w.worlds.Stop(ctx, "creative", false); err != nil || !stopped || status.State != Stopping {
		t.Fatalf("state=%s stopped=%v err=%v", status.State, stopped, err)
	}
	if last := w.sent[len(w.sent)-1]; last != (task{finishStopTask, "creative"}) {
		t.Fatalf("the stop's follow-up %+v", last)
	}
	if status, err := w.worlds.Status(ctx, "survival"); err != nil || status.State != Ready || w.survival.session(t).Phase != Ready {
		t.Fatalf("survival: state=%s err=%v", status.State, err)
	}
	if status, err := w.worlds.Status(ctx, "creative"); err != nil || status.State != Stopping || status.Name != "Creative" || status.Connection.Java.Address != "creative.mc.example.com" {
		t.Fatalf("creative: status=%+v err=%v", status, err)
	}
}

func checkServer(t *testing.T, server *Server, survival, creative Status) {
	t.Helper()
	recorder := httptest.NewRecorder()
	server.Handler().ServeHTTP(recorder, httptest.NewRequest("GET", "/server", nil))
	var got ServerStatus
	err := json.Unmarshal(recorder.Body.Bytes(), &got)
	want := ServerStatus{Status: survival, Worlds: []WorldStatus{{ID: "survival", Status: survival}, {ID: "creative", Status: creative}}}
	if err != nil || recorder.Code != 200 || !reflect.DeepEqual(got, want) {
		t.Fatalf("%d %s, want survival %+v and creative %+v", recorder.Code, recorder.Body, survival, creative)
	}
}

func TestGetServerDescribesEveryHostInOneCall(t *testing.T) {
	w := newWorlds(t)
	w.creative.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	w.creative.ec2.launch, w.creative.ec2.ip, w.creative.gameUp = now.Add(-time.Hour), "203.0.113.20", true
	log, _ := quiet()
	server := &Server{Launcher: w.worlds, Log: log}
	checkServer(t, server, reachable("survival", "Survival", Stopped), reachable("creative", "Creative", Ready))
	if !slices.Equal(w.creative.pinged, []string{"203.0.113.20:25565"}) {
		t.Fatalf("pinged %v", w.creative.pinged)
	}
	w.survival.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopping}
	checkServer(t, server, reachable("survival", "Survival", Stopping), reachable("creative", "Creative", Ready))
	checkDescribed := func(creativeCalls int) {
		t.Helper()
		both := []string{hostID, creativeHostID}
		if len(w.fleet.asked) != 2 || !slices.Equal(w.fleet.asked[0], both) || !slices.Equal(w.fleet.asked[1], both) || w.survival.ec2.singleHostCalls != 0 || w.creative.ec2.singleHostCalls != creativeCalls {
			t.Fatalf("described %v together, then survival %d and creative %d times alone", w.fleet.asked, w.survival.ec2.singleHostCalls, w.creative.ec2.singleHostCalls)
		}
	}
	checkDescribed(0)
	if code, body := serve(t, server, "GET", "/server?world=creative"); code != 200 || body["state"] != Ready {
		t.Fatalf("%d %v", code, body)
	}
	checkDescribed(1)
}

func TestAHostEC2CannotDescribeLeavesTheOtherWorldsAlone(t *testing.T) {
	survival, ready := reachable("survival", "Survival", Stopped), reachable("creative", "Creative", Ready)
	unknown := reachable("creative", "Creative", Unknown)
	unknown.LastKnown = Ready
	for _, tc := range []struct {
		name            string
		fail            func(*worldsRig)
		singleHostCalls int
		want            Status
	}{
		{"one host refuses the call for all", func(w *worldsRig) { w.creative.ec2.err = errors.New("no such host") }, 1, unknown},
		{"the call fails and each host still answers", func(w *worldsRig) { w.fleet.err = errors.New("throttled") }, 1, ready},
		{"the answer lacks one host", func(w *worldsRig) {
			w.fleet.replies[creativeHostID] = nil
		}, 0, unknown},
		{"the answer holds one host twice", func(w *worldsRig) {
			host := ec2types.Instance{InstanceId: aws.String(creativeHostID), State: &ec2types.InstanceState{Name: ec2types.InstanceStateNameStopped}}
			w.fleet.replies[creativeHostID] = []ec2types.Instance{host, host}
		}, 0, unknown},
		{"one host has no state", func(w *worldsRig) {
			w.fleet.replies[creativeHostID] = []ec2types.Instance{{InstanceId: aws.String(creativeHostID)}}
		}, 0, unknown},
		{"one running host has no launch time", func(w *worldsRig) {
			w.fleet.replies[creativeHostID] = []ec2types.Instance{{
				InstanceId: aws.String(creativeHostID),
				State:      &ec2types.InstanceState{Name: ec2types.InstanceStateNameRunning},
			}}
		}, 0, unknown},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorlds(t)
			w.creative.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
			w.creative.ec2.launch, w.creative.gameUp = now.Add(-time.Hour), true
			log, logged := quiet()
			server := &Server{Launcher: w.worlds, Log: log}
			checkServer(t, server, survival, ready)
			tc.fail(w)
			checkServer(t, server, survival, tc.want)
			if w.survival.ec2.singleHostCalls != tc.singleHostCalls || w.creative.ec2.singleHostCalls != tc.singleHostCalls {
				t.Fatalf("described survival %d and creative %d times alone", w.survival.ec2.singleHostCalls, w.creative.ec2.singleHostCalls)
			}
			if failed := strings.Contains(logged.String(), `"world":"creative"`); failed != (tc.want.State == Unknown) || strings.Contains(logged.String(), `"world":"survival"`) {
				t.Fatalf("log %s", logged)
			}
			w.creative.setSession(t, Session{RequestedAt: now, Phase: Starting, DNS: "failed"})
			hidden := tc.want
			if hidden.State == Unknown {
				hidden.Connection = Connection{}
			}
			checkServer(t, server, survival, hidden)
		})
	}
}

func TestAStatusReadsHostsAndRecordsTogether(t *testing.T) {
	for path, reads := range map[string]int32{"/server": 3, "/server?world=survival": 2} {
		t.Run(path, func(t *testing.T) {
			w := newWorlds(t)
			for _, r := range []*rig{w.survival, w.creative} {
				r.setSession(t, Session{RequestedAt: now, LaunchTime: r.ec2.launch, Phase: Stopped, DNS: "current"})
			}
			log, _ := quiet()
			server := &Server{Launcher: w.worlds, Log: log}
			checkServer(t, server, reachable("survival", "Survival", Stopped), reachable("creative", "Creative", Stopped))
			var under atomic.Int32
			all := make(chan struct{})
			meet := func() error {
				if under.Add(1) == reads {
					close(all)
				}
				select {
				case <-all:
				case <-time.After(5 * time.Second):
					t.Error("a read waited for another to end")
				}
				return nil
			}
			w.survival.ec2.onDescribe = func() { _ = meet() }
			w.survival.ssm.onGet, w.creative.ssm.onGet = meet, meet
			if code, body := serve(t, server, "GET", path); code != 200 || body["state"] != Stopped {
				t.Fatalf("%d %v", code, body)
			}
			if under.Load() != reads {
				t.Fatalf("made %d reads, want %d", under.Load(), reads)
			}
		})
	}
}

func TestStatusReadFailuresKeepHostErrorPrecedenceAndHideUnconfirmedDNS(t *testing.T) {
	noHost, noRecord := errors.New("no host"), errors.New("no record")
	hidden, addressed := Status{Name: "Survival", State: Unknown}, reachable("survival", "Survival", Unknown)
	for _, tc := range []struct {
		name         string
		host, record error
		dns          string
		want         Status
		err          error
	}{
		{"host", noHost, nil, "current", addressed, noHost},
		{"host after a DNS failure", noHost, nil, "failed", hidden, noHost},
		{"record", nil, noRecord, "current", hidden, noRecord},
		{"both", noHost, noRecord, "current", hidden, noHost},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorlds(t)
			w.survival.setSession(t, Session{RequestedAt: now, Phase: Starting, DNS: tc.dns})
			w.survival.ec2.err = tc.host
			reads := 0
			w.survival.ssm.onGet = func() error { reads++; return tc.record }
			alone, aloneErr := w.worlds.Status(context.Background(), "survival")
			if !reflect.DeepEqual(alone, tc.want) || !errors.Is(aloneErr, tc.err) || reads != 1 {
				t.Fatalf("alone: %+v err=%v after %d reads of the record", alone, aloneErr, reads)
			}
			reads = 0
			together := w.worlds.Statuses(t.Context(), "")
			if !reflect.DeepEqual(together[0].status, tc.want) || !errors.Is(together[0].err, tc.err) || reads != 1 {
				t.Fatalf("together: %+v after %d reads of the record", together[0], reads)
			}
			if together[1].status.State != Stopped || together[1].err != nil {
				t.Fatalf("creative: %+v", together[1])
			}
		})
	}
}

func TestARefusedCallForEveryHostIsMadeOnce(t *testing.T) {
	w := newWorlds(t)
	var calls atomic.Int32
	// The SDK would try a 500 three times, with waits between, before the worlds read their own hosts.
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer api.Close()
	w.worlds.EC2 = ec2.New(ec2.Options{Region: "us-west-2", BaseEndpoint: aws.String(api.URL), Credentials: aws.AnonymousCredentials{}})
	log, _ := quiet()
	checkServer(t, &Server{Launcher: w.worlds, Log: log}, reachable("survival", "Survival", Stopped), reachable("creative", "Creative", Stopped))
	if calls.Load() != 1 {
		t.Fatalf("%d calls", calls.Load())
	}
}

func TestGetServerReadsTheWorldsSideBySide(t *testing.T) {
	w := newWorlds(t)
	pinging, release := make(chan string), make(chan struct{})
	for world, r := range map[string]*rig{"survival": w.survival, "creative": w.creative} {
		r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
		r.launcher.Ping = func(context.Context, string) (int, error) {
			pinging <- world
			<-release
			return 0, nil
		}
	}
	log, _ := quiet()
	answered := make(chan int)
	go func() {
		recorder := httptest.NewRecorder()
		(&Server{Launcher: w.worlds, Log: log}).Handler().ServeHTTP(recorder, httptest.NewRequest("GET", "/server", nil))
		answered <- recorder.Code
	}()
	var asked []string
	for range w.worlds.Worlds() {
		select {
		case world := <-pinging:
			asked = append(asked, world)
		case <-time.After(5 * time.Second):
			t.Fatalf("only %v was asked while the first game had not answered", asked)
		}
	}
	close(release)
	if code := <-answered; code != 200 {
		t.Fatalf("answered %d", code)
	}
}

func TestAModLinksToItsModrinthPage(t *testing.T) {
	manifest, err := LoadManifest(fstest.MapFS{"server.json": {Data: []byte(`{
		"mods": {
			"sit": {"name": "Sit", "version": "2.0.0", "summary": "Sit.", "url": "https://cdn.modrinth.com/data/tFLdoQMh/versions/UlPgR7YT/sit-2.0.0.jar"},
			"other": {"name": "Other", "version": "1", "summary": "Other.", "url": "https://github.com/example/other/releases/download/1/other.jar"}
		},
		"worlds": [{"id": "survival", "name": "Survival", "mods": {"sit": true, "other": false}}]
	}`)}})
	if err != nil {
		t.Fatal(err)
	}
	if got := manifest.Mods["sit"].Source; got != "https://modrinth.com/mod/tFLdoQMh" {
		t.Fatalf("source = %q", got)
	}
	if got := manifest.Mods["other"].Source; got != "" {
		t.Fatalf("a pin outside Modrinth has no page to link, got %q", got)
	}
}
