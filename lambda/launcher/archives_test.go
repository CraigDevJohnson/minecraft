package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	s3types "github.com/aws/aws-sdk-go-v2/service/s3/types"
	"github.com/aws/smithy-go"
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

func TestArchivesLimitsTheOrdinaryChoicesAfterFilteringButRestoreCanReachOlderPairs(t *testing.T) {
	w := newWorlds(t)
	const prefix = "instances/survival/crafty/"
	page := []s3types.Object{}
	for minute := range 51 {
		made := time.Date(2026, 10, 11, 16, minute, 0, 0, time.UTC)
		key := prefix + made.Format("20060102T150405Z.tar.gz")
		page = append(page, object(key, 1, made), object(key+".sha256", 90, made))
	}
	w.bucket.pages = [][]s3types.Object{page, {
		object(prefix+archiveFile, 1, now),
		object(keptKey, 1, now), object(keptKey+".sha256", 90, now),
	}}
	list, err := w.worlds.Archives(t.Context(), "survival")
	if err != nil || len(list.Archives) != 51 {
		t.Fatalf("%d archives, err %v", len(list.Archives), err)
	}
	if list.Archives[0].Name != "20261011T165000Z.tar.gz" || list.Archives[49].Name != "20261011T160100Z.tar.gz" || list.Archives[50].Name != keptFile {
		t.Fatalf("first %s, last ordinary %s, last %s", list.Archives[0].Name, list.Archives[49].Name, list.Archives[50].Name)
	}
	checkArchiveRestore(t, w, "20261011T160000Z.tar.gz", 202, "")
}

func TestArchivesListsEveryKeptPairAfterTheNewestOrdinaryArchives(t *testing.T) {
	const prefix = "instances/survival/crafty/"
	for name, kept := range map[string][]string{
		"one kept pair":    {"keep/20261010T120000Z.tar.gz"},
		"three kept pairs": {"keep/20261010T120000Z.tar.gz", "keep/20261009T120000Z.tar.gz", "keep/20261008T120000Z.tar.gz"},
	} {
		t.Run(name, func(t *testing.T) {
			w := newWorlds(t)
			page := []s3types.Object{}
			for _, name := range slices.Backward(kept) {
				page = append(page, object(prefix+name, 1, now), object(prefix+name+".sha256", 90, now))
			}
			want := []string{}
			for minute := range 52 {
				made := time.Date(2026, 10, 11, 16, minute, 0, 0, time.UTC)
				name := made.Format("20060102T150405Z.tar.gz")
				page = append(page, object(prefix+name, 1, made), object(prefix+name+".sha256", 90, made))
				want = append(want, name)
			}
			slices.Reverse(want)
			want = append(want[:50], kept...)
			w.bucket.pages = [][]s3types.Object{page}
			list, err := w.worlds.Archives(t.Context(), "survival")
			if err != nil {
				t.Fatal(err)
			}
			got := []string{}
			for i, archive := range list.Archives {
				if archive.Kept != (i >= 50) {
					t.Errorf("row %d: %+v", i, archive)
				}
				got = append(got, archive.Name)
			}
			if !slices.Equal(got, want) {
				t.Fatalf("listed %q, want %q", got, want)
			}
		})
	}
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

const (
	keptFile  = "keep/" + archiveFile
	keptKey   = "instances/survival/crafty/" + keptFile
	newerFile = "20261017T031500Z.tar.gz"
	newerKey  = "instances/survival/crafty/" + newerFile
)

func releaseWithSplitPairs(t *testing.T) *worldsRig {
	w := newWorlds(t)
	w.holds(newerKey, keptKey)
	w.bucket.pages = append(w.bucket.pages, []s3types.Object{object(newerKey+".sha256", 90, now), object(keptKey+".sha256", 90, now)})
	return w
}

func (w *worldsRig) holds(keys ...string) {
	page := []s3types.Object{}
	for _, key := range keys {
		page = append(page, object(key, 100, now))
	}
	w.bucket.pages = [][]s3types.Object{page}
}

func (w *worldsRig) wantRelease(t *testing.T, body string, status int, code string, deleted ...string) {
	t.Helper()
	before, sent, listed := w.bucket.keys(), len(w.bucket.deleteRequests), len(w.bucket.asked)
	log, logged := quiet()
	server := &Server{Launcher: w.worlds, Log: log, StartFailed: func() { t.Error("a release counted as a failed start") }}
	got, answer := serveBody(t, server, "POST", "/server/archives/release", body)
	if got != status || code != "" && (answer["code"] != code || len(answer) != 1) {
		t.Fatalf("%s: %d %v, want %d %s", body, got, answer, status, code)
	}
	for _, page := range w.bucket.asked[listed:] {
		if aws.ToString(page.Bucket) != backupBucket || aws.ToString(page.Prefix) != "instances/survival/crafty/" {
			t.Fatalf("listing bucket %q, prefix %q", aws.ToString(page.Bucket), aws.ToString(page.Prefix))
		}
	}
	asked := []string{}
	for _, input := range w.bucket.deleteRequests[sent:] {
		if aws.ToString(input.Bucket) != backupBucket || input.VersionId != nil {
			t.Fatalf("delete %+v", input)
		}
		asked = append(asked, aws.ToString(input.Key))
	}
	if !slices.Equal(asked, deleted) {
		t.Fatalf("%s: deleted %q, want %q", body, asked, deleted)
	}
	want := slices.DeleteFunc(before, func(key string) bool { return slices.Contains(deleted, key) && w.bucket.deleteErrs[key] == nil })
	if held := w.bucket.keys(); !slices.Equal(held, want) {
		t.Fatalf("%s: the bucket holds %q, want %q", body, held, want)
	}
	if status == 502 && strings.Contains(logged.String(), "private") {
		t.Fatalf("an AWS message was logged: %s", logged.String())
	}
}

func releaseBody(archive string) string {
	return fmt.Sprintf(`{"world":"survival","archive":%q}`, archive)
}

func TestReleaseDeletesAKeptArchiveThenItsChecksum(t *testing.T) {
	for name, tc := range map[string]struct {
		caller func(*http.Request) bool
		body   string
	}{
		"a site's role":              {func(*http.Request) bool { return false }, releaseBody(keptFile)},
		"an operator":                {anyone, releaseBody(keptFile)},
		"the first world by default": {anyone, `{"archive":"` + keptFile + `"}`},
	} {
		t.Run(name, func(t *testing.T) {
			w := releaseWithSplitPairs(t)
			log, _ := quiet()
			server := &Server{Launcher: w.worlds, Log: log, Operator: tc.caller}
			code, answer := serveBody(t, server, "POST", "/server/archives/release", tc.body)
			if code != 200 || len(answer) != 2 || answer["world"] != "survival" || answer["released"] != keptFile {
				t.Fatalf("%d %v", code, answer)
			}
			if held := w.bucket.keys(); !slices.Equal(held, []string{newerKey, newerKey + ".sha256"}) {
				t.Fatalf("the bucket holds %q", held)
			}
			if d := w.bucket.deleteRequests; len(d) != 2 || aws.ToString(d[0].Key) != keptKey || aws.ToString(d[1].Key) != keptKey+".sha256" {
				t.Fatalf("deletes %+v", d)
			}
			if w.survival.ssm.puts != 0 || w.survival.ec2.starts != 0 || len(w.survival.ssm.commands) != 0 || len(w.sent) != 0 {
				t.Fatal("a release touched the host or its record")
			}
			w.wantRelease(t, tc.body, 404, "archive_not_found")
		})
	}
}

func TestReleaseNeedsANewerCompleteOrdinaryArchive(t *testing.T) {
	const prefix = "instances/survival/crafty/"
	kept := []string{keptKey, keptKey + ".sha256"}
	pair := func(key string) []string { return []string{key, key + ".sha256"} }
	for name, others := range map[string][]string{
		"nothing else":                   nil,
		"the archive it was copied from": pair(archiveKey),
		"an older one":                   pair(prefix + "20261016T031459Z.tar.gz"),
		"a newer one without a checksum": {newerKey},
		"a newer checksum alone":         {newerKey + ".sha256"},
		"a newer kept one":               pair(prefix + "keep/" + newerFile),
		"another world's":                pair("instances/creative/crafty/" + newerFile),
		"a name that is no date":         pair(prefix + "20261399T031500Z.tar.gz"),
	} {
		t.Run(name, func(t *testing.T) {
			w := newWorlds(t)
			w.holds(append(slices.Clone(kept), others...)...)
			w.wantRelease(t, releaseBody(keptFile), 409, "no_newer_archive")
		})
	}
	t.Run("half released", func(t *testing.T) {
		w := newWorlds(t)
		w.holds(keptKey + ".sha256")
		w.wantRelease(t, releaseBody(keptFile), 409, "no_newer_archive")
	})

	t.Run("S3 stored the older archive later", func(t *testing.T) {
		w := newWorlds(t)
		w.bucket.pages = [][]s3types.Object{{
			object(keptKey, 100, now), object(keptKey+".sha256", 90, now),
			object(archiveKey, 100, now.Add(time.Hour)), object(archiveKey+".sha256", 90, now.Add(time.Hour)),
		}}
		w.wantRelease(t, releaseBody(keptFile), 409, "no_newer_archive")
	})

	t.Run("a legacy archive still needs a separate checksum", func(t *testing.T) {
		const legacy, legacyKept = prefix + "20261010T120000Z.tar.gz", "keep/20261009T120000Z.tar.gz"
		w := newWorlds(t)
		w.holds(prefix+legacyKept, prefix+legacyKept+".sha256", legacy)
		w.wantRelease(t, releaseBody(legacyKept), 409, "no_newer_archive")
		w.holds(prefix+legacyKept, prefix+legacyKept+".sha256", legacy, legacy+".sha256")
		w.wantRelease(t, releaseBody(legacyKept), 200, "", prefix+legacyKept, prefix+legacyKept+".sha256")
	})
}

func TestReleaseOfARestoredArchiveNeedsAnArchiveSinceTheRestore(t *testing.T) {
	accepted := time.Date(2026, 10, 18, 12, 0, 0, 500_000_000, time.UTC)
	for _, outcome := range []string{RestoreAccepted, RestoreConfirmed, RestoreFailed} {
		for _, tc := range []struct {
			name, restored, made string
			at                   time.Time
			status               int
		}{
			{"none since", keptFile, "20261017T031500Z", accepted, 409},
			{"half a second before", keptFile, "20261018T120000Z", accepted, 409},
			{"in the same instant", keptFile, "20261018T120000Z", accepted.Truncate(time.Second), 409},
			{"after it", keptFile, "20261018T120001Z", accepted, 200},
			{"another archive restored", archiveFile, "20261017T031500Z", accepted, 200},
			{"a restore from before the kept archive", keptFile, "20261016T031500Z", accepted.AddDate(0, -1, 0), 409},
		} {
			t.Run(outcome+" "+tc.name, func(t *testing.T) {
				w := newWorlds(t)
				made := "instances/survival/crafty/" + tc.made + ".tar.gz"
				w.holds(keptKey, keptKey+".sha256", made, made+".sha256")
				w.survival.setSession(t, Session{Phase: Stopped, RequestedAt: accepted.Add(time.Hour), LastRestore: RestoreReceipt{
					Archive: tc.restored, AcceptedAt: tc.at.Format(time.RFC3339Nano), Outcome: outcome,
				}})
				if tc.status == 200 {
					w.wantRelease(t, releaseBody(keptFile), 200, "", keptKey, keptKey+".sha256")
					return
				}
				w.wantRelease(t, releaseBody(keptFile), 409, "no_newer_archive")
			})
		}
	}

	t.Run("a record without a receipt", func(t *testing.T) {
		w := releaseWithSplitPairs(t)
		w.survival.setSession(t, Session{Phase: Failed, RequestedAt: accepted, RestoreKey: keptKey})
		w.wantRelease(t, releaseBody(keptFile), 409, "no_newer_archive")
	})
}

func TestReleaseWaitsForARestoreOfThatArchive(t *testing.T) {
	restoring := func(r *rig, archive string, at time.Time) Session {
		return Session{Phase: Restoring, RequestedAt: at, RestoreKey: r.launcher.restoreKey(archive), LastRestore: acceptedRestore(archive, at)}
	}
	t.Run("same copy even past the deadline", func(t *testing.T) {
		w := releaseWithSplitPairs(t)
		for _, at := range []time.Time{now, now.Add(-2 * restoreDeadline)} {
			w.survival.setSession(t, restoring(w.survival, keptFile, at))
			w.wantRelease(t, releaseBody(keptFile), 409, "restore_in_progress")
		}
	})
	t.Run("restore accepted during listing", func(t *testing.T) {
		w := releaseWithSplitPairs(t)
		w.bucket.onList = func() { w.survival.setSession(t, restoring(w.survival, keptFile, now)) }
		w.wantRelease(t, releaseBody(keptFile), 409, "restore_in_progress")
	})
	t.Run("different archive or world", func(t *testing.T) {
		w := releaseWithSplitPairs(t)
		w.survival.setSession(t, restoring(w.survival, archiveFile, now))
		w.creative.setSession(t, restoring(w.creative, keptFile, now))
		w.wantRelease(t, releaseBody(keptFile), 200, "", keptKey, keptKey+".sha256")
	})
}

func TestReleaseRefusesWhatItCannotConfirm(t *testing.T) {
	private := &smithy.GenericAPIError{Code: "AccessDenied", Message: "private role"}
	for name, setUp := range map[string]func(w *worldsRig){
		"the first page failed":      func(w *worldsRig) { w.bucket.err = private },
		"the second page failed":     func(w *worldsRig) { w.bucket.err, w.bucket.errPage = private, 1 },
		"the listing was cut short":  func(w *worldsRig) { w.bucket.missingToken = true },
		"the record cannot be read":  func(w *worldsRig) { w.survival.ssm.getErr = private },
		"the record is not a record": func(w *worldsRig) { w.survival.ssm.params[stateName] = `"private"` },
		"the phase is unknown":       func(w *worldsRig) { w.survival.setSession(t, Session{Phase: "private", RequestedAt: now}) },
		"the receipt has no time": func(w *worldsRig) {
			w.survival.setSession(t, Session{Phase: Stopped, RequestedAt: now, LastRestore: RestoreReceipt{Archive: keptFile, AcceptedAt: "private", Outcome: RestoreConfirmed}})
		},
		"the receipt has no outcome": func(w *worldsRig) {
			w.survival.setSession(t, Session{Phase: Stopped, RequestedAt: now, LastRestore: RestoreReceipt{Archive: archiveFile, AcceptedAt: now.Format(time.RFC3339Nano)}})
		},
		"a restore without its record": func(w *worldsRig) { w.survival.setSession(t, Session{Phase: Restoring, RequestedAt: now}) },
	} {
		t.Run(name, func(t *testing.T) {
			w := releaseWithSplitPairs(t)
			setUp(w)
			code := "release_unconfirmed"
			if w.bucket.err != nil || w.bucket.missingToken {
				code = "archives_unconfirmed"
			}
			w.wantRelease(t, releaseBody(keptFile), 502, code)
		})
	}
}

func TestReleaseFinishesWhatAnEarlierOneLeft(t *testing.T) {
	refused := &smithy.GenericAPIError{Code: "AccessDenied", Message: "private role"}
	w := releaseWithSplitPairs(t)
	w.bucket.deleteErrs = map[string]error{keptKey: refused}
	w.wantRelease(t, releaseBody(keptFile), 502, "release_unconfirmed", keptKey)
	w.bucket.deleteErrs = map[string]error{keptKey + ".sha256": refused}
	w.wantRelease(t, releaseBody(keptFile), 502, "release_unconfirmed", keptKey, keptKey+".sha256")
	w.bucket.deleteErrs = nil
	w.wantRelease(t, releaseBody(keptFile), 200, "", keptKey+".sha256")
	w.wantRelease(t, releaseBody(keptFile), 404, "archive_not_found")
}

func TestReleaseOfAKeptArchiveWithoutAChecksum(t *testing.T) {
	w := newWorlds(t)
	w.holds(newerKey, newerKey+".sha256", keptKey)
	w.wantRelease(t, releaseBody(keptFile), 200, "", keptKey)
}

func TestReleaseTakesOnlyAKeptArchivesName(t *testing.T) {
	w := releaseWithSplitPairs(t)
	bodies := map[string]string{
		"no body":              "",
		"not JSON":             keptFile,
		"null":                 "null",
		"no archive":           `{"world":"survival"}`,
		"a number":             `{"archive":20261016}`,
		"over 1 KiB":           releaseBody(keptFile) + strings.Repeat(" ", 1<<10),
		"over 1 KiB of fields": `{"archive":"` + keptFile + `","padding":"` + strings.Repeat("x", 1<<10) + `"}`,
	}
	for _, archive := range []string{
		"", archiveFile, archiveFile + ".sha256", keptFile + ".sha256", keptKey, archiveKey, "/" + keptFile,
		"instances/creative/crafty/" + keptFile, "keep/../" + archiveFile, "../creative/crafty/" + keptFile, "keep/keep/" + archiveFile,
		"keep//" + archiveFile, "keep/", "keep/*", keptFile + "\n", keptFile + "?versionId=1", "keep/20261399T031500Z.tar.gz",
		"keep/00000101T000000Z.tar.gz", "Keep/" + archiveFile,
	} {
		bodies[archive] = releaseBody(archive)
	}
	for name, body := range bodies {
		t.Run(name, func(t *testing.T) { w.wantRelease(t, body, 400, "bad_request") })
	}
	w.wantRelease(t, `{"world":"nether","archive":"`+keptFile+`"}`, 409, "unknown_world")
	if len(w.bucket.asked) != 0 {
		t.Fatalf("a refused request listed %d pages", len(w.bucket.asked))
	}
}
