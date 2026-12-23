package main

import (
	"context"
	"errors"
	"maps"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
)

// The outcomes a restore receipt reports.
const (
	RestoreAccepted = "accepted"
	// The adapter confirmed the archive in place, whatever the game did next.
	RestoreConfirmed = "restored"
	// RestoreFailed means the restore ended before the host was asked, or the host's command reported a failure.
	// It says nothing about the world on the disk.
	RestoreFailed = "failed"
	// RestoreUnconfirmed is never recorded: it is how an accepted restore reads once no result can follow.
	RestoreUnconfirmed = "unconfirmed"
)

// restoreReportWindow ends a report while the site, which waits seven seconds, still listens. The game may take
// four of them not to answer.
const restoreReportWindow = 6 * time.Second

// RestoreReceipt is the last restore of a world that was accepted. The world's record keeps it across starts and
// stops, until another restore of that world is accepted.
type RestoreReceipt struct {
	Archive    string `json:"archive"`
	AcceptedAt string `json:"accepted_at"`
	Outcome    string `json:"outcome"`
}

// RestoreReport is the answer to GET /server/restore. Eligible is there only when the request asked for it.
type RestoreReport struct {
	World    string          `json:"world"`
	Receipt  *RestoreReceipt `json:"receipt"`
	Eligible *bool           `json:"eligible,omitempty"`
}

func acceptedRestore(archive string, at time.Time) RestoreReceipt {
	return RestoreReceipt{Archive: archive, AcceptedAt: at.UTC().Format(time.RFC3339Nano), Outcome: RestoreAccepted}
}

func validRestoreArchive(name string) bool {
	stamp, err := time.Parse(stampLayout+".tar.gz", strings.TrimPrefix(name, "keep/"))
	return err == nil && stamp.Year() > 0 && archiveName.MatchString(name)
}

// RestoreReport answers the world's last accepted restore and, with check, whether Restore would take one now. It
// changes nothing, and Restore decides again for itself.
func (l *Launcher) RestoreReport(ctx context.Context, check bool) (RestoreReport, error) {
	ctx, cancel := context.WithTimeout(ctx, restoreReportWindow)
	defer cancel()
	report := RestoreReport{World: l.Config.Instance}
	var session Session
	var err error
	if check {
		if l.Config.HostID == "" {
			return RestoreReport{}, ErrNoServer
		}
		var target *host
		target, session, _, err = l.restoreTarget(ctx)
		report.Eligible = aws.Bool(target != nil)
	} else {
		session, err = l.loadSession(ctx)
	}
	if err = errors.Join(err, ctx.Err()); err != nil {
		return RestoreReport{}, err
	}
	if report.Receipt, err = l.receipt(session); err != nil {
		return RestoreReport{}, err
	}
	return report, nil
}

// Validate receipt evidence only for this read. An unreadable backup date
// must not prevent the ordinary start or stop of a world.
func (l *Launcher) receipt(s Session) (*RestoreReceipt, error) {
	switch s.Phase {
	case "":
		if s != (Session{}) {
			return nil, errors.New("missing launcher phase")
		}
	case Starting, Ready, Failed, Stopping, Stopped, StopFailed, Restoring:
		if s.RequestedAt.IsZero() {
			return nil, errors.New("missing request time")
		}
	default:
		return nil, errors.New("unknown launcher phase")
	}
	receipt := s.LastRestore
	if s.Phase == Restoring && (s.RestoreKey == "" || receipt.Outcome != RestoreAccepted) {
		return nil, errors.New("the active restore has no matching receipt")
	}
	if receipt == (RestoreReceipt{}) {
		return nil, nil
	}
	at, err := time.Parse(time.RFC3339Nano, receipt.AcceptedAt)
	at = at.UTC()
	if err != nil || at.IsZero() || at.Year() < 1 || at.Year() > 9999 || !validRestoreArchive(receipt.Archive) {
		return nil, errors.New("the launcher record holds no valid restore receipt")
	}
	if s.RestoreKey != "" && (s.RestoreKey != l.restoreKey(receipt.Archive) || !s.RequestedAt.Equal(at)) {
		return nil, errors.New("the restore receipt belongs to a different request")
	}
	receipt.AcceptedAt = at.Format(time.RFC3339Nano)
	switch receipt.Outcome {
	case RestoreAccepted:
		if s.Phase != Restoring || overdue(s, l.Now()) {
			receipt.Outcome = RestoreUnconfirmed
		}
	case RestoreConfirmed, RestoreFailed:
	default:
		return nil, errors.New("the launcher record holds an unknown restore outcome")
	}
	return &receipt, nil
}

// legacyReceipt answers the receipt of a record written before receipts were kept, which names an archive only
// while its restore is under way or once it failed.
func (l *Launcher) legacyReceipt(session Session) RestoreReceipt {
	if session.RestoreKey == "" {
		return RestoreReceipt{}
	}
	return acceptedRestore(strings.TrimPrefix(session.RestoreKey, l.restoreKey("")), session.RequestedAt)
}

// RestoreReport answers one world's last accepted restore and, with check, whether it may be restored now.
func (w *Worlds) RestoreReport(ctx context.Context, world string, check bool) (RestoreReport, error) {
	launcher, ok := w.Launchers[world]
	if !ok {
		return RestoreReport{}, ErrUnknownWorld
	}
	return launcher.RestoreReport(ctx, check)
}

// parseRestoreQuery reads world=<id>, alone or with check=1, and refuses anything else.
func parseRestoreQuery(raw string) (world string, check, ok bool) {
	values, err := url.ParseQuery(raw)
	world, check = values.Get("world"), values.Has("check")
	want := url.Values{"world": {world}}
	if check {
		want.Set("check", "1")
	}
	return world, check, err == nil && identifier.MatchString(world) && maps.EqualFunc(values, want, slices.Equal)
}
