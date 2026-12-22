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

const (
	readingSchema     = 1
	placementSchema   = 2
	placementWorld    = "creative"
	placementCounter  = "blocks_placed"
	readingBodyLimit  = 200 << 10
	maxReadingPlayers = 512
	maxGoalSpan       = 120 * 24 * time.Hour
	totalsTimeout     = 5 * time.Second
	// safeInteger is the largest count the site can hold exactly.
	safeInteger = 1<<53 - 1
	stampLayout = "20060102T150405Z"
	totalsTime  = "2006-01-02T15:04:05Z"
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
	generationKey     = regexp.MustCompile(`^[0-9a-f]{32}$`)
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

// TotalCounts is a world's five counters and, for Creative at a stop that recorded hand placements, how many
// there were since the checkpoint began. Absent means no valid reading; a present 0 is a real zero.
type TotalCounts struct {
	CounterSet
	BlocksPlaced *int64 `json:"blocks_placed,omitempty"`
}

// Totals is the answer to GET /server/totals?world=<id>: the world's counters at its newest confirmed stop. It
// names no player.
type Totals struct {
	World   string      `json:"world"`
	TakenAt string      `json:"taken_at"`
	Totals  TotalCounts `json:"totals"`
}

// ContributionQuery is a goal's read: one counter of one world (blocks_placed only of Creative), from the stop the
// goal began at (Start) up to the newest confirmed stop before Before, an exclusive cutoff. Leaderboard asks for
// the players' rows too.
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

type reading struct {
	takenAt time.Time
	players map[string]CounterSet
	// placements is nil unless the stop carried a valid checkpoint of Creative's hand placements.
	placements *placements
}

// placements are Creative's cumulative hand placements by player digest within one generation. Counts of
// different generations are never compared.
type placements struct {
	generation string
	counts     map[string]int64
	total      int64
}

var errReadingAbsent = errors.New("no such reading")

// See ADR 0012 and reading_digest in scripts/minecraft_crafty.py.
func readingDigest(world, uuid string) string {
	sum := sha256.Sum256([]byte("minecraft-reading:v1:" + world + ":" + uuid))
	return hex.EncodeToString(sum[:])
}

func readingKey(world string, stamp time.Time) string {
	return "instances/" + world + "/readings/" + stamp.UTC().Format(stampLayout) + ".json"
}

func (w *Worlds) readingAt(ctx context.Context, world string, stamp time.Time) (reading, error) {
	key := readingKey(world, stamp)
	output, err := w.S3.GetObject(ctx, &s3.GetObjectInput{Bucket: aws.String(w.BackupBucket), Key: aws.String(key)})
	if err != nil {
		var refused smithy.APIError
		if errors.As(err, &refused) {
			switch refused.ErrorCode() {
			case "NoSuchKey", "NotFound":
				return reading{}, errReadingAbsent
			case "AccessDenied":
				// S3 can return 403 for a missing key with prefix-scoped ListBucket.
				// Only a successful empty listing proves that the reading is absent.
				listing, listErr := w.S3.ListObjectsV2(ctx, &s3.ListObjectsV2Input{
					Bucket: aws.String(w.BackupBucket), Prefix: aws.String(key), MaxKeys: aws.Int32(1),
				})
				if listErr == nil && !aws.ToBool(listing.IsTruncated) && len(listing.Contents) == 0 {
					return reading{}, errReadingAbsent
				}
			}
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

func decodeReading(body []byte, world string, stamp time.Time) (reading, error) {
	var raw struct {
		Schema  int                          `json:"schema"`
		World   string                       `json:"world"`
		TakenAt string                       `json:"taken_at"`
		Players map[string]map[string]*int64 `json:"players"`
		// Placements is held apart: a fault in the extra never makes the five counters unreadable.
		Placements json.RawMessage `json:"placements"`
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
	known := raw.Schema == readingSchema && raw.Placements == nil ||
		raw.Schema == placementSchema && world == placementWorld && raw.Placements != nil
	if !known || raw.World != world || raw.Players == nil || len(raw.Players) > maxReadingPlayers ||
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
			count := counts[name]
			if count == nil || *count < 0 || *count > safeInteger {
				return reading{}, errors.New("the reading holds a faulty count")
			}
			*set.field(name) = *count
		}
		players[digest] = set
	}
	found := reading{takenAt: takenAt, players: players}
	if raw.Schema == placementSchema {
		found.placements = decodePlacements(raw.Placements)
	}
	return found, nil
}

// decodePlacements answers nil for anything but a whole checkpoint, an empty one included.
func decodePlacements(body json.RawMessage) *placements {
	var raw struct {
		Generation string            `json:"generation"`
		Counts     map[string]*int64 `json:"counts"`
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&raw) != nil || !generationKey.MatchString(raw.Generation) || raw.Counts == nil || len(raw.Counts) > maxReadingPlayers {
		return nil
	}
	found := &placements{generation: raw.Generation, counts: make(map[string]int64, len(raw.Counts))}
	for digest, count := range raw.Counts {
		if !readingDigestKey.MatchString(digest) || count == nil || *count < 0 || *count > safeInteger {
			return nil
		}
		if found.total += *count; found.total > safeInteger {
			return nil
		}
		found.counts[digest] = *count
	}
	return found
}

// An ordinary archive and its checksum establish the stop even when its optional reading failed.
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

// Archive pruning keeps the stop timestamp even when no counters could be saved.
// Otherwise an older weekly backup could silently replace a goal's final sample.
func (w *Worlds) finalStop(ctx context.Context, q ContributionQuery, stops []time.Time) (time.Time, error) {
	var newest time.Time
	for _, stop := range stops {
		if stop.Before(q.Before) {
			newest = stop
		}
	}
	if len(stops) > 0 && stops[len(stops)-1].Before(q.Before) {
		return newest, nil
	}
	prefix := "instances/" + q.World + "/readings/confirmed/"
	pages := s3.NewListObjectsV2Paginator(w.S3, &s3.ListObjectsV2Input{Bucket: aws.String(w.BackupBucket), Prefix: aws.String(prefix)},
		func(o *s3.ListObjectsV2PaginatorOptions) { o.StopOnDuplicateToken = true })
	for pages.HasMorePages() {
		page, err := pages.NextPage(ctx)
		if err != nil {
			return time.Time{}, err
		}
		if aws.ToBool(page.IsTruncated) && !pages.HasMorePages() {
			return time.Time{}, errors.New("incomplete stop list")
		}
		for _, item := range page.Contents {
			stamp, ok := strings.CutPrefix(aws.ToString(item.Key), prefix)
			if !ok {
				continue
			}
			stop, err := time.Parse(stampLayout, stamp)
			if err == nil && stop.After(newest) && stop.Before(q.Before) {
				newest = stop
			}
		}
	}
	return newest, nil
}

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
	newest, err := w.readingAt(ctx, world, stops[len(stops)-1])
	switch {
	case errors.Is(err, errReadingAbsent):
		return Totals{}, fmt.Errorf("%w: %w", ErrNoTotals, err)
	case err != nil:
		return Totals{}, unconfirmed(err)
	}
	var sum TotalCounts
	for _, name := range counterNames {
		total, err := sumOf(newest.players, func(set CounterSet) int64 { return *set.field(name) })
		if err != nil {
			return Totals{}, unconfirmed(err)
		}
		*sum.field(name) = total
	}
	if newest.placements != nil {
		sum.BlocksPlaced = &newest.placements.total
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
	sample, err := w.finalStop(ctx, query, stops)
	if err != nil {
		return Contributions{}, unconfirmed(err)
	}
	if sample.IsZero() || sample.Before(query.Start) {
		return Contributions{}, unconfirmed(errors.New("no confirmed stop between the baseline and the cutoff"))
	}
	start, err := w.readingAt(ctx, query.World, query.Start)
	switch {
	case errors.Is(err, errReadingAbsent):
		return Contributions{}, fmt.Errorf("%w: the baseline: %w", ErrNoTotals, err)
	case err != nil:
		return Contributions{}, unconfirmed(err)
	}
	latest := start
	if !sample.Equal(query.Start) {
		if latest, err = w.readingAt(ctx, query.World, sample); err != nil {
			return Contributions{}, unconfirmed(fmt.Errorf("the sample: %w", err))
		}
	}
	now, then := map[string]int64{}, map[string]int64{}
	if query.Counter == placementCounter {
		// Hand placements need a checkpoint at both ends, of one generation, or there is nothing to compare.
		if start.placements == nil {
			return Contributions{}, fmt.Errorf("%w: the baseline has no placements", ErrNoTotals)
		}
		if latest.placements == nil || latest.placements.generation != start.placements.generation {
			return Contributions{}, unconfirmed(errors.New("the sample has no placements of the baseline's generation"))
		}
		now, then = latest.placements.counts, start.placements.counts
	} else {
		for digest, set := range latest.players {
			now[digest] = *set.field(query.Counter)
		}
		for digest, set := range start.players {
			then[digest] = *set.field(query.Counter)
		}
	}
	scores := map[string]int64{}
	var total int64
	for digest, count := range now {
		if score := count - then[digest]; score > 0 {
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

func (w *Worlds) leaderboard(ctx context.Context, world string, scores map[string]int64) ([]PlayerScore, error) {
	var list []Listed
	if err := w.read(ctx, w.AllowlistParameter, "allowlist", &list); err != nil {
		return nil, err
	}
	if list == nil {
		return nil, errors.New("allowlist is not a list")
	}
	rows := []PlayerScore{}
	seen := make(map[string]bool, len(list))
	for _, entry := range list {
		uuid := strings.ToLower(entry.UUID)
		if !canonicalUUID.MatchString(uuid) || seen[uuid] || validatePlayerName(entry.Edition, entry.Name) != nil {
			return nil, errors.New("unconfirmed player identity")
		}
		seen[uuid] = true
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

type totalsRequest struct {
	world string
	goal  *ContributionQuery
}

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
	counter := values.Get("counter")
	if len(values) != len(totalsQueryFields) || !(slices.Contains(counterNames, counter) || counter == placementCounter && world == placementWorld) {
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
		World: world, Counter: counter, Start: start, Before: before, Leaderboard: leaderboard == "1",
	}}, true
}
