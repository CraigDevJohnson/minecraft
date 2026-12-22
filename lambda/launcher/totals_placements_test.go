package main

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
)

// Creative's hand placements ride in the same reading as the five counters (ADR 0013). tests/fixtures/family-goals
// holds the two stops tests/test_minecraft_placements.py makes, byte for byte.

const (
	placedFirst  = "20261222T030000Z"
	placedSecond = "20261222T040000Z"
	placedCutoff = "20261223T000000Z"
	generationA  = "c0ffee00c0ffee00c0ffee00c0ffee00"
	generationB  = "0ddba11000000000deadbeefdeadbeef"
	bedrockUUID  = "00000000-0000-0000-0009-000000000002"
	builderUUID  = "b0b00000-0000-4000-8000-000000000003"
	nobodyUUID   = "c0c00000-0000-4000-8000-000000000004"
)

func newCreativeRig(t *testing.T) *goalRig {
	t.Helper()
	g := newGoalRig(t)
	g.archive("creative", placedFirst, true)
	g.archive("creative", placedSecond, true)
	g.bucket.objects[readingKey("creative", stampTime(t, placedFirst))] = fixture(t, "creative-reading-before.json")
	g.bucket.objects[readingKey("creative", stampTime(t, placedSecond))] = fixture(t, "creative-reading-after.json")
	return g
}

func blocks(t *testing.T, before string, leaderboard bool) ContributionQuery {
	t.Helper()
	query := goal(t, "blocks_placed", before, leaderboard)
	query.World, query.Start = "creative", stampTime(t, placedFirst)
	return query
}

// placed makes a reading of Creative at a stop with one player's five counters and the given placements.
func placed(stamp string, schema int, placements string) string {
	taken := stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8] + "T" + stamp[9:11] + ":" + stamp[11:13] + ":" + stamp[13:15] + "Z"
	extra := ""
	if placements != "" {
		extra = `,"placements":` + placements
	}
	return fmt.Sprintf(`{"schema":%d,"world":"creative","taken_at":"%s","players":{%q:{"diamond_ore":0,"logs":0,"mob_kills":0,"crafted":10,"ender_dragon":0}}%s}`,
		schema, taken, readingDigest("creative", alexUUID), extra)
}

func counts(generation string, byUUID map[string]int64) string {
	var rows []string
	for uuid, count := range byUUID {
		rows = append(rows, fmt.Sprintf("%q:%d", readingDigest("creative", uuid), count))
	}
	return fmt.Sprintf(`{"generation":%q,"counts":{%s}}`, generation, strings.Join(rows, ","))
}

func TestTheHostsPlacementDigestsAreTheOnesTheLauncherComputes(t *testing.T) {
	after := string(fixture(t, "creative-reading-after.json"))
	for _, uuid := range []string{alexUUID, bedrockUUID, builderUUID, nobodyUUID} {
		if !strings.Contains(after, `"`+readingDigest("creative", uuid)+`":`) {
			t.Fatalf("the digest of %s is not a placements key", uuid)
		}
	}
}

func TestTotalsOfCreativeCarryBlocksPlacedBesideTheFiveCounters(t *testing.T) {
	g := newCreativeRig(t)
	totals, err := g.worlds.Totals(context.Background(), "creative")
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, totals, fixture(t, "creative-totals-after.json"))
}

func TestTheFirstStopsTotalsAreARealZero(t *testing.T) {
	g := newCreativeRig(t)
	g.bucket.pages[0] = nil
	g.archive("creative", placedFirst, true)
	totals, err := g.worlds.Totals(context.Background(), "creative")
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, totals, fixture(t, "creative-totals-before.json"))
}

func TestCreativeWithOnlyTheFiveCountersAnswersExactlyAsBefore(t *testing.T) {
	g := newGoalRig(t)
	g.archive("creative", firstStop, true)
	g.archive("creative", secondStop, true)
	g.reading(t, "creative", firstStop, strings.ReplaceAll(string(fixture(t, "reading-before.json")), `"world":"survival"`, `"world":"creative"`))
	g.reading(t, "creative", secondStop, strings.ReplaceAll(string(fixture(t, "reading-after.json")), `"world":"survival"`, `"world":"creative"`))
	totals, err := g.worlds.Totals(context.Background(), "creative")
	if err != nil {
		t.Fatal(err)
	}
	if encoded := asJSON(t, totals); strings.Contains(encoded, "blocks_placed") || !strings.Contains(encoded, `"crafted":`) {
		t.Fatalf("an old reading gains a placements key: %s", encoded)
	}
	query := goal(t, "crafted", "20261222T070000Z", true)
	query.World = "creative"
	answer, err := g.worlds.Contributions(context.Background(), query)
	if err != nil || answer.Counter != "crafted" || answer.Total == 0 {
		t.Fatalf("%+v %v", answer, err)
	}
	query.Counter = "blocks_placed"
	if _, err := g.worlds.Contributions(context.Background(), query); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("an old baseline must be no totals for blocks placed: %v", err)
	}
}

func TestBlocksPlacedRankTheGainBetweenTwoStopsOfOneGeneration(t *testing.T) {
	g := newCreativeRig(t)
	g.shared.params[allowlistName] = string(fixture(t, "allowlist.json"))
	for range 2 {
		answer, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, true))
		if err != nil {
			t.Fatal(err)
		}
		sameJSON(t, answer, fixture(t, "creative-contributions-blocks.json"))
	}
	answer, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, false))
	if err != nil || answer.Players != nil || answer.Total != 15 {
		t.Fatalf("%+v %v", answer, err)
	}
	for _, private := range []string{generationA, readingDigest("creative", alexUUID), alexUUID, "nobody"} {
		if strings.Contains(asJSON(t, answer), private) {
			t.Fatalf("the answer holds %q", private)
		}
	}
}

func TestTheFiveCountersOfCreativeScoreAsTheyDidWithTheSameStops(t *testing.T) {
	g := newCreativeRig(t)
	query := goal(t, "crafted", placedCutoff, true)
	query.World, query.Start = "creative", stampTime(t, placedFirst)
	answer, err := g.worlds.Contributions(context.Background(), query)
	if err != nil {
		t.Fatal(err)
	}
	sameJSON(t, answer, fixture(t, "creative-contributions-crafted.json"))
}

func TestBlocksPlacedNeedAReadingWithPlacementsAtBothEnds(t *testing.T) {
	cases := map[string]struct {
		first, second string
		want          error
	}{
		"no baseline placements": {placed(placedFirst, 1, ""), placed(placedSecond, 2, counts(generationA, map[string]int64{alexUUID: 1})), ErrNoTotals},
		"a faulty baseline": {placed(placedFirst, 2, `{"generation":"x","counts":{}}`),
			placed(placedSecond, 2, counts(generationA, map[string]int64{alexUUID: 1})), ErrNoTotals},
		"no later placements": {placed(placedFirst, 2, counts(generationA, nil)), placed(placedSecond, 1, ""), ErrTotalsUnconfirmed},
		"a faulty later sample": {placed(placedFirst, 2, counts(generationA, nil)),
			placed(placedSecond, 2, `{"generation":"`+generationA+`","counts":null}`), ErrTotalsUnconfirmed},
		"another generation": {placed(placedFirst, 2, counts(generationA, nil)),
			placed(placedSecond, 2, counts(generationB, map[string]int64{alexUUID: 9})), ErrTotalsUnconfirmed},
	}
	for name, test := range cases {
		t.Run(name, func(t *testing.T) {
			g := newCreativeRig(t)
			g.reading(t, "creative", placedFirst, test.first)
			g.reading(t, "creative", placedSecond, test.second)
			if _, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, true)); !errors.Is(err, test.want) {
				t.Fatalf("%v, want %v", err, test.want)
			}
			// The five counters never depend on the extra.
			query := goal(t, "crafted", placedCutoff, false)
			query.World, query.Start = "creative", stampTime(t, placedFirst)
			if _, err := g.worlds.Contributions(context.Background(), query); err != nil {
				t.Fatalf("the five counters were lost: %v", err)
			}
			if totals, err := g.worlds.Totals(context.Background(), "creative"); err != nil || totals.Totals.Crafted != 10 {
				t.Fatalf("%+v %v", totals, err)
			}
		})
	}
}

func TestAnEarlierReadingNeverStandsInForALaterOneWithoutPlacements(t *testing.T) {
	g := newCreativeRig(t)
	g.reading(t, "creative", placedSecond, placed(placedSecond, 1, ""))
	if _, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, true)); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("%v", err)
	}
}

func TestAGoalOnTheBaselineStopItselfIsZeroWithNoRows(t *testing.T) {
	g := newCreativeRig(t)
	answer, err := g.worlds.Contributions(context.Background(), blocks(t, "20261222T035959Z", true))
	if err != nil || answer.Total != 0 || answer.Players == nil || len(*answer.Players) != 0 {
		t.Fatalf("%+v %v", answer, err)
	}
}

func TestADecreaseWithinAGenerationScoresNothingAndANewPlayerStartsAtZero(t *testing.T) {
	g := newCreativeRig(t)
	g.reading(t, "creative", placedFirst, placed(placedFirst, 2, counts(generationA, map[string]int64{alexUUID: 9, builderUUID: 4})))
	g.reading(t, "creative", placedSecond, placed(placedSecond, 2, counts(generationA, map[string]int64{alexUUID: 3, builderUUID: 6, bedrockUUID: 2})))
	answer, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, true))
	if err != nil || answer.Total != 4 {
		t.Fatalf("%+v %v", answer, err)
	}
	scores := map[string]int64{}
	for _, row := range *answer.Players {
		scores[row.Name] = row.Score
	}
	if len(scores) != 2 || scores["BuilderTest"] != 2 || scores["Bedrock Two"] != 2 {
		t.Fatalf("%v", scores)
	}
}

func TestTiesShareARankByNameForBlocksPlacedToo(t *testing.T) {
	g := newCreativeRig(t)
	g.reading(t, "creative", placedFirst, placed(placedFirst, 2, counts(generationA, nil)))
	g.reading(t, "creative", placedSecond, placed(placedSecond, 2, counts(generationA, map[string]int64{builderUUID: 3, alexUUID: 3, bedrockUUID: 3, nobodyUUID: 8})))
	answer, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, true))
	if err != nil || answer.Total != 17 {
		t.Fatalf("%+v %v", answer, err)
	}
	var names []string
	for _, row := range *answer.Players {
		names = append(names, fmt.Sprintf("%s:%d", row.Name, row.Rank))
	}
	if strings.Join(names, " ") != "AlexTest:1 Bedrock Two:1 BuilderTest:1" {
		t.Fatalf("%v", names)
	}
}

func TestBadPlacementsOfAReadingNeverTakeDownItsFiveCounters(t *testing.T) {
	digest := readingDigest("creative", alexUUID)
	tooMany := make([]string, maxReadingPlayers+1)
	for i := range tooMany {
		tooMany[i] = fmt.Sprintf(`"%064x":1`, i)
	}
	cases := map[string]string{
		"a bad generation":      `{"generation":"ABC","counts":{}}`,
		"no generation":         `{"counts":{}}`,
		"no counts":             `{"generation":"` + generationA + `"}`,
		"null counts":           `{"generation":"` + generationA + `","counts":null}`,
		"a negative count":      `{"generation":"` + generationA + `","counts":{"` + digest + `":-1}}`,
		"a count past the site": fmt.Sprintf(`{"generation":%q,"counts":{%q:%d}}`, generationA, digest, safeInteger+1),
		"a fractional count":    `{"generation":"` + generationA + `","counts":{"` + digest + `":1.5}}`,
		"a null count":          `{"generation":"` + generationA + `","counts":{"` + digest + `":null}}`,
		"a bad digest":          `{"generation":"` + generationA + `","counts":{"alex":1}}`,
		"an unknown field":      `{"generation":"` + generationA + `","counts":{},"names":{}}`,
		"too many players":      `{"generation":"` + generationA + `","counts":{` + strings.Join(tooMany, ",") + `}}`,
		"a total past the site": fmt.Sprintf(`{"generation":%q,"counts":{%q:%d,%q:%d}}`, generationA, digest, safeInteger, readingDigest("creative", builderUUID), 1),
		"not an object":         `[1]`,
		"a string":              `"c0ffee"`,
		"a null":                `null`,
	}
	for name, placements := range cases {
		t.Run(name, func(t *testing.T) {
			g := newCreativeRig(t)
			g.reading(t, "creative", placedSecond, placed(placedSecond, 2, placements))
			totals, err := g.worlds.Totals(context.Background(), "creative")
			if err != nil || totals.Totals.Crafted != 10 || totals.Totals.BlocksPlaced != nil || strings.Contains(asJSON(t, totals), "blocks_placed") {
				t.Fatalf("%s %v", asJSON(t, totals), err)
			}
		})
	}
}

func TestASchemaOneReadingStillRejectsAnythingItNeverHeld(t *testing.T) {
	g := newCreativeRig(t)
	g.reading(t, "creative", placedSecond, placed(placedSecond, 1, counts(generationA, nil)))
	if _, err := g.worlds.Totals(context.Background(), "creative"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("%v", err)
	}
	g.reading(t, "creative", placedSecond, placed(placedSecond, 3, counts(generationA, nil)))
	if _, err := g.worlds.Totals(context.Background(), "creative"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("%v", err)
	}
}

func TestOnlyCreativeReadingsCarryPlacements(t *testing.T) {
	g := newGoalRig(t)
	body := strings.Replace(string(fixture(t, "reading-after.json")), `"schema":1`, `"schema":2`, 1)
	body = strings.TrimSuffix(strings.TrimSpace(body), "}") + `,"placements":` + counts(generationA, map[string]int64{alexUUID: 3}) + "}"
	g.reading(t, "survival", secondStop, body)
	if _, err := g.worlds.Totals(context.Background(), "survival"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("another world's placements were accepted: %v", err)
	}
	g = newGoalRig(t)
	query := goal(t, "blocks_placed", "20261222T070000Z", true)
	if _, err := g.worlds.Contributions(context.Background(), query); !errors.Is(err, ErrNoTotals) {
		t.Fatalf("blocks placed on survival answered: %v", err)
	}
	g = newCreativeRig(t)
	g.reading(t, "creative", placedSecond, strings.Replace(placed(placedSecond, 2, counts(generationA, nil)), `,"placements":`+counts(generationA, nil), "", 1))
	if _, err := g.worlds.Totals(context.Background(), "creative"); !errors.Is(err, ErrTotalsUnconfirmed) {
		t.Fatalf("a schema 2 reading with no placements key: %v", err)
	}
}

func TestBlocksPlacedAsksOnlyForTheTwoReadingsItNeeds(t *testing.T) {
	g := newCreativeRig(t)
	if _, err := g.worlds.Contributions(context.Background(), blocks(t, placedCutoff, false)); err != nil {
		t.Fatal(err)
	}
	for _, key := range g.bucket.got {
		if !strings.HasPrefix(key, "instances/creative/readings/") {
			t.Fatalf("read %v", g.bucket.got)
		}
	}
	if len(g.bucket.got) != 2 || g.reads != 0 {
		t.Fatalf("read %v, allowlist %d times", g.bucket.got, g.reads)
	}
}

func TestTheBlocksQueryIsCreativeOnly(t *testing.T) {
	const query = "world=creative&counter=blocks_placed&start=2026-12-22T03%3A00%3A00Z&before=2027-01-03T07%3A00%3A00Z&leaderboard=1"
	request, ok := parseTotalsQuery(query)
	if !ok || request.goal == nil || request.goal.Counter != "blocks_placed" || request.goal.World != "creative" {
		t.Fatalf("%+v %v", request, ok)
	}
	for _, raw := range []string{
		strings.Replace(query, "world=creative", "world=survival", 1),
		strings.Replace(query, "world=creative", "world=adventure", 1),
		strings.Replace(query, "world=creative", "world=Creative", 1),
		strings.Replace(query, "blocks_placed", "blocks", 1),
		strings.Replace(query, "blocks_placed", "BLOCKS_PLACED", 1),
		query + "&counter=crafted",
	} {
		if _, ok := parseTotalsQuery(raw); ok {
			t.Errorf("accepted %s", raw)
		}
	}
}

func TestTheRouteAnswersBlocksPlacedWithTheSameCodes(t *testing.T) {
	g := newCreativeRig(t)
	server, get := totalsServer(t, &fakeLauncher{})
	server.Launcher = g.worlds
	const query = "world=creative&counter=blocks_placed&start=2026-12-22T03%3A00%3A00Z&before=2026-12-23T00%3A00%3A00Z&leaderboard=0"
	if code, body := get(query); code != 200 || body["total"] != float64(15) || body["counter"] != "blocks_placed" {
		t.Fatalf("%d %v", code, body)
	}
	if code, body := get("world=survival&counter=blocks_placed&start=2026-12-22T03%3A00%3A00Z&before=2026-12-23T00%3A00%3A00Z&leaderboard=0"); code != 400 || body["code"] != "bad_request" {
		t.Fatalf("%d %v", code, body)
	}
	if code, body := get("world=creative"); code != 200 || body["totals"].(map[string]any)["blocks_placed"] != float64(15) {
		t.Fatalf("%d %v", code, body)
	}
	g.reading(t, "creative", placedFirst, placed(placedFirst, 1, ""))
	if code, body := get(query); code != 404 || body["code"] != "no_totals" {
		t.Fatalf("%d %v", code, body)
	}
	g.reading(t, "creative", placedFirst, placed(placedFirst, 2, counts(generationA, nil)))
	g.reading(t, "creative", placedSecond, placed(placedSecond, 2, counts(generationB, nil)))
	if code, body := get(query); code != 502 || body["code"] != "totals_unconfirmed" {
		t.Fatalf("%d %v", code, body)
	}
}
