package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/aws/smithy-go"

	s3types "github.com/aws/aws-sdk-go-v2/service/s3/types"
)

const (
	firstStop  = "20261220T031000Z"
	secondStop = "20261221T041500Z"
	alexUUID   = "a1e00000-0000-4000-8000-000000000001"
)

func fixture(t *testing.T, name string) []byte {
	t.Helper()
	content, err := os.ReadFile(filepath.Join("..", "..", "tests", "fixtures", "family-goals", name))
	if err != nil {
		t.Fatal(err)
	}
	return content
}

func stampTime(t *testing.T, stamp string) time.Time {
	t.Helper()
	at, err := time.Parse(stampLayout, stamp)
	if err != nil {
		t.Fatal(err)
	}
	return at
}

type goalRig struct {
	*worldsRig
	reads int // GetParameter calls on the allowlist
}

func newGoalRig(t *testing.T) *goalRig {
	t.Helper()
	g := &goalRig{worldsRig: newWorlds(t)}
	g.archive("survival", firstStop, true)
	g.archive("survival", secondStop, true)
	g.bucket.objects = map[string][]byte{
		readingKey("survival", stampTime(t, firstStop)):  fixture(t, "reading-before.json"),
		readingKey("survival", stampTime(t, secondStop)): fixture(t, "reading-after.json"),
	}
	g.shared.params[allowlistName] = string(fixture(t, "allowlist.json"))
	g.shared.onGet = func() error { g.reads++; return nil }
	return g
}

func (g *goalRig) archive(world, stamp string, checksum bool) {
	prefix := "instances/" + world + "/crafty/" + stamp + ".tar.gz"
	page := []s3types.Object{object(prefix, 1000, now)}
	if checksum {
		page = append(page, object(prefix+".sha256", 90, now))
	}
	if len(g.bucket.pages) == 0 {
		g.bucket.pages = [][]s3types.Object{nil}
	}
	g.bucket.pages[0] = append(g.bucket.pages[0], page...)
}

func (g *goalRig) reading(t *testing.T, world, stamp, body string) {
	t.Helper()
	g.bucket.objects[readingKey(world, stampTime(t, stamp))] = []byte(body)
}

func goal(t *testing.T, counter string, before string, leaderboard bool) ContributionQuery {
	t.Helper()
	return ContributionQuery{World: "survival", Counter: counter, Start: stampTime(t, firstStop), Before: stampTime(t, before), Leaderboard: leaderboard}
}

func asJSON(t *testing.T, value any) string {
	t.Helper()
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return string(encoded)
}

func sameJSON(t *testing.T, got any, want []byte) {
	t.Helper()
	var wanted any
	if err := json.Unmarshal(want, &wanted); err != nil {
		t.Fatal(err)
	}
	var gotten any
	if err := json.Unmarshal([]byte(asJSON(t, got)), &gotten); err != nil {
		t.Fatal(err)
	}
	if fmt.Sprint(gotten) != fmt.Sprint(wanted) {
		t.Fatalf("got\n%s\nwant\n%s", asJSON(t, got), want)
	}
}

func TestTheHostAndTheLauncherAgreeOnAPlayersDigest(t *testing.T) {
	if !strings.Contains(string(fixture(t, "reading-before.json")), `"`+readingDigest("survival", alexUUID)+`"`) {
		t.Fatalf("the digest %s is not in the host's reading", readingDigest("survival", alexUUID))
	}
	if readingDigest("survival", alexUUID) == readingDigest("creative", alexUUID) {
		t.Fatal("a digest must belong to its world")
	}
}

func TestTotalsAnswersTheNewestConfirmedStopAndNoPlayer(t *testing.T) {
	g := newGoalRig(t)
	totals, err := g.worlds.Totals(context.Background(), "survival")
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, totals, fixture(t, "totals-after.json"))
	if len(g.bucket.got) != 1 || g.bucket.got[0] != "instances/survival/readings/"+secondStop+".json" || g.reads != 0 {
		t.Fatalf("read %v, allowlist %d times", g.bucket.got, g.reads)
	}
	if strings.Contains(asJSON(t, totals), "AlexTest") {
		t.Fatal("the totals name a player")
	}
}

func TestTotalsOfTheFirstStopAreTheContractsExample(t *testing.T) {
	g := newGoalRig(t)
	g.bucket.pages = nil
	g.archive("survival", firstStop, true)
	totals, err := g.worlds.Totals(context.Background(), "survival")
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, totals, fixture(t, "totals-before.json"))
}

func TestAGoalRanksPositiveContributionsOfTheSelectedCounterOverTheGoalPeriod(t *testing.T) {
	g := newGoalRig(t)
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, answer, fixture(t, "contributions-after.json"))
	again, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil || asJSON(t, again) != asJSON(t, answer) {
		t.Fatalf("a second read must give the same answer: %v %s", err, asJSON(t, again))
	}
	// A new goal on another counter starts from the same baseline for that counter alone: logs went 100 to 125.
	logs, err := g.worlds.Contributions(context.Background(), goal(t, "logs", "20261222T070000Z", true))
	if err != nil || logs.Total != 25 || len(*logs.Players) != 3 {
		t.Fatalf("logs %+v %v", logs, err)
	}
	for _, row := range *logs.Players {
		if row.Name == "AlexTest" && row.Score != 10 || row.Name == "Bedrock Two" && row.Score != 5 || row.Name == "BuilderTest" && row.Score != 10 {
			t.Fatalf("row %+v", row)
		}
	}
}

func TestADisabledLeaderboardNamesNoOneAndReadsNoAllowlist(t *testing.T) {
	g := newGoalRig(t)
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", false))
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, answer, fixture(t, "contributions-private-after.json"))
	encoded := asJSON(t, answer)
	if strings.Contains(encoded, "players") || strings.Contains(encoded, "AlexTest") || g.reads != 0 {
		t.Fatalf("%s, allowlist read %d times", encoded, g.reads)
	}
}

func TestTheGoalOnTheBaselineStopItselfIsZeroWithAnEmptyArray(t *testing.T) {
	g := newGoalRig(t)
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261220T120000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	want := `{"world":"survival","counter":"diamond_ore","start":"2026-12-20T03:10:00Z","taken_at":"2026-12-20T03:10:00Z","total":0,"players":[]}`
	if asJSON(t, answer) != want {
		t.Fatalf("%s", asJSON(t, answer))
	}
	if len(g.bucket.got) != 1 {
		t.Fatalf("read %v", g.bucket.got)
	}
}

func TestTheCutoffIsExclusiveAndNoPlayAfterTheDeadlineCounts(t *testing.T) {
	g := newGoalRig(t)
	// A stop exactly at the cutoff is not before it, so the goal ends with the earlier stop.
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", secondStop, true))
	if err != nil || answer.Total != 0 || answer.TakenAt != "2026-12-20T03:10:00Z" {
		t.Fatalf("%+v %v", answer, err)
	}
	g.archive("survival", "20261230T120000Z", true)
	g.reading(t, "survival", "20261230T120000Z", strings.ReplaceAll(string(fixture(t, "reading-after.json")), "2026-12-21T04:15:00Z", "2026-12-30T12:00:00Z"))
	before, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, before, fixture(t, "contributions-after.json"))
}

func TestCompletedGoalKeepsItsFinalSampleAfterArchivePruning(t *testing.T) {
	g := newGoalRig(t)
	q := goal(t, "diamond_ore", "20261222T070000Z", false)
	before, err := g.worlds.Contributions(context.Background(), q)
	if err != nil || before.Total != 12 {
		t.Fatalf("before pruning: %v %v", before, err)
	}
	// Only the older weekly archive and later stops remain after pruning.
	g.bucket.pages = nil
	g.archive("survival", firstStop, true)
	for hour := 0; hour < 14; hour++ {
		g.archive("survival", fmt.Sprintf("20261223T%02d0000Z", hour), true)
	}
	const prefix = "instances/survival/readings/confirmed/"
	g.bucket.objects[prefix+secondStop] = nil
	g.bucket.objects["instances/creative/readings/confirmed/20261222T010000Z"] = nil
	g.bucket.objects[prefix+"20261222T020000Z.json"] = nil
	g.bucket.objects[prefix+"20261222T070000Z"] = nil
	after, err := g.worlds.Contributions(context.Background(), q)
	if err != nil || after.Total != before.Total || after.TakenAt != before.TakenAt {
		t.Fatalf("after pruning: %v %v", after, err)
	}
	g.bucket.pages[0] = g.bucket.pages[0][2:]
	after, err = g.worlds.Contributions(context.Background(), q)
	if err != nil || after.Total != 12 {
		t.Fatalf("no weekly archive: %v %v", after, err)
	}
	g.bucket.objects[prefix+"20261222T010000Z"] = nil
	if _, err := g.worlds.Contributions(context.Background(), q); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("pruned stop missing its reading: %v", err)
	}
}

func TestARemovedPlayersScoreStillCountsInTheTotalButHasNoRow(t *testing.T) {
	g := newGoalRig(t)
	g.shared.params[allowlistName] = `[{"edition":"java","uuid":"a1e00000-0000-4000-8000-000000000001","name":"AlexTest"},{"edition":"bedrock","uuid":"00000000-0000-0000-0009-000000000002","name":"Bedrock Two"}]`
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	if answer.Total != 12 || len(*answer.Players) != 2 || strings.Contains(asJSON(t, answer), "BuilderTest") {
		t.Fatalf("%s", asJSON(t, answer))
	}
	g.shared.params[allowlistName] = `[]`
	answer, err = g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil || answer.Total != 12 || answer.Players == nil || len(*answer.Players) != 0 {
		t.Fatalf("%s %v", asJSON(t, answer), err)
	}
}

func TestAPlayerOnTheAllowlistWhoDidNotPlayHasNoRowAndAnUnreadableAllowlistIsNotAnEmptyOne(t *testing.T) {
	g := newGoalRig(t)
	g.shared.params[allowlistName] = string(fixture(t, "allowlist.json"))[:len(fixture(t, "allowlist.json"))-3] + `,{"edition":"java","uuid":"c0de0000-0000-4000-8000-000000000009","name":"IdleTest"}]`
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil || len(*answer.Players) != 3 || strings.Contains(asJSON(t, answer), "IdleTest") {
		t.Fatalf("%s %v", asJSON(t, answer), err)
	}
	g.shared.params[allowlistName] = `{"not":"a list"}`
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("an unreadable allowlist: %v", err)
	}
	g.shared.getErr = errors.New("AWS is down")
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("an unavailable allowlist: %v", err)
	}
}

func TestTheLeaderboardRefusesConflictingNamesAndMalformedPlayerRecords(t *testing.T) {
	for _, list := range []string{
		`[{"edition":"java","uuid":"` + alexUUID + `","name":"AlexTest"},{"edition":"java","uuid":"` + alexUUID + `","name":"BuilderTest"}]`,
		`[{"edition":"java","uuid":"` + alexUUID + `","name":"not a java name"}]`,
		`[{"edition":"bedrock","uuid":"` + alexUUID + `","name":""}]`,
		`[{"edition":"other","uuid":"` + alexUUID + `","name":"AlexTest"}]`,
		`null`,
	} {
		g := newGoalRig(t)
		g.shared.params[allowlistName] = list
		if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Errorf("unreliable allowlist returned %v", err)
		}
		if p, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", false)); err != nil || p.Total != 12 || p.Players != nil {
			t.Error("family-only read depended on names")
		}
	}
}

func TestTiesShareARankAndOrderByNameThenEdition(t *testing.T) {
	g := newGoalRig(t)
	uuids := map[string]string{"zed": "00000000-0000-0000-0001-000000000001", "Bob": "00000000-0000-0000-0001-000000000002",
		"alex": "00000000-0000-0000-0001-000000000003", "Alex": "00000000-0000-0000-0001-000000000004", "top": "00000000-0000-0000-0001-000000000005"}
	scores := map[string]int{"zed": 5, "Bob": 5, "alex": 5, "Alex": 5, "top": 9}
	var list, players []string
	for name, uuid := range uuids {
		edition := "java"
		if name == "Alex" {
			edition = "bedrock"
		}
		list = append(list, fmt.Sprintf(`{"edition":%q,"uuid":%q,"name":%q}`, edition, uuid, name))
		players = append(players, fmt.Sprintf(`%q:{"diamond_ore":%d,"logs":0,"mob_kills":0,"crafted":0,"ender_dragon":0}`, readingDigest("survival", uuid), scores[name]))
	}
	g.shared.params[allowlistName] = "[" + strings.Join(list, ",") + "]"
	g.reading(t, "survival", firstStop, `{"schema":1,"world":"survival","taken_at":"2026-12-20T03:10:00Z","players":{}}`)
	g.reading(t, "survival", secondStop, `{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":{`+strings.Join(players, ",")+`}}`)
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	var order []string
	for _, row := range *answer.Players {
		order = append(order, fmt.Sprintf("%s/%s:%d:%d", row.Name, row.Edition, row.Score, row.Rank))
	}
	if got, want := strings.Join(order, " "), "top/java:9:1 Alex/bedrock:5:2 alex/java:5:2 Bob/java:5:2 zed/java:5:2"; got != want {
		t.Fatalf("got %s want %s", got, want)
	}
}

func TestARestoreNeverMakesAScoreNegativeAndAPlayerNewerThanTheBaselineStartsAtZero(t *testing.T) {
	g := newGoalRig(t)
	alex, bedrock, builder := alexUUID, "00000000-0000-0000-0009-000000000002", "b0b00000-0000-4000-8000-000000000003"
	row := func(uuid string, diamonds int) string {
		return fmt.Sprintf(`%q:{"diamond_ore":%d,"logs":0,"mob_kills":0,"crafted":0,"ender_dragon":0}`, readingDigest("survival", uuid), diamonds)
	}
	g.reading(t, "survival", secondStop, `{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":{`+row(alex, 1)+","+row(bedrock, 31)+","+row(builder, 4)+`}}`)
	answer, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true))
	if err != nil {
		t.Fatal(err)
	}
	// Alex fell from 12 to 1 (nothing), Bedrock Two rose from 30 to 31 (one), Builder was not in the baseline (four).
	if answer.Total != 5 || len(*answer.Players) != 2 || (*answer.Players)[0].Name != "BuilderTest" || (*answer.Players)[0].Score != 4 {
		t.Fatalf("%s", asJSON(t, answer))
	}
}

func TestOnlyAConfirmedStopCanBeASampleAndAFailedUploadIsNeverMaskedByAnOlderReading(t *testing.T) {
	g := newGoalRig(t)
	g.archive("survival", "20261222T010000Z", true) // a stop whose reading never arrived
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("totals of a stop without its reading: %v", err)
	}
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261223T000000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a goal sampled at a stop without its reading: %v", err)
	}
	for _, key := range g.bucket.got {
		if strings.Contains(key, secondStop) {
			t.Fatalf("the older reading was read in its place: %v", g.bucket.got)
		}
	}
	// A stop that never got its checksum is no confirmed stop; the earlier one is the sample again.
	g2 := newGoalRig(t)
	g2.archive("survival", "20261222T010000Z", false)
	totals, err := g2.worlds.Totals(context.Background(), "survival")
	if err != nil || totals.TakenAt != "2026-12-21T04:15:00Z" {
		t.Fatalf("%+v %v", totals, err)
	}
}

func TestKeptArchivesAndOtherWorldsStopsAreNotStops(t *testing.T) {
	g := newGoalRig(t)
	g.bucket.pages[0] = append(g.bucket.pages[0],
		object("instances/survival/crafty/keep/20261230T000000Z.tar.gz", 1, now), object("instances/survival/crafty/keep/20261230T000000Z.tar.gz.sha256", 1, now),
		object("instances/survival/crafty/20261231T000000Z.tar.gz.sha256", 1, now), // a checksum alone
		object("instances/survival/crafty/20261232T000000Z.tar.gz", 1, now), object("instances/survival/crafty/20261232T000000Z.tar.gz.sha256", 1, now),
		object("instances/creative/crafty/20270101T000000Z.tar.gz", 1, now))
	totals, err := g.worlds.Totals(context.Background(), "survival")
	if err != nil || totals.TakenAt != "2026-12-21T04:15:00Z" {
		t.Fatalf("%+v %v", totals, err)
	}
}

func TestAMissingBaselineOrNoStopAtAllIsNoTotalsAndAnOutOfOrderBaselineIsUnconfirmed(t *testing.T) {
	g := newGoalRig(t)
	delete(g.bucket.objects, readingKey("survival", stampTime(t, firstStop)))
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("a baseline that is gone: %v", err)
	}
	empty := newWorlds(t)
	if _, err := empty.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("a world that never stopped: %v", err)
	}
	g = newGoalRig(t)
	late := goal(t, "diamond_ore", "20261222T070000Z", true)
	late.Start = stampTime(t, "20261221T120000Z")
	if _, err := g.worlds.Contributions(context.Background(), late); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("%v", err)
	}
	early := goal(t, "diamond_ore", "20261220T000000Z", true)
	early.Start = stampTime(t, "20261219T000000Z")
	if _, err := g.worlds.Contributions(context.Background(), early); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a cutoff before any stop: %v", err)
	}
}

func TestAnUnknownWorldAsksS3Nothing(t *testing.T) {
	g := newGoalRig(t)
	if _, err := g.worlds.Totals(context.Background(), "nether"); !errors.Is(err, ErrUnknownWorld) {
		t.Fatal(err)
	}
	query := goal(t, "diamond_ore", "20261222T070000Z", true)
	query.World = "nether"
	if _, err := g.worlds.Contributions(context.Background(), query); !errors.Is(err, ErrUnknownWorld) {
		t.Fatal(err)
	}
	if len(g.bucket.got) != 0 || len(g.bucket.asked) != 0 {
		t.Fatalf("asked %v %v", g.bucket.asked, g.bucket.got)
	}
}

func TestOneWorldsReadingsAreNeverReadForAnother(t *testing.T) {
	g := newGoalRig(t)
	g.archive("creative", "20261221T050000Z", true)
	g.bucket.objects["instances/creative/readings/20261221T050000Z.json"] = fixture(t, "reading-after.json")
	if _, err := g.worlds.Totals(context.Background(), "creative"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("%v", err)
	}
}

func TestOnlyReadingObjectsAreEverRequested(t *testing.T) {
	g := newGoalRig(t)
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); err != nil {
		t.Fatal(err)
	}
	if _, err := g.worlds.Totals(context.Background(), "survival"); err != nil {
		t.Fatal(err)
	}
	if len(g.bucket.got) == 0 {
		t.Fatal("nothing was read")
	}
	exact := regexp.MustCompile(`^instances/(survival|creative|adventure)/readings/[0-9]{8}T[0-9]{6}Z\.json$`)
	for _, key := range g.bucket.got {
		if !exact.MatchString(key) {
			t.Fatalf("read %q", key)
		}
	}
	for _, asked := range g.bucket.asked {
		if !strings.HasPrefix(*asked.Prefix, "instances/survival/crafty/") {
			t.Fatalf("listed %q", *asked.Prefix)
		}
	}
}

func TestAFaultyReadingIsNeverAZeroOrAPartialAnswer(t *testing.T) {
	player := func(counts string) string {
		return fmt.Sprintf(`{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":{%q:%s}}`, readingDigest("survival", alexUUID), counts)
	}
	full := `{"diamond_ore":1,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`
	big := fmt.Sprint(int64(safeInteger) + 1)
	faults := map[string]string{
		"not JSON":                    "{",
		"empty":                       "",
		"an array":                    "[]",
		"trailing data":               player(full) + " {}",
		"another schema":              strings.Replace(player(full), `"schema":1`, `"schema":2`, 1),
		"another world":               strings.Replace(player(full), `"world":"survival"`, `"world":"creative"`, 1),
		"another time":                strings.Replace(player(full), "04:15:00Z", "04:15:01Z", 1),
		"a time with a zone":          strings.Replace(player(full), "04:15:00Z", "04:15:00+00:00", 1),
		"an unknown field":            strings.Replace(player(full), `"schema":1`, `"schema":1,"name":"AlexTest"`, 1),
		"an unknown counter":          player(`{"diamond_ore":1,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0,"deaths":1}`),
		"a missing counter":           player(`{"diamond_ore":1,"logs":2,"mob_kills":3,"crafted":4}`),
		"a counter renamed":           player(`{"diamond_ore":1,"logs":2,"mob_kills":3,"crafted":4,"dragon":0}`),
		"a null count":                player(`{"diamond_ore":null,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`),
		"a negative count":            player(`{"diamond_ore":-1,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`),
		"a fractional count":          player(`{"diamond_ore":1.5,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`),
		"a text count":                player(`{"diamond_ore":"1","logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`),
		"a count past what js holds":  player(`{"diamond_ore":` + big + `,"logs":2,"mob_kills":3,"crafted":4,"ender_dragon":0}`),
		"a player that is not a hash": strings.Replace(player(full), readingDigest("survival", alexUUID), alexUUID, 1),
		"no players object":           `{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z"}`,
		"players that is a list":      `{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":[]}`,
	}
	for name, body := range faults {
		t.Run(name, func(t *testing.T) {
			g := newGoalRig(t)
			g.reading(t, "survival", secondStop, body)
			if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
				t.Fatalf("totals: %v", err)
			}
			if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
				t.Fatalf("goal: %v", err)
			}
		})
	}
	t.Run("a baseline that is faulty", func(t *testing.T) {
		g := newGoalRig(t)
		g.reading(t, "survival", firstStop, "{")
		if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Fatal(err)
		}
	})
	t.Run("too many players", func(t *testing.T) {
		g := newGoalRig(t)
		var players []string
		for i := range maxReadingPlayers + 1 {
			players = append(players, fmt.Sprintf(`%q:%s`, readingDigest("survival", fmt.Sprintf("00000000-0000-0000-0000-%012d", i)), full))
		}
		g.reading(t, "survival", secondStop, `{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":{`+strings.Join(players, ",")+`}}`)
		if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Fatal(err)
		}
	})
	t.Run("a reading too large to read whole", func(t *testing.T) {
		g := newGoalRig(t)
		g.reading(t, "survival", secondStop, strings.Repeat(" ", readingBodyLimit+1))
		if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Fatal(err)
		}
	})
	t.Run("totals that pass what the site holds", func(t *testing.T) {
		g := newGoalRig(t)
		most := fmt.Sprintf(`{"diamond_ore":%d,"logs":0,"mob_kills":0,"crafted":0,"ender_dragon":0}`, int64(safeInteger))
		g.reading(t, "survival", secondStop, fmt.Sprintf(`{"schema":1,"world":"survival","taken_at":"2026-12-21T04:15:00Z","players":{%q:%s,%q:%s}}`,
			readingDigest("survival", alexUUID), most, readingDigest("survival", "b0b00000-0000-4000-8000-000000000003"), most))
		if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Fatalf("totals %v", err)
		}
		if _, err := g.worlds.Contributions(context.Background(), goal(t, "diamond_ore", "20261222T070000Z", false)); !errors.Is(err, ErrTotalsUnconfirmed) {
			t.Fatalf("goal %v", err)
		}
	})
}

func TestUnavailableAndDeniedReadingsStayDistinctFromMissingReadings(t *testing.T) {
	g := newGoalRig(t)
	g.bucket.err = errors.New("S3 is down")
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a failed listing: %v", err)
	}
	g = newGoalRig(t)
	g.bucket.getErr = errors.New("S3 is down")
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a failed read: %v", err)
	}
	g.bucket.getErr = &smithy.GenericAPIError{Code: "AccessDenied", Message: "denied"}
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a denied read for an existing object: %v", err)
	}
	if _, err := g.worlds.Contributions(context.Background(), goal(t, "logs", "20261222T070000Z", true)); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a denied baseline: %v", err)
	}
	missing := readingKey("survival", stampTime(t, secondStop))
	delete(g.bucket.objects, missing)
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("an absent object with a denied read: %v", err)
	}
	last := g.bucket.asked[len(g.bucket.asked)-1]
	if last.Prefix == nil || *last.Prefix != missing || last.MaxKeys == nil || *last.MaxKeys != 1 {
		t.Fatal("a missing reading must be checked by its exact key only")
	}
	g.bucket.getErr = &smithy.GenericAPIError{Code: "InternalError", Message: "oops"}
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a failing store: %v", err)
	}
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	g.bucket.getErr = nil
	if _, err := g.worlds.Totals(cancelled, "survival"); err == nil {
		t.Fatal("a cancelled request must not answer")
	}
}

func TestParseTotalsQueryAcceptsExactlyTheTwoShapes(t *testing.T) {
	const goalQuery = "world=survival&counter=diamond_ore&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=1"
	request, ok := parseTotalsQuery("world=creative")
	if !ok || request.world != "creative" || request.goal != nil {
		t.Fatalf("%+v %v", request, ok)
	}
	request, ok = parseTotalsQuery(goalQuery)
	if !ok || request.goal == nil || !request.goal.Leaderboard || request.goal.Counter != "diamond_ore" ||
		request.goal.Start != time.Date(2026, 12, 20, 3, 10, 0, 0, time.UTC) || request.goal.Before != time.Date(2027, 1, 2, 7, 0, 0, 0, time.UTC) {
		t.Fatalf("%+v %v", request, ok)
	}
	if request, ok = parseTotalsQuery(strings.Replace(goalQuery, "leaderboard=1", "leaderboard=0", 1)); !ok || request.goal.Leaderboard {
		t.Fatalf("%+v %v", request, ok)
	}
	for _, counter := range counterNames {
		if _, ok := parseTotalsQuery(strings.Replace(goalQuery, "diamond_ore", counter, 1)); !ok {
			t.Fatalf("the counter %s was refused", counter)
		}
	}
	for name, raw := range map[string]string{
		"no world":                   "",
		"no world with a goal":       strings.Replace(goalQuery, "world=survival&", "", 1),
		"a world with no shape":      "world=Survival",
		"an empty world":             "world=",
		"a path in a world":          "world=../survival",
		"a repeated world":           "world=survival&world=creative",
		"an unknown field":           "world=survival&member=x",
		"a field of another case":    "World=survival",
		"a goal without a counter":   "world=survival&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=1",
		"a goal without a start":     "world=survival&counter=logs&before=2027-01-02T07%3A00%3A00Z&leaderboard=1",
		"a goal without a cutoff":    "world=survival&counter=logs&start=2026-12-20T03%3A10%3A00Z&leaderboard=1",
		"a goal without leaderboard": "world=survival&counter=logs&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z",
		"an unknown counter":         strings.Replace(goalQuery, "diamond_ore", "deaths", 1),
		"a repeated counter":         goalQuery + "&counter=logs",
		"leaderboard that is true":   strings.Replace(goalQuery, "leaderboard=1", "leaderboard=true", 1),
		"leaderboard that is two":    strings.Replace(goalQuery, "leaderboard=1", "leaderboard=2", 1),
		"a start with a zone":        strings.Replace(goalQuery, "03%3A10%3A00Z", "03%3A10%3A00%2B00%3A00", 1),
		"a start in fractions":       strings.Replace(goalQuery, "03%3A10%3A00Z", "03%3A10%3A00.5Z", 1),
		"a start that is a date":     strings.Replace(goalQuery, "2026-12-20T03%3A10%3A00Z", "2026-12-20", 1),
		"a start without seconds":    strings.Replace(goalQuery, "03%3A10%3A00Z", "03%3A10Z", 1),
		"a day that is not one":      strings.Replace(goalQuery, "2026-12-20", "2026-02-30", 1),
		"a cutoff at the start":      strings.Replace(goalQuery, "2027-01-02T07%3A00%3A00Z", "2026-12-20T03%3A10%3A00Z", 1),
		"a cutoff before the start":  strings.Replace(goalQuery, "2027-01-02T07%3A00%3A00Z", "2026-12-19T03%3A10%3A00Z", 1),
		"a cutoff past a reading":    strings.Replace(goalQuery, "2027-01-02T07%3A00%3A00Z", "2027-04-21T03%3A10%3A01Z", 1),
		"a broken escape":            "world=survival%zz",
		"a semicolon":                "world=survival;counter=logs",
	} {
		if _, ok := parseTotalsQuery(raw); ok {
			t.Errorf("%s was accepted: %s", name, raw)
		}
	}
	if _, ok := parseTotalsQuery(strings.Replace(goalQuery, "2027-01-02T07%3A00%3A00Z", "2027-04-19T03%3A10%3A00Z", 1)); !ok {
		t.Error("a goal of exactly the reading's lifetime was refused")
	}
}

func totalsServer(t *testing.T, launcher *fakeLauncher) (*Server, func(string) (int, map[string]any)) {
	t.Helper()
	log, _ := quiet()
	server := &Server{Launcher: launcher, Log: log}
	return server, func(query string) (int, map[string]any) { return serve(t, server, "GET", "/server/totals?"+query) }
}

func TestTheTotalsRouteAnswersEachOutcomeWithItsOwnCode(t *testing.T) {
	launcher := &fakeLauncher{totals: Totals{World: "survival", TakenAt: "2026-12-20T03:10:00Z"}, goal: Contributions{World: "survival", Counter: "logs"}}
	_, get := totalsServer(t, launcher)
	const goalQuery = "world=survival&counter=logs&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=0"
	if code, body := get("world=survival"); code != 200 || body["taken_at"] != "2026-12-20T03:10:00Z" || len(launcher.totalsAsked) != 1 {
		t.Fatalf("%d %v", code, body)
	}
	if code, body := get(goalQuery); code != 200 || body["counter"] != "logs" || len(launcher.goalAsked) != 1 || launcher.goalAsked[0].Leaderboard {
		t.Fatalf("%d %v", code, body)
	}
	for code, query := range map[int]string{400: "world=survival&x=1", 200: "world=survival"} {
		if got, _ := get(query); got != code {
			t.Fatalf("%s answered %d", query, got)
		}
	}
	if len(launcher.totalsAsked) != 2 || len(launcher.goalAsked) != 1 {
		t.Fatalf("a refused query reached the launcher: %v %v", launcher.totalsAsked, launcher.goalAsked)
	}
	for name, test := range map[string]struct {
		err  error
		code int
		want string
	}{
		"an unconfigured world": {ErrUnknownWorld, 409, "unknown_world"},
		"no reading":            {fmt.Errorf("%w: gone", ErrNoTotals), 404, "no_totals"},
		"an unconfirmed read":   {fmt.Errorf("%w: S3 said secret-detail", ErrTotalsUnconfirmed), 502, "totals_unconfirmed"},
		"any other error":       {errors.New("secret-detail"), 502, "totals_unconfirmed"},
	} {
		launcher.err = test.err
		for _, query := range []string{"world=survival", goalQuery} {
			code, body := get(query)
			if code != test.code || body["code"] != test.want || len(body) != 1 {
				t.Fatalf("%s: %d %v", name, code, body)
			}
		}
	}
}

func TestTheTotalsRouteLogsNoNamesDigestsOrReadings(t *testing.T) {
	g := newGoalRig(t)
	log, logged := quiet()
	server := &Server{Launcher: g.worlds, Log: log, Site: anyone}
	const query = "/server/totals?world=survival&counter=diamond_ore&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=1"
	if code, body := serve(t, server, "GET", query); code != 200 || len(body["players"].([]any)) != 3 {
		t.Fatalf("%d %v", code, body)
	}
	g.reading(t, "survival", secondStop, "AlexTest "+alexUUID)
	if code, _ := serve(t, server, "GET", query); code != 502 {
		t.Fatalf("%d", code)
	}
	delete(g.bucket.objects, readingKey("survival", stampTime(t, secondStop)))
	if code, _ := serve(t, server, "GET", "/server/totals?world=survival"); code != 404 {
		t.Fatalf("%d", code)
	}
	g.bucket.getErr = errors.New("provider echoed private data: AlexTest")
	if code, _ := serve(t, server, "GET", "/server/totals?world=survival"); code != 502 {
		t.Fatalf("provider error: %d", code)
	}
	for _, private := range []string{"AlexTest", "Bedrock Two", "BuilderTest", alexUUID, readingDigest("survival", alexUUID), "diamond_ore\":"} {
		if strings.Contains(logged.String(), private) {
			t.Fatalf("the log holds %q: %s", private, logged)
		}
	}
	if !strings.Contains(logged.String(), `"totals"`) {
		t.Fatalf("a failure left no trace: %s", logged)
	}
}

func TestTotalsIsAFunctionURLRouteForASiteAndNotAChangeToTheStatusRoute(t *testing.T) {
	g := newGoalRig(t)
	log, _ := quiet()
	handler := (&Server{Launcher: g.worlds, Log: log}).Handler()
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, httptest.NewRequest(method, "/server/totals?world=survival", nil))
		if recorder.Code != http.StatusMethodNotAllowed {
			t.Fatalf("%s answered %d", method, recorder.Code)
		}
	}
	g.bucket.got = nil
	if code, body := serve(t, &Server{Launcher: g.worlds, Log: log}, "GET", "/server"); code != 200 || body["worlds"] == nil || len(g.bucket.got) != 0 {
		t.Fatalf("%d %v %v", code, body, g.bucket.got)
	}
}

func TestLocalCallerCannotReadUsernames(t *testing.T) {
	g := newGoalRig(t)
	log, _ := quiet()
	server := &Server{Launcher: g.worlds, Log: log}
	const q = "/server/totals?world=survival&counter=diamond_ore&start=2026-12-20T03%3A10%3A00Z&before=2027-01-02T07%3A00%3A00Z&leaderboard=1"
	code, body := serve(t, server, "GET", q)
	if code != 403 || body["code"] != "forbidden" || g.reads != 0 || len(g.bucket.got) != 0 {
		t.Errorf("an unsigned call read a named leaderboard, status %d", code)
	}
}
