package main

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/smithy-go"
)

// The family goals read two answers of a world from the readings its stops store beside their archives
// (docs/adr/0012-family-goals-read-world-totals.md): the world's counters at the newest confirmed stop, and each
// player's positive contribution to one counter since the stop a goal began at. A reading holds only the five
// counters of each player under a digest of the player's server identity; names come from the allowlist of record.
// The function reads these objects only, by keys built here from a world and a stamp, and no archive.
const (
	readingSchema = 1
	// readingBodyLimit bounds one reading, which the adapter keeps under 200 KiB.
	readingBodyLimit  = 1 << 20
	maxReadingPlayers = 1024
	// maxGoalSpan is how long a reading lives in S3 (infra/storage.tf), so a goal cannot reach past its baseline.
	maxGoalSpan   = 120 * 24 * time.Hour
	totalsTimeout = 5 * time.Second
	// safeInteger is the largest count the site can hold exactly.
	safeInteger = 1<<53 - 1
	stampLayout = "20060102T150405Z"
	// totalsTime is the one way a time travels in these routes: UTC, to the second.
	totalsTime = "2006-01-02T15:04:05Z"
)

var (
	// ErrNoTotals means no reading answers the request: a world that has not stopped since readings began, or a
	// goal baseline that no longer exists.
	ErrNoTotals = errors.New("no totals")
	// ErrTotalsUnconfirmed means the readings could not be read, were faulty, or did not agree. No count is guessed.
	ErrTotalsUnconfirmed = errors.New("could not confirm the totals")
)

var (
	readingDigestKey  = regexp.MustCompile(`^[0-9a-f]{64}$`)
	canonicalUUID     = regexp.MustCompile(`^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	ordinaryArchive   = regexp.MustCompile(`^([0-9]{8}T[0-9]{6}Z)\.tar\.gz$`)
	counterNames      = []string{"diamond_ore", "logs", "mob_kills", "crafted", "ender_dragon"}
	totalsQueryFields = []string{"world", "counter", "start", "before", "leaderboard"}
)

// CounterSet is the five counters of one player or of a whole world.
type CounterSet struct {
	DiamondOre  int64 `json:"diamond_ore"`
	Logs        int64 `json:"logs"`
	MobKills    int64 `json:"mob_kills"`
	Crafted     int64 `json:"crafted"`
	EnderDragon int64 `json:"ender_dragon"`
}

func (c *CounterSet) field(name string) *int64 {
	switch name {
	case "diamond_ore":
		return &c.DiamondOre
	case "logs":
		return &c.Logs
	case "mob_kills":
		return &c.MobKills
	case "crafted":
		return &c.Crafted
	case "ender_dragon":
		return &c.EnderDragon
	}
	return nil
}

// Totals is the answer to GET /server/totals?world=<id>: the world's counters at its newest confirmed stop. It
// names no player.
type Totals struct {
	World   string     `json:"world"`
	TakenAt string     `json:"taken_at"`
	Totals  CounterSet `json:"totals"`
}

// ContributionQuery is a goal's read: one counter of one world, from the stop the goal began at (Start) up to the
// newest confirmed stop before Before, an exclusive cutoff. Leaderboard asks for the players' rows too.
type ContributionQuery struct {
	World       string
	Counter     string
	Start       time.Time
	Before      time.Time
	Leaderboard bool
}

// Contributions is the answer to GET /server/totals with a goal's query. Players is absent unless the leaderboard
// was asked for, and then an array, empty when no listed player contributed.
type Contributions struct {
	World   string         `json:"world"`
	Counter string         `json:"counter"`
	Start   string         `json:"start"`
	TakenAt string         `json:"taken_at"`
	Total   int64          `json:"total"`
	Players *[]PlayerScore `json:"players,omitempty"`
}

// PlayerScore is one listed player's positive contribution, ranked: equal scores share a rank.
type PlayerScore struct {
	Edition string `json:"edition"`
	Name    string `json:"name"`
	Score   int64  `json:"score"`
	Rank    int    `json:"rank"`
}

// reading is one stop's object, decoded and checked: its time and each player's counters under the player's digest.
type reading struct {
	takenAt time.Time
	players map[string]CounterSet
}

// errReadingAbsent is the one failure of reading an object that is not a fault: there is no such reading.
var errReadingAbsent = errors.New("no such reading")

// readingDigest is what a reading holds in place of a player's UUID, as the host adapter computes it.
func readingDigest(world, uuid string) string {
	sum := sha256.Sum256([]byte("minecraft-reading:v1:" + world + ":" + uuid))
	return hex.EncodeToString(sum[:])
}

func readingKey(world string, stamp time.Time) string {
	return "instances/" + world + "/readings/" + stamp.UTC().Format(stampLayout) + ".json"
}

// readReading fetches and checks the reading stored at stamp, which must be the one object the key names and
// must say it is that world's, taken at that stamp.
func (w *Worlds) readReading(ctx context.Context, world string, stamp time.Time) (reading, error) {
	output, err := w.S3.GetObject(ctx, &s3.GetObjectInput{Bucket: aws.String(w.BackupBucket), Key: aws.String(readingKey(world, stamp))})
	if err != nil {
		var refused smithy.APIError
		// S3 answers a missing object with AccessDenied when the caller may not list the bucket, as this function
		// may not (infra/launcher.tf): an object it cannot read is as absent as one that is not there.
		if errors.As(err, &refused) && slices.Contains([]string{"NoSuchKey", "NotFound", "AccessDenied"}, refused.ErrorCode()) {
			return reading{}, fmt.Errorf("%w (S3 %s)", errReadingAbsent, refused.ErrorCode())
		}
		return reading{}, fmt.Errorf("read the reading: %w", err)
	}
	defer output.Body.Close()
	body, err := io.ReadAll(io.LimitReader(output.Body, readingBodyLimit+1))
	if err != nil {
		return reading{}, fmt.Errorf("read the reading: %w", err)
	}
	if len(body) > readingBodyLimit {
		return reading{}, errors.New("the reading is too large")
	}
	return decodeReading(body, world, stamp)
}

// decodeReading accepts only the reading the host adapter writes: its schema, this world, this stamp, the five
// counters of every player as counts the site can hold, and nothing else.
func decodeReading(body []byte, world string, stamp time.Time) (reading, error) {
	var raw struct {
		Schema  int                         `json:"schema"`
		World   string                      `json:"world"`
		TakenAt string                      `json:"taken_at"`
		Players map[string]map[string]int64 `json:"players"`
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&raw); err != nil {
		return reading{}, errors.New("the reading is not the object the host stores")
	}
	if _, err := decoder.Token(); !errors.Is(err, io.EOF) {
		return reading{}, errors.New("the reading is not the object the host stores")
	}
	takenAt, err := time.Parse(totalsTime, raw.TakenAt)
	if raw.Schema != readingSchema || raw.World != world || raw.Players == nil || len(raw.Players) > maxReadingPlayers ||
		err != nil || takenAt.Format(totalsTime) != raw.TakenAt || !takenAt.Equal(stamp) {
		return reading{}, errors.New("the reading does not describe this world and stop")
	}
	players := make(map[string]CounterSet, len(raw.Players))
	for digest, counts := range raw.Players {
		if !readingDigestKey.MatchString(digest) || len(counts) != len(counterNames) {
			return reading{}, errors.New("the reading holds a faulty player")
		}
		var set CounterSet
		for _, name := range counterNames {
			count, ok := counts[name]
			if !ok || count < 0 || count > safeInteger {
				return reading{}, errors.New("the reading holds a faulty count")
			}
			*set.field(name) = count
		}
		players[digest] = set
	}
	return reading{takenAt: takenAt, players: players}, nil
}

// confirmedStops answers the stamps of a world's confirmed ordinary stops, oldest first: the archives of its
// listing that have their checksum beside them, as a restore offers them, which a failed stop never leaves.
func (w *Worlds) confirmedStops(ctx context.Context, launcher *Launcher) ([]time.Time, error) {
	pairs, err := w.listArchives(ctx, launcher.restoreKey(""), "")
	if err != nil {
		return nil, err
	}
	var stops []time.Time
	for name, pair := range pairs {
		match := ordinaryArchive.FindStringSubmatch(name)
		if match == nil || !pair.checksum || pair.archive.Name == "" {
			continue
		}
		if stamp, err := time.Parse(stampLayout, match[1]); err == nil {
			stops = append(stops, stamp)
		}
	}
	slices.SortFunc(stops, func(a, b time.Time) int { return a.Compare(b) })
	return stops, nil
}

// unconfirmed wraps what could not be confirmed, so the caller answers 502 without exposing it.
func unconfirmed(err error) error {
	return fmt.Errorf("%w: %w", ErrTotalsUnconfirmed, err)
}

// Totals answers a world's counters at its newest confirmed stop. That stop's reading must be there: an older
// reading is never offered in its place, since a failed upload would let it pass for current.
func (w *Worlds) Totals(ctx context.Context, world string) (Totals, error) {
	launcher, ok := w.Launchers[world]
	if !ok {
		return Totals{}, ErrUnknownWorld
	}
	ctx, cancel := context.WithTimeout(ctx, totalsTimeout)
	defer cancel()
	stops, err := w.confirmedStops(ctx, launcher)
	if err != nil {
		return Totals{}, unconfirmed(err)
	}
	if len(stops) == 0 {
		return Totals{}, fmt.Errorf("%w: the world has no confirmed stop", ErrNoTotals)
	}
	newest, err := w.readReading(ctx, world, stops[len(stops)-1])
	switch {
	case errors.Is(err, errReadingAbsent):
		return Totals{}, fmt.Errorf("%w: %w", ErrNoTotals, err)
	case err != nil:
		return Totals{}, unconfirmed(err)
	}
	var sum CounterSet
	for _, name := range counterNames {
		total, err := sumOf(newest.players, func(set CounterSet) int64 { return *set.field(name) })
		if err != nil {
			return Totals{}, unconfirmed(err)
		}
		*sum.field(name) = total
	}
	return Totals{World: world, TakenAt: newest.takenAt.UTC().Format(totalsTime), Totals: sum}, nil
}

func sumOf(players map[string]CounterSet, count func(CounterSet) int64) (int64, error) {
	var total int64
	for _, set := range players {
		total += count(set)
		if total > safeInteger {
			return 0, errors.New("a total is past what the site can hold")
		}
	}
	return total, nil
}

// Contributions answers each player's positive contribution to one counter since the goal's baseline stop, from
// the newest confirmed stop before the cutoff. A player who first appears after the baseline starts from zero, a
// counter that fell (a restore) counts as no contribution, and every identity's contribution, listed or not, is in
// the total. Names come only from the allowlist of record, and only when the leaderboard is asked for.
func (w *Worlds) Contributions(ctx context.Context, query ContributionQuery) (Contributions, error) {
	launcher, ok := w.Launchers[query.World]
	if !ok {
		return Contributions{}, ErrUnknownWorld
	}
	ctx, cancel := context.WithTimeout(ctx, totalsTimeout)
	defer cancel()
	stops, err := w.confirmedStops(ctx, launcher)
	if err != nil {
		return Contributions{}, unconfirmed(err)
	}
	// The newest confirmed stop before the cutoff is the sample, whether or not its reading arrived.
	at := -1
	for i, stop := range stops {
		if stop.Before(query.Before) {
			at = i
		}
	}
	if at < 0 || stops[at].Before(query.Start) {
		return Contributions{}, unconfirmed(errors.New("no confirmed stop between the baseline and the cutoff"))
	}
	start, err := w.readReading(ctx, query.World, query.Start)
	switch {
	case errors.Is(err, errReadingAbsent):
		return Contributions{}, fmt.Errorf("%w: the baseline: %w", ErrNoTotals, err)
	case err != nil:
		return Contributions{}, unconfirmed(err)
	}
	latest := start
	if !stops[at].Equal(query.Start) {
		if latest, err = w.readReading(ctx, query.World, stops[at]); err != nil {
			return Contributions{}, unconfirmed(fmt.Errorf("the sample: %w", err))
		}
	}
	scores := map[string]int64{}
	var total int64
	for digest, set := range latest.players {
		before := start.players[digest]
		if score := *set.field(query.Counter) - *before.field(query.Counter); score > 0 {
			scores[digest] = score
			if total += score; total > safeInteger {
				return Contributions{}, unconfirmed(errors.New("a total is past what the site can hold"))
			}
		}
	}
	answer := Contributions{
		World: query.World, Counter: query.Counter, Start: query.Start.UTC().Format(totalsTime),
		TakenAt: latest.takenAt.UTC().Format(totalsTime), Total: total,
	}
	if query.Leaderboard {
		rows, err := w.leaderboard(ctx, query.World, scores)
		if err != nil {
			return Contributions{}, unconfirmed(err)
		}
		answer.Players = &rows
	}
	return answer, nil
}

// leaderboard ranks the listed players among those who contributed: by score, then case-insensitive name, then
// edition. Someone no longer on the allowlist, or never on it, has a score in the total and no row.
func (w *Worlds) leaderboard(ctx context.Context, world string, scores map[string]int64) ([]PlayerScore, error) {
	var list []Listed
	if err := w.read(ctx, w.AllowlistParameter, "allowlist", &list); err != nil {
		return nil, err
	}
	rows := []PlayerScore{}
	for _, entry := range list {
		uuid := strings.ToLower(entry.UUID)
		if !canonicalUUID.MatchString(uuid) {
			continue
		}
		if score := scores[readingDigest(world, uuid)]; score > 0 {
			rows = append(rows, PlayerScore{Edition: entry.Edition, Name: entry.Name, Score: score})
		}
	}
	slices.SortFunc(rows, func(a, b PlayerScore) int {
		return cmp.Or(
			cmp.Compare(b.Score, a.Score),
			strings.Compare(strings.ToLower(a.Name), strings.ToLower(b.Name)),
			strings.Compare(a.Edition, b.Edition),
			strings.Compare(a.Name, b.Name),
		)
	})
	for i := range rows {
		rows[i].Rank = i + 1
		if i > 0 && rows[i].Score == rows[i-1].Score {
			rows[i].Rank = rows[i-1].Rank
		}
	}
	return rows, nil
}

// totalsRequest is a valid GET /server/totals: a world, and a goal's query when it asked for one.
type totalsRequest struct {
	world string
	goal  *ContributionQuery
}

// parseTotalsQuery accepts exactly the shapes of the two reads: ?world=<id>, or all of world, counter, start,
// before and leaderboard. Anything else, a repeated field, a time that is not UTC to the second, a cutoff not after
// the start or further than a reading lives, and a malformed query are refused.
func parseTotalsQuery(raw string) (totalsRequest, bool) {
	values, err := url.ParseQuery(raw)
	if err != nil {
		return totalsRequest{}, false
	}
	for field, all := range values {
		if !slices.Contains(totalsQueryFields, field) || len(all) != 1 {
			return totalsRequest{}, false
		}
	}
	world := values.Get("world")
	if !identifier.MatchString(world) {
		return totalsRequest{}, false
	}
	if len(values) == 1 {
		return totalsRequest{world: world}, true
	}
	if len(values) != len(totalsQueryFields) || !slices.Contains(counterNames, values.Get("counter")) {
		return totalsRequest{}, false
	}
	start, startErr := time.Parse(totalsTime, values.Get("start"))
	before, beforeErr := time.Parse(totalsTime, values.Get("before"))
	leaderboard := values.Get("leaderboard")
	if startErr != nil || beforeErr != nil || start.Format(totalsTime) != values.Get("start") || before.Format(totalsTime) != values.Get("before") ||
		!before.After(start) || before.Sub(start) > maxGoalSpan || (leaderboard != "0" && leaderboard != "1") {
		return totalsRequest{}, false
	}
	return totalsRequest{world: world, goal: &ContributionQuery{
		World: world, Counter: values.Get("counter"), Start: start, Before: before, Leaderboard: leaderboard == "1",
	}}, true
}
