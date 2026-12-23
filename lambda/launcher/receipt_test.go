package main

import (
	"context"
	"errors"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	s3types "github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	ssmtypes "github.com/aws/aws-sdk-go-v2/service/ssm/types"
)

func restorable(t *testing.T) *worldsRig {
	w := newWorlds(t)
	page := []s3types.Object{}
	for _, world := range []string{"survival", "creative"} {
		for _, name := range []string{archiveFile, "keep/" + archiveFile} {
			key := "instances/" + world + "/crafty/" + name
			page = append(page, object(key, 100, now), object(key+".sha256", 90, now))
		}
	}
	w.bucket.pages = [][]s3types.Object{page}
	return w
}

func (w *worldsRig) effects() string {
	var all strings.Builder
	for _, r := range []*rig{w.survival, w.creative} {
		fmt.Fprintln(&all, r.ssm.puts, r.ssm.params, r.ec2.starts, r.ec2.stops, r.ssm.commands, r.pointedAt)
	}
	fmt.Fprint(&all, w.shared.puts, w.sent, len(w.bucket.asked), w.bucket.got)
	return all.String()
}

func (w *worldsRig) report(t *testing.T, query string) (int, string) {
	t.Helper()
	log, _ := quiet()
	server := &Server{Launcher: w.worlds, Log: log, StartFailed: func() { t.Errorf("%s counted a failed start", query) }}
	before := w.effects()
	recorder := httptest.NewRecorder()
	server.Handler().ServeHTTP(recorder, httptest.NewRequest("GET", "/server/restore"+query, nil))
	if after := w.effects(); after != before {
		t.Fatalf("GET %s changed\n%s\nto\n%s", query, before, after)
	}
	if recorder.Header().Get("Content-Type") != "application/json" || recorder.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("headers %v", recorder.Header())
	}
	return recorder.Code, strings.TrimSpace(recorder.Body.String())
}

func (w *worldsRig) post(t *testing.T, path, body string) (int, map[string]any) {
	t.Helper()
	log, _ := quiet()
	return serveBody(t, &Server{Launcher: w.worlds, Log: log}, "POST", path, body)
}

func (w *worldsRig) wantReceipt(t *testing.T, when, archive string, accepted time.Time, outcome string) {
	t.Helper()
	want := `{"world":"survival","receipt":{"archive":"` + archive + `","accepted_at":"` + accepted.Format(time.RFC3339Nano) + `","outcome":"` + outcome + `"}}`
	if code, body := w.report(t, "?world=survival"); code != 200 || body != want {
		t.Fatalf("%s: %d %s, want %s", when, code, body, want)
	}
}

func TestRestoreReportAnswersOnlyWhatWasAsked(t *testing.T) {
	w := restorable(t)
	for query, want := range map[string]string{
		"?world=survival":         `{"world":"survival","receipt":null}`,
		"?world=survival&check=1": `{"world":"survival","receipt":null,"eligible":true}`,
		"?check=1&world=creative": `{"world":"creative","receipt":null,"eligible":true}`,
	} {
		if code, body := w.report(t, query); code != 200 || body != want {
			t.Fatalf("%s: %d %s", query, code, body)
		}
	}
	w.survival.ec2.err = errors.New("EC2 is down")
	if code, body := w.report(t, "?world=survival"); code != 200 || body != `{"world":"survival","receipt":null}` || len(w.survival.pinged) != 0 {
		t.Fatalf("%d %s, pinged %v", code, body, w.survival.pinged)
	}
}

func TestRestoreReportRefusesABadQueryBeforeReadingAnything(t *testing.T) {
	w := newWorlds(t)
	read := func() { t.Error("a refused query read the host") }
	w.survival.ec2.onDescribe, w.creative.ec2.onDescribe = read, read
	record := func() error { t.Error("a refused query read a record"); return nil }
	w.survival.ssm.onGet, w.creative.ssm.onGet = record, record
	for _, query := range []string{
		"", "?check=1", "?world=", "?world=Survival", "?world=../survival", "?world=survival&world=creative",
		"?world=survival&check", "?world=survival&check=", "?world=survival&check=0", "?world=survival&check=true",
		"?world=survival&check=1&check=1", "?world=survival&archive=" + archiveFile, "?world=survival;check=1", "?world=%zz",
	} {
		if code, body := w.report(t, query); code != 400 || body != `{"code":"bad_request"}` {
			t.Fatalf("%q: %d %s", query, code, body)
		}
	}
	for _, query := range []string{"?world=nether", "?world=nether&check=1"} {
		if code, body := w.report(t, query); code != 409 || body != `{"code":"unknown_world"}` {
			t.Fatalf("%q: %d %s", query, code, body)
		}
	}
}

func TestRestoreReceiptFollowsARestoreThroughLaterRequests(t *testing.T) {
	w := restorable(t)
	r := w.survival
	clock := now.Add(123456789 * time.Nanosecond)
	r.launcher.Now = func() time.Time { return clock }
	finish := func(step string, run func(context.Context) error, ok bool) {
		t.Helper()
		if err := run(t.Context()); (err == nil) != ok {
			t.Fatalf("%s: %v", step, err)
		}
	}
	first := clock
	if code, body := w.post(t, "/server/restore", `{"world":"survival","archive":"keep/`+archiveFile+`"}`); code != 202 || body["receipt"] != nil || body["last_restore"] != nil {
		t.Fatalf("%d %v", code, body)
	}
	w.wantReceipt(t, "accepted", "keep/"+archiveFile, first, "accepted")

	r.ec2.states, r.ec2.launch, r.ssm.online = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, now.Add(time.Second), []bool{true}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{{Status: ssmtypes.CommandInvocationStatusInProgress}, success(strings.Replace(restoredOutput, archiveKey, "instances/survival/crafty/keep/"+archiveFile, 1))}
	r.ssm.onInvocation = func() {
		if outcome := r.session(t).LastRestore.Outcome; outcome != RestoreAccepted {
			t.Errorf("%s while the adapter was still at work", outcome)
		}
	}
	clock = clock.Add(time.Minute)
	finish("restore", r.launcher.FinishStart, true)
	r.ssm.onInvocation = nil
	w.wantReceipt(t, "the archive is in place", "keep/"+archiveFile, first, "restored")

	r.ssm.invocation = []ssm.GetCommandInvocationOutput{{Status: ssmtypes.CommandInvocationStatusFailed}}
	finish("failed start", r.launcher.FinishStart, false)
	w.wantReceipt(t, "its start failed", "keep/"+archiveFile, first, "restored")

	clock = clock.Add(time.Minute)
	if code, body := w.post(t, "/server/start", `{"world":"survival"}`); code != 202 {
		t.Fatalf("%d %v", code, body)
	}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(readyOutput)}
	finish("start", r.launcher.FinishStart, true)
	r.gameUp = true
	w.wantReceipt(t, "ready", "keep/"+archiveFile, first, "restored")
	if code, body := w.post(t, "/server/restore", `{"world":"survival","archive":"`+archiveFile+`"}`); code != 409 || body["code"] != "not_stopped" {
		t.Fatalf("%d %v", code, body)
	}
	w.wantReceipt(t, "a restore was refused", "keep/"+archiveFile, first, "restored")

	clock = clock.Add(time.Hour)
	if code, body := w.post(t, "/server/stop", `{"world":"survival"}`); code != 202 {
		t.Fatalf("%d %v", code, body)
	}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(drainOutput), success(statusOutput)}
	r.ec2.onStop = func() { r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped} }
	finish("stop", r.launcher.FinishStop, true)
	w.wantReceipt(t, "stopped", "keep/"+archiveFile, first, "restored")

	clock = clock.Add(time.Hour)
	if code, body := w.post(t, "/server/restore", `{"world":"survival","archive":"keep/`+archiveFile+`"}`); code != 202 {
		t.Fatalf("%d %v", code, body)
	}
	w.wantReceipt(t, "restored again", "keep/"+archiveFile, clock, "accepted")
	if code, body := w.report(t, "?world=creative"); code != 200 || body != `{"world":"creative","receipt":null}` {
		t.Fatalf("another world: %d %s", code, body)
	}

	log, _ := quiet()
	recorder := httptest.NewRecorder()
	(&Server{Launcher: w.worlds, Log: log}).Handler().ServeHTTP(recorder, httptest.NewRequest("GET", "/server", nil))
	for _, private := range []string{"receipt", "restore", archiveFile} {
		if strings.Contains(recorder.Body.String(), private) {
			t.Fatalf("the players' status carries %q: %s", private, recorder.Body.String())
		}
	}
}

func TestRestoreReceiptOutcomes(t *testing.T) {
	ended := func(status ssmtypes.CommandInvocationStatus, code int32, output string) []ssm.GetCommandInvocationOutput {
		return []ssm.GetCommandInvocationOutput{{Status: status, ResponseCode: code, StandardOutputContent: aws.String(output)}}
	}
	for _, tc := range []struct {
		name  string
		setUp func(r *rig)
		want  string
	}{
		{"the adapter refused", func(r *rig) {
			r.ssm.invocation = ended(ssmtypes.CommandInvocationStatusFailed, 1, `{"error":"the archive does not match its recorded SHA-256"}`)
		}, "failed"},
		{"the command failed without a reason", func(r *rig) { r.ssm.invocation = ended(ssmtypes.CommandInvocationStatusFailed, 1, "") }, "failed"},
		{"the command ended with an error code", func(r *rig) { r.ssm.invocation = ended(ssmtypes.CommandInvocationStatusSuccess, 2, "") }, "failed"},
		{"EC2 never started the host", func(r *rig) {
			r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped}
			r.launcher.Now = func() time.Time { return now.Add(stoppedGrace) }
		}, "failed"},
		{"SSM ended the command", func(r *rig) { r.ssm.invocation = ended(ssmtypes.CommandInvocationStatusTimedOut, -1, "") }, "unconfirmed"},
		{"the adapter confirmed another archive", func(r *rig) {
			r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.Replace(restoredOutput, archiveFile, "20261015T031500Z.tar.gz", 1))}
		}, "unconfirmed"},
		{"an error alongside the archive", func(r *rig) {
			r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(strings.TrimSuffix(restoredOutput, "}") + `,"error":"restore failed"}`)}
		}, "failed"},
		{"the send was never answered", func(r *rig) { r.ssm.sendErr = errors.New("connection reset") }, "unconfirmed"},
		{"the command never appeared", func(r *rig) {
			r.ssm.invocation = nil
			clock := now
			r.launcher.Now = func() time.Time { clock = clock.Add(time.Minute); return clock }
		}, "unconfirmed"},
		{"the follow-up ran past the deadline", func(r *rig) { r.launcher.Now = func() time.Time { return now.Add(restoreDeadline) } }, "unconfirmed"},
		{"the rest could not be handed off", func(r *rig) {
			r.ssm.invocation = ended(ssmtypes.CommandInvocationStatusInProgress, 0, "")
			r.launcher.FollowUp = func(context.Context) error { return errors.New("throttled") }
		}, "unconfirmed"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := restorable(t)
			r := w.survival
			if code, body := w.post(t, "/server/restore", `{"archive":"`+archiveFile+`"}`); code != 202 {
				t.Fatalf("%d %v", code, body)
			}
			r.ec2.states, r.ec2.launch, r.ssm.online = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, now.Add(time.Second), []bool{true}
			tc.setUp(r)
			ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
			defer cancel()
			if err := r.launcher.FinishStart(ctx); err == nil || r.session(t).Phase != Failed {
				t.Fatalf("err=%v session=%+v", err, r.session(t))
			}
			w.wantReceipt(t, tc.name, archiveFile, now, tc.want)
			r.launcher.Now = func() time.Time { return now.Add(time.Hour) }
			r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameStopped}
			if code, body := w.post(t, "/server/start", ""); code != 202 {
				t.Fatalf("%d %v", code, body)
			}
			w.wantReceipt(t, tc.name+", then started", archiveFile, now, tc.want)
		})
	}
}

func TestARestoreConfirmedBeforeItsStartIsRecordedReadsRestored(t *testing.T) {
	r := restoreRig(t)
	gets := 0
	r.ssm.onInvocation = func() {
		r.ssm.putErr = errors.New("throttled")
		r.ssm.onGet = func() error {
			if gets++; gets == 2 {
				r.ssm.putErr = nil
			}
			return nil
		}
	}
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{success(restoredOutput)}
	if err := r.launcher.FinishStart(t.Context()); err == nil || r.session(t).Phase != Failed {
		t.Fatalf("err=%v session=%+v", err, r.session(t))
	}
	if receipt, err := r.launcher.validatedReceipt(r.session(t)); err != nil || receipt.Outcome != RestoreConfirmed {
		t.Fatalf("receipt=%+v err=%v", receipt, err)
	}
}

func TestRestoreReceiptOfEachRecord(t *testing.T) {
	const at = `"requested_at":"2026-10-11T15:50:00.987654321Z"`
	const key = `"restore_key":"instances/survival/crafty/keep/` + archiveFile + `"`
	receipt := func(outcome string) string {
		return `{"archive":"keep/` + archiveFile + `","accepted_at":"2026-10-11T15:50:00.987654321Z","outcome":"` + outcome + `"}`
	}
	overdue := strings.Replace(receipt("unconfirmed"), "15:50:00", "15:14:00", 1)
	for _, tc := range []struct{ name, record, want string }{
		{"new parameter", `{}`, "null"},
		{"start from before receipts", `{` + at + `,"phase":"ready","dns":"current"}`, "null"},
		{"restore under way from before receipts", `{` + at + `,"phase":"restoring",` + key + `}`, receipt("accepted")},
		{"overdue restore from before receipts", `{"requested_at":"2026-10-11T15:14:00.987654321Z","phase":"restoring",` + key + `}`, overdue},
		{"failed restore from before receipts", `{` + at + `,"phase":"failed","detail":"private","restore_command_id":"` + commandID + `",` + key + `}`, receipt("unconfirmed")},
		{"restore under way", `{` + at + `,"phase":"restoring",` + key + `,"last_restore":` + receipt("accepted") + `}`, receipt("accepted")},
		{"overdue restore", `{"requested_at":"2026-10-11T15:14:00.987654321Z","phase":"restoring",` + key + `,"last_restore":` + strings.Replace(overdue, "unconfirmed", "accepted", 1) + `}`, overdue},
		{"a start took over an accepted restore", `{` + at + `,"phase":"starting","last_restore":` + receipt("accepted") + `}`, receipt("unconfirmed")},
		{"a stop after a restore", `{` + at + `,"phase":"stopped","last_restore":` + receipt("restored") + `}`, receipt("restored")},
		{"another time zone", `{` + at + `,"phase":"ready","last_restore":` + strings.Replace(receipt("restored"), "15:50:00.987654321Z", "08:50:00.987654321-07:00", 1) + `}`, receipt("restored")},
		{"not an object", `[]`, ""},
		{"missing record", `null`, ""},
		{"unknown phase", `{"phase":"other"}`, ""},
		{"missing request", `{"phase":"restoring",` + key + `}`, ""},
		{"missing archive", `{` + at + `,"phase":"restoring"}`, ""},
		{"different request", `{` + at + `,"phase":"restoring",` + key + `,"last_restore":` + strings.Replace(receipt("accepted"), "15:50", "14:50", 1) + `}`, ""},
		{"not JSON", `last_restore`, ""},
		{"no such date", `{"phase":"stopped","requested_at":"2026-10-11T16:00:00Z","last_restore":` + strings.Replace(receipt("restored"), "20261016", "20261399", 1) + `}`, ""},
		{"a fraction of a second", `{"phase":"stopped","requested_at":"2026-10-11T16:00:00Z","last_restore":` + strings.Replace(receipt("restored"), "T031500Z", "T031500.5Z", 1) + `}`, ""},
		{"a path", `{"phase":"stopped","requested_at":"2026-10-11T16:00:00Z","last_restore":` + strings.Replace(receipt("restored"), "keep/", "instances/survival/crafty/", 1) + `}`, ""},
		{"no time", `{"phase":"stopped","requested_at":"2026-10-11T16:00:00Z","last_restore":{"archive":"` + archiveFile + `","outcome":"restored"}}`, ""},
		{"an unknown outcome", `{"phase":"stopped","requested_at":"2026-10-11T16:00:00Z","last_restore":` + receipt("done") + `}`, ""},
		{"another world's archive", `{` + at + `,"phase":"failed","restore_key":"instances/creative/crafty/` + archiveFile + `"}`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := restorable(t)
			w.survival.ssm.params[stateName] = tc.record
			wantCode, want, checked := 200, `{"world":"survival","receipt":`+tc.want+`}`, `{"world":"survival","receipt":`+tc.want+`,"eligible":true}`
			if tc.want == "" {
				wantCode, want, checked = 502, `{"code":"restore_unconfirmed"}`, `{"code":"restore_unconfirmed"}`
			}
			if code, body := w.report(t, "?world=survival"); code != wantCode || body != want {
				t.Errorf("%d %s, want %s", code, body, want)
			}
			if code, body := w.report(t, "?world=survival&check=1"); code != wantCode || body != checked {
				t.Errorf("checked: %d %s, want %s", code, body, checked)
			}
		})
	}
}

func TestARestoreFromBeforeReceiptsIsFinishedWithOne(t *testing.T) {
	r := restoreRig(t)
	if strings.Contains(r.ssm.params[stateName], "last_restore") {
		t.Fatalf("not a record from before receipts: %s", r.ssm.params[stateName])
	}
	if err := r.launcher.FinishStart(t.Context()); err != nil {
		t.Fatal(err)
	}
	if want := (RestoreReceipt{Archive: archiveFile, AcceptedAt: now.Add(-time.Minute).Format(time.RFC3339Nano), Outcome: RestoreConfirmed}); r.session(t).LastRestore != want {
		t.Fatalf("receipt %+v", r.session(t).LastRestore)
	}
}

func TestRestoreEligibilityIsWhatARestoreWouldAnswer(t *testing.T) {
	hour := now.Add(-time.Hour)
	for _, tc := range []struct {
		name     string
		host     ec2types.InstanceStateName
		launched time.Duration
		gameUp   bool
		session  Session
		idle     string
		want     int
	}{
		{name: "stopped", host: ec2types.InstanceStateNameStopped, want: 202},
		{name: "ready", host: ec2types.InstanceStateNameRunning, launched: time.Hour, gameUp: true, want: 409},
		{name: "maintenance", host: ec2types.InstanceStateNameRunning, launched: time.Hour, want: 409},
		{name: "booting", host: ec2types.InstanceStateNamePending, want: 409},
		{name: "stopping", host: ec2types.InstanceStateNameStopping, want: 409},
		{name: "terminated", host: ec2types.InstanceStateNameTerminated, want: 409},
		{name: "start just recorded", host: ec2types.InstanceStateNameStopped, session: Session{RequestedAt: now.Add(1 - stoppedGrace), Phase: Starting}, want: 409},
		{name: "start EC2 never made", host: ec2types.InstanceStateNameStopped, session: Session{RequestedAt: now.Add(-stoppedGrace), Phase: Starting}, want: 202},
		{name: "restore just recorded", host: ec2types.InstanceStateNameStopped, session: Session{RequestedAt: now, Phase: Restoring, RestoreKey: archiveKey}, want: 409},
		{name: "failed start", host: ec2types.InstanceStateNameRunning, launched: time.Hour, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed}, want: 202},
		{name: "failed start whose game answers", host: ec2types.InstanceStateNameRunning, launched: time.Hour, gameUp: true, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed}, want: 409},
		{name: "failed restore", host: ec2types.InstanceStateNameRunning, launched: time.Hour, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed, RestoreKey: archiveKey}, want: 202},
		{name: "failed restore under a game started by hand", host: ec2types.InstanceStateNameRunning, launched: time.Hour, gameUp: true, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed, RestoreKey: archiveKey}, want: 409},
		{name: "idle stop draining", host: ec2types.InstanceStateNameRunning, launched: time.Hour, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed}, idle: `{"launch_time":"2026-10-11T15:00:00Z","stop_requested":true}`, want: 409},
		{name: "idle stop unreadable", host: ec2types.InstanceStateNameRunning, launched: time.Hour, session: Session{RequestedAt: hour, LaunchTime: hour, Phase: Failed}, idle: `[]`, want: 502},
		{name: "host unreadable", want: 502},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := restorable(t)
			r := w.survival
			r.ec2.states, r.ec2.launch, r.gameUp = []ec2types.InstanceStateName{tc.host}, now.Add(-tc.launched), tc.gameUp
			if tc.host == "" {
				r.ec2.err = errors.New("arn:aws:ec2:us-east-1:123456789012:instance/" + hostID + " is not authorized")
			}
			r.setSession(t, tc.session)
			if tc.idle != "" {
				r.launcher.Config.IdleStopStateParameter = idleStateName
				r.ssm.params[idleStateName] = tc.idle
			}
			code, body := w.report(t, "?world=survival&check=1")
			switch {
			case tc.want == 502 && (code != 502 || body != `{"code":"restore_unconfirmed"}`):
				t.Errorf("%d %s", code, body)
			case tc.want != 502 && (code != 200 || !strings.HasSuffix(body, fmt.Sprintf(`,"eligible":%t}`, tc.want == 202))):
				t.Errorf("%d %s", code, body)
			}
			if code, answer := w.post(t, "/server/restore", `{"archive":"`+archiveFile+`"}`); code != tc.want {
				t.Errorf("the restore itself: %d %v", code, answer)
			}
		})
	}
}

func TestEligibilityIsUnconfirmedWhenTheGameCouldNotBeAskedInTime(t *testing.T) {
	w := newWorlds(t)
	r := w.survival
	r.ec2.states, r.ec2.launch = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, now.Add(-time.Hour)
	r.setSession(t, Session{RequestedAt: r.ec2.launch, LaunchTime: r.ec2.launch, Phase: Failed})
	r.launcher.Ping = func(ctx context.Context, _ string) (int, error) { <-ctx.Done(); return 0, ctx.Err() }
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
	defer cancel()
	log, _ := quiet()
	recorder := httptest.NewRecorder()
	(&Server{Launcher: w.worlds, Log: log}).Handler().ServeHTTP(recorder, httptest.NewRequest("GET", "/server/restore?world=survival&check=1", nil).WithContext(ctx))
	if recorder.Code != 502 || strings.TrimSpace(recorder.Body.String()) != `{"code":"restore_unconfirmed"}` {
		t.Fatalf("%d %s", recorder.Code, recorder.Body.String())
	}
}

func TestARestoreThatIsNotRecordedKeepsTheReceipt(t *testing.T) {
	w := restorable(t)
	earlier := RestoreReceipt{Archive: "20261015T031500Z.tar.gz", AcceptedAt: now.Add(-24 * time.Hour).Format(time.RFC3339Nano), Outcome: RestoreConfirmed}
	w.survival.setSession(t, Session{RequestedAt: now.Add(-time.Hour), Phase: Stopped, LastRestore: earlier})
	for _, tc := range []struct {
		archive string
		putErr  error
		code    int
	}{
		{"20261017T031500Z.tar.gz", nil, 404},
		{archiveFile, errors.New("denied"), 502},
	} {
		w.survival.ssm.putErr = tc.putErr
		if code, body := w.post(t, "/server/restore", `{"archive":"`+tc.archive+`"}`); code != tc.code {
			t.Fatalf("%s: %d %v", tc.archive, code, body)
		}
		w.wantReceipt(t, tc.archive, earlier.Archive, now.Add(-24*time.Hour), "restored")
	}
}

func TestAStaleFollowUpLeavesTheNewerReceipt(t *testing.T) {
	newer := acceptedRestore("20261015T031500Z.tar.gz", now)
	for name, answer := range map[string]ssm.GetCommandInvocationOutput{
		"confirmed": success(restoredOutput),
		"failed":    {Status: ssmtypes.CommandInvocationStatusFailed},
	} {
		r := restoreRig(t)
		later := Session{RequestedAt: now, Phase: Restoring, RestoreKey: "instances/survival/crafty/" + newer.Archive, LastRestore: newer}
		r.ssm.onInvocation = func() { r.setSession(t, later) }
		r.ssm.invocation = []ssm.GetCommandInvocationOutput{answer}
		if err := r.launcher.FinishStart(t.Context()); err == nil || r.session(t) != later {
			t.Fatalf("%s: err=%v session=%+v", name, err, r.session(t))
		}
	}
}

func TestARestoreAcceptedWhileTheGameIsAskedKeepsItsReceipt(t *testing.T) {
	launch := now.Add(-time.Hour)
	for name, tc := range map[string]struct {
		phase string
		up    bool
	}{
		"/server/start": {phase: Failed},
		"/server/stop":  {phase: Ready, up: true},
	} {
		w := restorable(t)
		r := w.survival
		r.ec2.states, r.ec2.launch = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, launch
		r.setSession(t, Session{RequestedAt: launch, LaunchTime: launch, Phase: tc.phase, LastRestore: acceptedRestore("20261015T031500Z.tar.gz", launch)})
		r.launcher.Ping = func(context.Context, string) (int, error) {
			r.setSession(t, Session{RequestedAt: now, LaunchTime: launch, Phase: Restoring, RestoreKey: archiveKey, LastRestore: acceptedRestore(archiveFile, now)})
			if tc.up {
				return 0, nil
			}
			return 0, errors.New("no answer")
		}
		log, _ := quiet()
		count := func() { t.Error("superseded request counted as a failure") }
		server := &Server{Launcher: w.worlds, Log: log, StartFailed: count, StopFailed: count}
		if code, body := serve(t, server, "POST", name); code != 502 {
			t.Fatalf("%s: %d %v", name, code, body)
		}
		w.wantReceipt(t, name, archiveFile, now, "accepted")
	}
}

func TestTheLongestFailedRestoreFitsItsParameter(t *testing.T) {
	world := strings.Repeat("w", 32)
	r := newWorldRig(world, "World", hostID, ec2types.InstanceStateNameStopped, 0)
	at := now.Add(123456789 * time.Nanosecond)
	r.launcher.Now = func() time.Time { return at }
	if _, started, err := r.launcher.Restore(t.Context(), "keep/"+archiveFile); err != nil || !started {
		t.Fatalf("started=%v err=%v", started, err)
	}
	request := r.session(t)
	for name, reason := range map[string]string{"fits": strings.Repeat("short", 180), "escaped": strings.Repeat("<", 5000), "cut inside a letter": "x" + strings.Repeat("é", 3000)} {
		session := request
		r.setSession(t, request)
		session.LaunchTime, session.RestoreAttemptedAt, session.DNS, session.RestoreCommandID = at, at, "current", commandID
		if err := r.launcher.fail(t.Context(), session, errors.New(reason)); err == nil || err.Error() != reason {
			t.Fatalf("%s: the run must report the whole reason and nothing else", name)
		}
		saved := r.session(t)
		if saved.Phase != Failed || saved.LastRestore != session.LastRestore || !strings.HasPrefix(reason, saved.Detail) || saved.Detail == "" || (name == "fits" && saved.Detail != reason) {
			t.Fatalf("%s: saved %+v", name, saved)
		}
	}
}

func TestAConcurrentRequestDoesNotCountAsAFailure(t *testing.T) {
	for _, test := range []struct {
		path, initial, concurrent string
	}{
		{"/server/start", Failed, Starting},
		{"/server/stop", Ready, Stopping},
	} {
		t.Run(test.path, func(t *testing.T) {
			w := restorable(t)
			r := w.survival
			launch := now.Add(-time.Hour)
			r.ec2.states, r.ec2.launch = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, launch
			r.setSession(t, Session{RequestedAt: launch, LaunchTime: launch, Phase: test.initial})
			other := Session{RequestedAt: now, LaunchTime: launch, Phase: test.concurrent}
			r.launcher.Ping = func(context.Context, string) (int, error) {
				r.setSession(t, other)
				if test.initial == Ready {
					return 0, nil
				}
				return 0, errors.New("game has not started")
			}
			log, _ := quiet()
			failures := 0
			count := func() { failures++ }
			server := &Server{Launcher: w.worlds, Log: log, StartFailed: count, StopFailed: count}
			code, answer := serveBody(t, server, "POST", test.path, `{"world":"survival"}`)
			if code != 200 || answer["state"] != test.concurrent || failures != 0 || r.ssm.puts != 0 || len(w.sent) != 0 {
				t.Fatalf("reply %d %v, failures=%d writes=%d work=%d", code, answer, failures, r.ssm.puts, len(w.sent))
			}
		})
	}
}

func TestOrdinaryStartAndStopDoNotDependOnTheBackupDate(t *testing.T) {
	w := restorable(t)
	r := w.survival
	old := RestoreReceipt{Archive: "20260230T031500Z.tar.gz", AcceptedAt: "unreadable", Outcome: RestoreFailed}
	r.setSession(t, Session{Phase: Failed, RequestedAt: now.Add(-time.Hour), LastRestore: old})
	if code, answer := w.report(t, "?world=survival&check=1"); code != 502 {
		t.Fatalf("invalid receipt: %d %s", code, answer)
	}
	if _, started, err := r.launcher.Start(t.Context()); err != nil || !started {
		t.Fatalf("start: %v", err)
	}
	r.ec2.states, r.ec2.launch = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}, now
	r.launcher.Ping = func(context.Context, string) (int, error) {
		r.setSession(t, Session{Phase: Ready, RequestedAt: now, LaunchTime: now, LastRestore: old})
		return 0, nil
	}
	if _, stopped, err := r.launcher.Stop(t.Context(), false); err != nil || !stopped {
		t.Fatalf("stop: %v", err)
	}
	if saved := r.session(t); saved.Phase != Stopping || saved.LastRestore != old {
		t.Fatalf("stop lost the existing record: %+v", saved)
	}
}

func TestTwoRequestsForOneBackupAtTheSameInstantHaveDistinctOwners(t *testing.T) {
	w := restorable(t)
	r := w.survival
	first := Session{RequestedAt: now, Phase: Failed, RestoreKey: archiveKey}
	r.setSession(t, first)
	w.wantReceipt(t, "legacy failure", archiveFile, now, "unconfirmed")
	if code, body := w.post(t, "/server/restore", `{"world":"survival","archive":"`+archiveFile+`"}`); code != 202 {
		t.Fatalf("retry: %d %v", code, body)
	}
	second := r.session(t)
	if !second.RequestedAt.After(now) {
		t.Fatal("two requests have the same owner")
	}
	if err := r.launcher.record(t.Context(), first, errors.New("late failure"), Failed); err != nil {
		t.Fatal(err)
	}
	w.wantReceipt(t, "after late failure", archiveFile, second.RequestedAt, "accepted")
}

func TestTheRestoreCommandReportedFailureAtHandoff(t *testing.T) {
	r := restoreRig(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	r.ssm.onInvocation = cancel
	r.ssm.invocation = []ssm.GetCommandInvocationOutput{{Status: ssmtypes.CommandInvocationStatusFailed, ResponseCode: 1}}
	if err := r.launcher.FinishStart(ctx); err == nil || r.followUps != 0 {
		t.Fatalf("failed command: err=%v handoffs=%d", err, r.followUps)
	}
	failed := r.session(t)
	if failed.LastRestore.Outcome != RestoreFailed || failed.Phase != Failed {
		t.Fatalf("lost the command result: %+v", failed)
	}
	duplicate := failed
	duplicate.LastRestore.Outcome = RestoreAccepted
	if err := r.launcher.record(t.Context(), duplicate, errors.New("timed out"), Failed); err != nil || r.session(t) != failed {
		t.Fatalf("a duplicate replaced the failure: %v", err)
	}
}

func TestAWorkerWithoutARequestCannotFailANewRestore(t *testing.T) {
	r := newWorlds(t).survival
	r.ec2.onDescribe = func() {
		r.setSession(t, Session{RequestedAt: now, Phase: Restoring, RestoreKey: archiveKey})
	}
	r.ec2.err = errors.New("EC2 unavailable")
	if err := r.launcher.FinishStart(t.Context()); err == nil || r.ssm.puts != 0 || r.session(t).Phase != Restoring {
		t.Fatalf("stale worker: err=%v writes=%d", err, r.ssm.puts)
	}
}
