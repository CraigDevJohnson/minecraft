package main

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	s3types "github.com/aws/aws-sdk-go-v2/service/s3/types"
)

func object(key string, size int64, modified time.Time) s3types.Object {
	return s3types.Object{Key: aws.String(key), Size: aws.Int64(size), LastModified: aws.Time(modified)}
}

func TestArchivesListsAWorldsArchivesNewestFirst(t *testing.T) {
	w := newWorlds(t)
	older, newer := now.Add(-48*time.Hour), now.Add(-time.Hour)
	// S3 lists in key order, over pages; the .sha256 beside each archive and anything else under the prefix is
	// not an archive.
	w.bucket.pages = [][]s3types.Object{
		{
			object("instances/creative/crafty/20261009T150000Z.tar.gz", 100, older),
			object("instances/creative/crafty/20261009T150000Z.tar.gz.sha256", 90, older),
		},
		{
			object("instances/creative/crafty/20261011T150000Z.tar.gz", 200, newer.In(time.FixedZone("PDT", -7*3600))),
			object("instances/creative/crafty/20261011T150000Z.tar.gz.sha256", 90, newer),
			object("instances/creative/crafty/notes.txt", 5, newer),
		},
	}
	list, err := w.worlds.Archives(context.Background(), "creative")
	if err != nil {
		t.Fatal(err)
	}
	want := ArchiveList{World: "creative", Archives: []Archive{
		{Name: "20261011T150000Z.tar.gz", Size: 200, Modified: newer.UTC()},
		{Name: "20261009T150000Z.tar.gz", Size: 100, Modified: older.UTC()},
	}}
	if fmt.Sprint(list) != fmt.Sprint(want) || list.Archives[0].Modified.Location() != time.UTC {
		t.Fatalf("list %+v", list)
	}
	// Only that world's own archives are asked for, in the bucket the function was given.
	if len(w.bucket.asked) != 2 || aws.ToString(w.bucket.asked[0].Bucket) != backupBucket || aws.ToString(w.bucket.asked[0].Prefix) != "instances/creative/crafty/" {
		t.Fatalf("asked %+v", w.bucket.asked)
	}
}

func TestArchivesListsOnlyCompleteKeptPairsAfterRegularArchives(t *testing.T) {
	w := newWorlds(t)
	prefix := "instances/survival/crafty/"
	w.bucket.pages = [][]s3types.Object{
		{
			object(prefix+archiveFile, 100, now),
			object(prefix+archiveFile+".sha256", 90, now),
			object(prefix+"keep/"+archiveFile, 100, now),
		},
		{
			object(prefix+"keep/"+archiveFile+".sha256", 90, now),
			object(prefix+"keep/20261017T031500Z.tar.gz", 200, now),
			object(prefix+"keep/20261017T031500Z.tar.gz.sha256", 90, now),
			object(prefix+"keep/20261018T031500Z.tar.gz", 300, now),
			object(prefix+"keep/keep/"+archiveFile, 100, now),
			object(prefix+"keep/keep/"+archiveFile+".sha256", 90, now),
			object("instances/creative/crafty/"+archiveFile, 100, now),
			object(archiveFile, 100, now),
		},
	}
	log, _ := quiet()
	code, body := serve(t, &Server{Launcher: w.worlds, Log: log}, "GET", "/server/archives?world=survival")
	rows, ok := body["archives"].([]any)
	if code != 200 || !ok || len(rows) != 3 {
		t.Fatalf("%d %v", code, body)
	}
	for i, name := range []string{archiveFile, "keep/20261017T031500Z.tar.gz", "keep/" + archiveFile} {
		row := rows[i].(map[string]any)
		kept, marked := row["kept"]
		if row["name"] != name || marked != (i > 0) || marked && kept != true {
			t.Fatalf("row %d: %v", i, row)
		}
	}
}

func TestArchivesLimitsTheChoicesAfterFilteringButRestoreCanReachOlderPairs(t *testing.T) {
	w := newWorlds(t)
	const prefix = "instances/survival/crafty/"
	page := []s3types.Object{}
	for minute := range 51 {
		made := time.Date(2026, 10, 11, 16, minute, 0, 0, time.UTC)
		key := prefix + made.Format("20060102T150405Z.tar.gz")
		page = append(page, object(key, 1, made), object(key+".sha256", 90, made))
	}
	kept := prefix + "keep/" + archiveFile
	w.bucket.pages = [][]s3types.Object{page, {
		object(prefix+archiveFile, 1, now),
		object(kept, 1, now), object(kept+".sha256", 90, now),
	}}
	list, err := w.worlds.Archives(t.Context(), "survival")
	if err != nil || len(list.Archives) != 50 {
		t.Fatalf("%d archives, err %v", len(list.Archives), err)
	}
	if list.Archives[0].Name != "20261011T165000Z.tar.gz" || list.Archives[49].Name != "20261011T160100Z.tar.gz" {
		t.Fatalf("first %s, last %s", list.Archives[0].Name, list.Archives[49].Name)
	}
	checkArchiveRestore(t, w, "20261011T160000Z.tar.gz", 202, "")
}

func TestArchivesOfAWorldWithoutAnyIsEmpty(t *testing.T) {
	w := newWorlds(t)
	list, err := w.worlds.Archives(context.Background(), "survival")
	if err != nil || list.World != "survival" || list.Archives == nil || len(list.Archives) != 0 {
		t.Fatalf("list %+v err %v", list, err)
	}
}

func TestArchivesRefusesAnUnknownWorldAndReportsS3(t *testing.T) {
	w := newWorlds(t)
	if _, err := w.worlds.Archives(context.Background(), "nether"); !errors.Is(err, ErrUnknownWorld) || len(w.bucket.asked) != 0 {
		t.Fatalf("err %v, asked %v", err, w.bucket.asked)
	}
	w.bucket.err = errors.New("AccessDenied")
	if _, err := w.worlds.Archives(context.Background(), "survival"); err == nil {
		t.Fatal("a listing S3 refused must fail")
	}
}

func TestArchiveChoicesAndRestoreRequireTheSameObjects(t *testing.T) {
	const prefix = "instances/survival/crafty/"
	const other = "instances/creative/crafty/" + archiveFile
	const kept = prefix + "keep/" + archiveFile
	const legacy = "20261010T235959Z.tar.gz"
	const cutoff = "20261011T000000Z.tar.gz"
	for _, tc := range []struct {
		name, archive string
		keys          []string
		status        int
		code          string
	}{
		{"missing", archiveFile, nil, 404, "archive_not_found"},
		{"checksum alone", archiveFile, []string{archiveKey + ".sha256"}, 404, "archive_not_found"},
		{"other world", archiveFile, []string{other, other + ".sha256"}, 404, "archive_not_found"},
		{"longer key", archiveFile, []string{archiveKey + ".part", archiveKey + ".sha256"}, 404, "archive_not_found"},
		{"only kept", archiveFile, []string{kept, kept + ".sha256"}, 404, "archive_not_found"},
		{"only ordinary", "keep/" + archiveFile, []string{archiveKey, archiveKey + ".sha256"}, 404, "archive_not_found"},
		{"wrong checksum", archiveFile, []string{archiveKey, other + ".sha256", kept + ".sha256", archiveKey + ".sha256.bak"}, 409, "archive_incomplete"},
		{"at cutoff", cutoff, []string{prefix + cutoff}, 409, "archive_incomplete"},
		{"before cutoff", legacy, []string{prefix + legacy}, 202, ""},
		{"kept before cutoff", "keep/" + legacy, []string{prefix + "keep/" + legacy, prefix + legacy + ".sha256"}, 409, "archive_incomplete"},
		{"split pair", archiveFile, []string{archiveKey, archiveKey + ".sha256"}, 202, ""},
		{"checksum listed first", archiveFile, []string{archiveKey + ".sha256", archiveKey}, 202, ""},
		{"split kept pair", "keep/" + archiveFile, []string{kept, kept + ".sha256"}, 202, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorlds(t)
			for _, key := range tc.keys {
				w.bucket.pages = append(w.bucket.pages, []s3types.Object{object(key, 100, now)})
			}
			log, _ := quiet()
			status, body := serve(t, &Server{Launcher: w.worlds, Log: log}, "GET", "/server/archives?world=survival")
			rows, ok := body["archives"].([]any)
			listed := slices.ContainsFunc(rows, func(row any) bool { return row.(map[string]any)["name"] == tc.archive })
			if status != 200 || !ok || listed != (tc.status == 202) {
				t.Errorf("GET %d %v", status, body)
			}
			checkArchiveRestore(t, w, tc.archive, tc.status, tc.code)
		})
	}
}

func TestRestoreRechecksTheSelectedWorldAfterListing(t *testing.T) {
	w := newWorlds(t)
	const creativeKey = "instances/creative/crafty/" + archiveFile
	w.bucket.pages = [][]s3types.Object{
		{object(creativeKey, 100, now), object(creativeKey+".sha256", 90, now)},
		{object(archiveKey, 100, now), object(archiveKey+".sha256", 90, now)},
	}
	log, _ := quiet()
	server := &Server{Launcher: w.worlds, Log: log}
	status, body := serve(t, server, "GET", "/server/archives?world=creative")
	rows, ok := body["archives"].([]any)
	if status != 200 || !ok || len(rows) != 1 || rows[0].(map[string]any)["name"] != archiveFile {
		t.Fatalf("GET %d %v", status, body)
	}
	w.bucket.pages = w.bucket.pages[1:]
	status, body = serveBody(t, server, "POST", "/server/restore", `{"world":"creative","archive":"`+archiveFile+`"}`)
	if status != 404 || body["code"] != "archive_not_found" || len(w.sent) != 0 {
		t.Errorf("POST %d %v, follow-ups %v", status, body, w.sent)
	}
	for _, r := range []*rig{w.creative, w.survival} {
		if r.ssm.puts != 0 || r.ec2.starts != 0 || len(r.ssm.commands) != 0 {
			t.Errorf("restore changed %s after deletion", r.launcher.Config.Instance)
		}
	}
}

func TestArchivesAndRestoreRefuseAnUnconfirmedListing(t *testing.T) {
	for _, tc := range []struct {
		name      string
		errPage   int
		truncated bool
	}{
		{"first page failed", 0, false},
		{"failure after a complete pair", 1, false},
		{"missing continuation token", 0, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := newWorlds(t)
			w.bucket.pages = [][]s3types.Object{{object(archiveKey, 100, now), object(archiveKey+".sha256", 90, now)}, {}}
			if tc.truncated {
				w.bucket.missingToken = true
			} else {
				w.bucket.err, w.bucket.errPage = errors.New("private S3 detail"), tc.errPage
			}
			log, _ := quiet()
			status, body := serve(t, &Server{Launcher: w.worlds, Log: log}, "GET", "/server/archives")
			if status != 502 || body["code"] != "archives_unconfirmed" || len(body) != 1 {
				t.Errorf("GET %d %v", status, body)
			}
			checkArchiveRestore(t, w, archiveFile, 502, "archives_unconfirmed")
		})
	}
}

func TestRestoreChecksTheArchiveOnlyForEligibleHosts(t *testing.T) {
	w := newWorlds(t)
	w.bucket.err = errors.New("unavailable")
	checkArchiveRestore(t, w, archiveKey, 400, "bad_request")
	checkArchiveRestore(t, w, "bad-name", 400, "bad_request")
	r := w.survival
	r.setSession(t, Session{Phase: Starting, RequestedAt: now.Add(-time.Second)})
	checkArchiveRestore(t, w, archiveFile, 409, "not_stopped")
	r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
	r.ec2.launch = now.Add(-time.Hour)
	r.setSession(t, Session{Phase: Failed, RequestedAt: r.ec2.launch, LaunchTime: r.ec2.launch, RestoreKey: archiveKey})
	r.gameUp = true
	checkArchiveRestore(t, w, archiveFile, 409, "not_stopped")
	r.gameUp = false
	w.bucket.err = nil
	checkArchiveRestore(t, w, archiveFile, 404, "archive_not_found")
	w.bucket.pages = [][]s3types.Object{{object(archiveKey, 100, now), object(archiveKey+".sha256", 90, now)}}
	checkArchiveRestore(t, w, archiveFile, 202, "")
}

func TestRestoreStandsDownIfAStartOvertakesTheArchiveCheck(t *testing.T) {
	for _, change := range []string{"new start", "new restore", "host booting", "game started by hand"} {
		t.Run(change, func(t *testing.T) {
			w := newWorlds(t)
			r := w.survival
			if change == "game started by hand" {
				r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNameRunning}
				r.ec2.launch = now.Add(-time.Hour)
				r.setSession(t, Session{Phase: Failed, RequestedAt: r.ec2.launch, LaunchTime: r.ec2.launch, RestoreKey: archiveKey})
			}
			w.bucket.pages = [][]s3types.Object{{object(archiveKey, 100, now), object(archiveKey+".sha256", 90, now)}}
			var latest string
			w.bucket.onList = func() {
				switch change {
				case "new start":
					r.setSession(t, Session{Phase: Starting, RequestedAt: now})
				case "new restore":
					r.setSession(t, Session{Phase: Restoring, RequestedAt: now, RestoreKey: archiveKey})
				case "host booting":
					r.ec2.states = []ec2types.InstanceStateName{ec2types.InstanceStateNamePending}
				case "game started by hand":
					r.gameUp = true
				}
				latest = r.ssm.params[stateName]
			}
			log, _ := quiet()
			server := &Server{Launcher: w.worlds, Log: log}
			status, reply := serveBody(t, server, "POST", "/server/restore", `{"archive":"`+archiveFile+`"}`)
			if status != 409 || reply["code"] != "not_stopped" || latest != r.ssm.params[stateName] || r.ssm.puts != 0 || r.ec2.starts != 0 || len(w.sent) != 0 {
				t.Fatalf("HTTP %d %v, writes=%d starts=%d follow-ups=%d", status, reply, r.ssm.puts, r.ec2.starts, len(w.sent))
			}
		})
	}
}

func TestRestoreRefusesIfTheHostOrSessionBecomesUnreadableDuringTheArchiveCheck(t *testing.T) {
	for _, service := range []string{"EC2", "SSM"} {
		t.Run(service, func(t *testing.T) {
			w := newWorlds(t)
			w.bucket.pages = [][]s3types.Object{{object(archiveKey, 100, now), object(archiveKey+".sha256", 90, now)}}
			w.bucket.onList = func() {
				if service == "EC2" {
					w.survival.ec2.err = errors.New("host unavailable")
				} else {
					w.survival.ssm.getErr = errors.New("session unavailable")
				}
			}
			checkArchiveRestore(t, w, archiveFile, 502, "restore_unconfirmed")
		})
	}
}

func checkArchiveRestore(t *testing.T, w *worldsRig, name string, want int, code string) {
	t.Helper()
	log, _ := quiet()
	failures := 0
	server := &Server{Launcher: w.worlds, Log: log, StartFailed: func() { failures++ }}
	r := w.survival
	before := r.ssm.params[stateName]
	reads := len(w.bucket.asked)
	status, body := serveBody(t, server, "POST", "/server/restore", fmt.Sprintf(`{"world":"survival","archive":%q}`, name))
	wantFailures := 0
	if want == 502 {
		wantFailures = 1
	}
	if status != want || failures != wantFailures {
		t.Errorf("restore %s: HTTP %d %v, failures %d, want %d %s", name, status, body, failures, want, code)
	}
	key := "instances/survival/crafty/" + name
	asked := w.bucket.asked[reads:]
	wantListing := code != "bad_request" && code != "not_stopped"
	if (len(asked) > 0) != wantListing {
		t.Errorf("restore listed %d pages for %s, want listing %v", len(asked), key, wantListing)
	}
	for _, page := range asked {
		if aws.ToString(page.Bucket) != backupBucket || aws.ToString(page.Prefix) != key {
			t.Errorf("listing bucket %q, prefix %q", aws.ToString(page.Bucket), aws.ToString(page.Prefix))
		}
	}
	if want != 202 {
		if body["code"] != code || code != "not_stopped" && len(body) != 1 {
			t.Errorf("refusal %v, want %s", body, code)
		}
		if r.ssm.puts != 0 || r.ssm.params[stateName] != before || r.ec2.starts != 0 || len(r.ssm.commands) != 0 || len(w.sent) != 0 {
			t.Fatalf("refused restore wrote %d times, started %d times, sent %d commands and %v", r.ssm.puts, r.ec2.starts, len(r.ssm.commands), w.sent)
		}
		return
	}
	starts := 1
	if r.ec2.states[0] == ec2types.InstanceStateNameRunning {
		starts = 0
	}
	wantTasks := []task{{Task: finishStartTask, World: "survival"}}
	if body["state"] != Starting || r.ec2.starts != starts || !slices.Equal(w.sent, wantTasks) || r.session(t).RestoreKey != key || r.ssm.puts != 1 {
		t.Fatalf("accepted restore %v, starts %d, follow-ups %v, session %+v", body, r.ec2.starts, w.sent, r.session(t))
	}
}
