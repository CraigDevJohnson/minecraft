package main

import (
	"cmp"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	ssmtypes "github.com/aws/aws-sdk-go-v2/service/ssm/types"
	"github.com/aws/smithy-go"
)

// The states the Launcher page understands (the-lobby docs/minecraft-backend.md).
const (
	Stopped     = "stopped"
	Starting    = "starting"
	Ready       = "ready"
	Stopping    = "stopping"
	Maintenance = "maintenance"
	Failed      = "failed"
	Unknown     = "unknown"
)

const (
	javaPort           = 25565
	diskWarningPercent = 80
	// remoteCommand is the same host interface the idle stop uses.
	remoteCommand = "/usr/local/sbin/minecraft-instance --config /etc/minecraft/operator.json"
	// startDeadline bounds a start this function began. A start still unfinished after it is reported failed,
	// so a Member can try again even if the follow-up run was lost.
	startDeadline = 15 * time.Minute
	// bootGrace covers a host that some other caller, such as the workstation start, launched recently:
	// it is starting until then, and a running host without a game after it is in maintenance.
	bootGrace = 10 * time.Minute
	// pingAttempt bounds one status ping of the game.
	pingAttempt = 2 * time.Second
	// finishMargin ends a follow-up this long before its start's deadline, so it has written its last state
	// before the start is reported failed and a Member can start again.
	finishMargin = 30 * time.Second
	// commandDelivery is how long SSM may hold the game start before delivering it, in seconds (its minimum).
	commandDelivery = 30
	// stoppedGrace is how long a follow-up waits for EC2 to show the host leaving stopped. EC2's description
	// lags a start by seconds; a host still stopped after this was not started.
	stoppedGrace = 2 * time.Minute
	// Standard SSM parameters accept 4096 bytes, including any JSON escapes.
	recordLimit = 4096
)

// pollEvery is how often a follow-up run checks EC2, SSM and the remote command. Tests shorten it.
var pollEvery = 3 * time.Second

var commandIdentity = regexp.MustCompile(`^[0-9a-f-]{36}$`)

// EC2API is the subset of EC2 the function calls.
type EC2API interface {
	DescribeInstances(context.Context, *ec2.DescribeInstancesInput, ...func(*ec2.Options)) (*ec2.DescribeInstancesOutput, error)
	StartInstances(context.Context, *ec2.StartInstancesInput, ...func(*ec2.Options)) (*ec2.StartInstancesOutput, error)
	StopInstances(context.Context, *ec2.StopInstancesInput, ...func(*ec2.Options)) (*ec2.StopInstancesOutput, error)
}

// SSMAPI is the subset of Systems Manager the function calls.
type SSMAPI interface {
	ParameterAPI
	PutParameter(context.Context, *ssm.PutParameterInput, ...func(*ssm.Options)) (*ssm.PutParameterOutput, error)
	SendCommand(context.Context, *ssm.SendCommandInput, ...func(*ssm.Options)) (*ssm.SendCommandOutput, error)
	GetCommandInvocation(context.Context, *ssm.GetCommandInvocationInput, ...func(*ssm.Options)) (*ssm.GetCommandInvocationOutput, error)
	DescribeInstanceInformation(context.Context, *ssm.DescribeInstanceInformationInput, ...func(*ssm.Options)) (*ssm.DescribeInstanceInformationOutput, error)
}

// Config is one world's, supplied by the function's environment and the pinned server content.
type Config struct {
	HostID string
	// Instance is the world's id, which also names the one instance its host runs.
	Instance string
	// ServerName is the world's display name.
	ServerName             string
	PublicHostname         string
	BedrockPort            int
	StateParameter         string
	IdleStopStateParameter string
	IdleAfter              time.Duration
}

// Session is this function's record of the last start, stop or restore it began, kept in an SSM parameter.
// LaunchTime ties it to one EC2 run once the host is running, so a later run never inherits an old request's
// outcome.
type Session struct {
	RequestedAt time.Time `json:"requested_at,omitzero"`
	LaunchTime  time.Time `json:"launch_time,omitzero"`
	// Phase is starting, ready or failed for a start; stopping, stopped or stop-failed for a stop; restoring
	// or failed for a restore, which a fresh start's record replaces once the archive is in place.
	Phase string `json:"phase,omitempty"`
	// DNS is current or failed once a start, restore or stop has pointed or parked the hostname, and pending
	// while a stop owes its parking.
	DNS    string `json:"dns,omitempty"`
	Detail string `json:"detail,omitempty"`
	// Force marks a stop asked with the force flag. One without it asks the game again, just before the
	// drain, whether anybody is playing.
	Force bool `json:"force,omitempty"`
	// A stop's drain command on the host, once sent, so a fresh run can follow it where the last one ended.
	DrainCommandID string    `json:"drain_command_id,omitempty"`
	DrainSentAt    time.Time `json:"drain_sent_at,omitzero"`
	// KeptArchive is the pre-upgrade key reported by this start's host adapter.
	KeptArchive string `json:"kept_archive,omitempty"`
	// RestoreKey is the S3 key of the archive a restore puts in place of the world.
	RestoreKey string `json:"restore_key,omitempty"`
	// A restore's command on the host, once sent, so a fresh run can follow it where the last one ended.
	RestoreCommandID   string    `json:"restore_command_id,omitempty"`
	RestoreAttemptedAt time.Time `json:"restore_sent_at,omitzero"`

	LastRestore RestoreReceipt `json:"last_restore,omitzero"`
}

// Status is one world as players see it: the answer to POST /server/start, POST /server/stop and
// POST /server/restore, and each world's part of the answer to GET /server.
type Status struct {
	Name         string     `json:"name"`
	State        string     `json:"state"`
	LastKnown    string     `json:"last_known,omitempty"`
	Connection   Connection `json:"connection"`
	KeptArchive  string     `json:"kept_archive,omitempty"`
	StartPending bool       `json:"start_pending,omitempty"`
	IdleStopAt   time.Time  `json:"idle_stop_at,omitzero"`
}

type Connection struct {
	Java    *Endpoint `json:"java,omitempty"`
	Bedrock *Endpoint `json:"bedrock,omitempty"`
}

type Endpoint struct {
	Address string `json:"address"`
	Port    int    `json:"port,omitempty"`
}

// Launcher runs one world. It reports the world's state to the site and the operator's workflow, and starts,
// stops and restores its host and game the way the workstation and host commands do.
type Launcher struct {
	Log    *slog.Logger
	Config Config
	EC2    EC2API
	SSM    SSMAPI
	// Ping reports whether a Minecraft server answers a status request at address.
	Ping func(ctx context.Context, address string) (int, error)
	// PointDNS points the players' hostname at the running host's address.
	PointDNS func(ctx context.Context, address string) error
	// FollowUp runs FinishStart outside the request, so the page gets its answer at once, and again when a
	// restore's run ends before the restore does.
	FollowUp func(ctx context.Context) error
	// FollowUpStop runs FinishStop outside the request, and again when a run ends before the stop does.
	FollowUpStop func(ctx context.Context) error
	// CheckArchive checks the named archive in this world's backup prefix before recording a restore.
	CheckArchive func(ctx context.Context, archive string) error
	// Mods answers the ids of the mods that are on for this world, sorted.
	Mods func(ctx context.Context) ([]string, error)
	// Whitelist answers the family's allowlist as the whitelist.json a start carries to the host.
	Whitelist func(ctx context.Context) ([]byte, error)
	// Ops answers this world's operators as the ops.json a start carries to the host.
	Ops func(ctx context.Context) ([]byte, error)
	// Adapter is the host adapter this launcher installs before each command that needs it.
	Adapter *HostAdapter
	Now     func() time.Time

	tryParallelStatus atomic.Bool
}

type host struct {
	state      ec2types.InstanceStateName
	launchTime time.Time
	publicIP   string
}

// ErrNoServer means the function has no host configured.
var ErrNoServer = errors.New("no server is configured")

// Status reports the server as players see it. AWS errors become unknown, never a guess.
func (l *Launcher) Status(ctx context.Context) (Status, error) {
	return l.statusOf(ctx, l.describeHost)
}

func (l *Launcher) statusOf(ctx context.Context, describe func(context.Context) (host, error)) (Status, error) {
	if l.Config.HostID == "" {
		return Status{}, ErrNoServer
	}
	var session Session
	var sessionErr error
	var reading sync.WaitGroup
	parallel := l.tryParallelStatus.Load()
	if parallel {
		reading.Go(func() { session, sessionErr = l.loadSession(ctx) })
	}
	h, hostErr := describe(ctx)
	reading.Wait()
	if !parallel || hostErr != nil || sessionErr != nil || !h.confirmsParking(session) {
		session, sessionErr = l.loadSession(ctx)
	}
	l.tryParallelStatus.Store(hostErr == nil && sessionErr == nil && h.confirmsParking(session))
	if sessionErr != nil {
		session = unreadable
	}
	if err := cmp.Or(hostErr, sessionErr); err != nil {
		return l.answer(Unknown, session), err
	}
	game, err := l.classify(ctx, h, session)
	if err != nil {
		// Keep the current run's record, so a DNS failure stays hidden while AWS can't be read.
		return l.answer(Unknown, l.current(h, session)), err
	}
	current := l.current(h, session)
	status := l.answer(game.state, current)
	status.IdleStopAt = game.idleStopAt
	if game.state == Ready && current.Phase == Ready && !current.LaunchTime.IsZero() && l.validKeptArchive(current.KeptArchive) {
		status.KeptArchive = current.KeptArchive
	}
	return status, nil
}

func (s Session) parked() bool {
	return s.Phase == Stopped && s.DNS == "current" && !s.LaunchTime.IsZero()
}

func (h host) confirmsParking(s Session) bool {
	return h.state == ec2types.InstanceStateNameStopped && s.parked() && h.launchTime.Equal(s.LaunchTime)
}

// Start starts a stopped or failed server and answers its status. Repeating it while a start is under way,
// or while the server runs, changes nothing.
func (l *Launcher) Start(ctx context.Context) (Status, bool, error) {
	if l.Config.HostID == "" {
		return Status{}, false, ErrNoServer
	}
	h, err := l.describeHost(ctx)
	if err != nil {
		return l.unknown(ctx), false, err
	}
	session, err := l.loadSession(ctx)
	if err != nil {
		return l.answer(Unknown, unreadable), false, err
	}
	now := l.Now().UTC()
	switch h.state {
	case ec2types.InstanceStateNameStopped:
		if session.Phase == Restoring && now.Sub(session.RequestedAt) < stoppedGrace {
			// A restore of ours was just recorded and EC2's description still lags its start. A start recorded
			// now would replace it, and the game would come up without the archive.
			return l.answer(Starting, session), false, nil
		}
		// Record the start before EC2 sees it, so every status read from here on knows a start is under way.
		next := Session{RequestedAt: session.nextRequestAt(now), Phase: Starting}
		status, started, err := l.recordRequest(ctx, session.RequestedAt, next)
		if !started {
			return status, false, err
		}
		return status, true, errors.Join(l.startHost(ctx), l.followUp(ctx))
	case ec2types.InstanceStateNameRunning, ec2types.InstanceStateNamePending:
		game, err := l.classify(ctx, h, session)
		if err != nil {
			return l.answer(Unknown, l.current(h, session)), false, err
		}
		if game.state != Failed {
			status := l.answer(game.state, l.current(h, session))
			status.IdleStopAt = game.idleStopAt
			return status, false, nil
		}
		// The host runs, or is still pending, but this function's start failed: try again on the same run.
		next := Session{RequestedAt: session.nextRequestAt(now), LaunchTime: h.launchTime, Phase: Starting}
		status, started, err := l.recordRequest(ctx, session.RequestedAt, next)
		if !started {
			return status, false, err
		}
		return status, true, l.followUp(ctx)
	default:
		// Stopping and anything else: someone else's transition is under way.
		state, err := l.decide(ctx, h, session)
		if err != nil {
			return l.answer(Unknown, l.current(h, session)), false, err
		}
		return l.answer(state, l.current(h, session)), false, nil
	}
}

// startHost asks EC2 to start the stopped host for a request already recorded, and answers only a refusal
// worth counting. No error here fails the request. IncorrectInstanceState means another Member's start moved
// the host on first, an error without EC2's answer may hide an accepted start, and a refusal such as throttling
// can meet another Member's accepted start that a fresh description does not show yet. The request stands and
// its follow-up decides: it repeats harmlessly, or records the failure once the host has stayed stopped.
func (l *Launcher) startHost(ctx context.Context) error {
	_, err := l.EC2.StartInstances(ctx, &ec2.StartInstancesInput{InstanceIds: []string{l.Config.HostID}})
	var refused smithy.APIError
	if errors.As(err, &refused) && refused.ErrorCode() != "IncorrectInstanceState" {
		return fmt.Errorf("start host: %w", err)
	}
	return nil
}

// unknown answers when the host cannot be read. A saved DNS failure still hides the address: it may be this run's.
func (l *Launcher) unknown(ctx context.Context) Status {
	session, err := l.loadSession(ctx)
	if err != nil {
		session = unreadable
	}
	return l.answer(Unknown, session)
}

// unreadable stands in for launcher state that could not be read: whether DNS follows the host is unknown,
// so the answer shows no address.
var unreadable = Session{DNS: "failed"}

func (l *Launcher) followUp(ctx context.Context) error {
	if err := l.FollowUp(ctx); err != nil {
		// The start stands; without its follow-up it is reported failed after startDeadline, and can be retried.
		return fmt.Errorf("hand off the rest of the start: %w", err)
	}
	return nil
}

// decide applies the state rules. Only a game answering a status ping is ready.
func (l *Launcher) decide(ctx context.Context, h host, session Session) (string, error) {
	game, err := l.classify(ctx, h, session)
	return game.state, err
}

type classification struct {
	state      string
	players    int
	idleStopAt time.Time
}

// classify applies the state rules and, when the game answers, reports how many players it has online.
func (l *Launcher) classify(ctx context.Context, h host, session Session) (classification, error) {
	switch h.state {
	case ec2types.InstanceStateNamePending:
		// A start or restore of ours that failed or ran out of time stays failed even while EC2 is stuck pending.
		if session, ok := l.sessionFor(h, session); ok && (session.Phase == Failed || overdue(session, l.Now().UTC())) {
			return classification{state: Failed}, nil
		}
		return classification{state: Starting}, nil
	case ec2types.InstanceStateNameStopping, ec2types.InstanceStateNameShuttingDown:
		return classification{state: Stopping}, nil
	case ec2types.InstanceStateNameStopped:
		return classification{state: Stopped}, nil
	case ec2types.InstanceStateNameRunning:
	default:
		return classification{state: Unknown}, nil
	}
	// A drain comes first: the game still answers while it saves and backs up the server.
	idle, err := l.idleStop(ctx, h)
	if err != nil {
		return classification{}, err
	}
	if idle.draining {
		return classification{state: Stopping}, nil
	}
	now := l.Now().UTC()
	if session, ok := l.sessionFor(h, session); ok && session.Phase == Stopping && now.Sub(session.RequestedAt) < stopDeadline {
		return classification{state: Stopping}, nil
	}
	// A restore's record decides before the game does. A game that answers before the adapter confirms the
	// archive, or after it refused it, was started by hand on the world the restore was to replace, so a restore
	// reads as starting until the start that follows it replaces its record, and as failed once it failed on the
	// run it reached. A restore of a stopped host that failed before its follow-up saw the host running never
	// reached a run, and a run started some other way follows the usual rules.
	if session, ok := l.sessionFor(h, session); ok && session.restoreOverridesPing() {
		// Starting, because the page knows only these states and the game is on its way.
		if session.Phase == Restoring && !overdue(session, now) {
			return classification{state: Starting}, nil
		}
		return classification{state: Failed}, nil
	}
	if players, up := l.gameAnswers(ctx, h.publicIP); up {
		game := classification{state: Ready, players: players}
		if players == 0 {
			game.idleStopAt = idle.stopAt
		}
		return game, nil
	}
	if session, ok := l.sessionFor(h, session); ok {
		switch session.Phase {
		case Failed:
			return classification{state: Failed}, nil
		case Starting:
			if !overdue(session, now) {
				return classification{state: Starting}, nil
			}
			return classification{state: Failed}, nil
		}
		// A start that reached ready and whose game no longer answers was stopped on purpose or by a stop
		// in progress, and a stop of ours that failed or ran out of time left the host running without its
		// game; either way it is not a Member's to start again.
		return classification{state: Maintenance}, nil
	}
	if now.Sub(h.launchTime) < bootGrace {
		return classification{state: Starting}, nil
	}
	return classification{state: Maintenance}, nil
}

func (s Session) restoreOverridesPing() bool {
	return s.Phase == Restoring || (s.Phase == Failed && s.RestoreKey != "" && !s.LaunchTime.IsZero())
}

// overdue reports whether a start or restore of ours has run past its deadline, and is then reported failed.
func overdue(session Session, now time.Time) bool {
	switch session.Phase {
	case Starting:
		return now.Sub(session.RequestedAt) >= startDeadline
	case Restoring:
		return now.Sub(session.RequestedAt) >= restoreDeadline
	}
	return false
}

// gameAnswers reports whether the game answers a status ping, and how many players it has online when it does.
func (l *Launcher) gameAnswers(ctx context.Context, address string) (int, bool) {
	if net.ParseIP(address) == nil {
		return 0, false
	}
	target := net.JoinHostPort(address, strconv.Itoa(javaPort))
	// One retry, so a single dropped packet does not turn a running game into maintenance.
	// Each attempt is short: the site gives the whole status request only a few seconds.
	for attempt := 0; attempt < 2; attempt++ {
		attemptCtx, cancel := context.WithTimeout(ctx, pingAttempt)
		players, err := l.Ping(attemptCtx, target)
		cancel()
		if err == nil {
			return players, true
		}
	}
	return 0, false
}

// sessionFor returns this function's start or stop record when it belongs to the host's current run.
func (l *Launcher) sessionFor(h host, session Session) (Session, bool) {
	if session.Phase == "" || session.RequestedAt.IsZero() {
		return Session{}, false
	}
	if !session.LaunchTime.IsZero() {
		return session, session.LaunchTime.Equal(h.launchTime)
	}
	// Not yet tied to a run: it belongs to a run launched soon after it was requested (with a little clock
	// slack), never to one somebody else launched much later.
	return session, !h.launchTime.Before(session.RequestedAt.Add(-time.Minute)) && h.launchTime.Before(session.RequestedAt.Add(startDeadline))
}

func (l *Launcher) current(h host, session Session) Session {
	if current, ok := l.sessionFor(h, session); ok && h.state == ec2types.InstanceStateNameRunning {
		return current
	}
	if h.state == ec2types.InstanceStateNameStopped && unparked(session) {
		// The host is off but the hostname may still point at its old address: the status shows none until a
		// repeated stop parks it.
		return Session{DNS: "failed"}
	}
	return Session{}
}

func (l *Launcher) answer(state string, session Session) Status {
	status := Status{Name: l.Config.ServerName, State: state}
	status.StartPending = state == Ready && session.Phase == Starting && !overdue(session, l.Now())
	// The hostname is the verified address only while it follows the host. A start of ours that could not
	// update it leaves players without a working address, so the page shows none rather than a wrong one.
	if session.DNS != "failed" {
		status.Connection = Connection{
			Java:    &Endpoint{Address: l.Config.PublicHostname},
			Bedrock: &Endpoint{Address: l.Config.PublicHostname, Port: l.Config.BedrockPort},
		}
	}
	return status
}

type idleStopProgress struct {
	draining bool
	stopAt   time.Time
}

func (l *Launcher) idleStop(ctx context.Context, h host) (idleStopProgress, error) {
	if l.Config.IdleStopStateParameter == "" {
		return idleStopProgress{}, nil
	}
	output, err := l.SSM.GetParameter(ctx, &ssm.GetParameterInput{Name: aws.String(l.Config.IdleStopStateParameter)})
	var missing *ssmtypes.ParameterNotFound
	if errors.As(err, &missing) {
		return idleStopProgress{}, nil
	}
	if err != nil {
		return idleStopProgress{}, fmt.Errorf("read idle-stop state: %w", err)
	}
	var state struct {
		LaunchTime     time.Time `json:"launch_time"`
		DrainCommandID string    `json:"drain_command_id"`
		StopRequested  bool      `json:"stop_requested"`
	}
	var data []byte
	if output.Parameter != nil {
		data = []byte(aws.ToString(output.Parameter.Value))
	}
	if json.Unmarshal(data, &state) != nil {
		return idleStopProgress{}, errors.New("read idle-stop state: parameter does not hold a state object")
	}
	if !state.LaunchTime.Equal(h.launchTime) {
		return idleStopProgress{}, nil
	}
	if state.DrainCommandID != "" || state.StopRequested {
		return idleStopProgress{draining: true}, nil
	}
	return idleStopProgress{stopAt: l.idleStopEstimate(data, h.launchTime)}, nil
}

func (l *Launcher) idleStopEstimate(data []byte, launchTime time.Time) time.Time {
	var timer struct {
		IdleSince time.Time `json:"idle_since"`
		Blocked   string    `json:"blocked"`
	}
	if l.Config.IdleAfter == 0 || json.Unmarshal(data, &timer) != nil ||
		timer.Blocked != "" || timer.IdleSince.Before(launchTime) || timer.IdleSince.After(l.Now()) {
		return time.Time{}
	}
	return timer.IdleSince.UTC().Add(l.Config.IdleAfter)
}

// FinishStart does the rest of a start once EC2 has accepted it.
// It waits for the host, points DNS at it, waits for SSM, and asks the host's adapter to start the game. A
// restore's record is finished by finishRestore instead.
func (l *Launcher) FinishStart(ctx context.Context) error {
	requested, err := l.loadSession(ctx)
	if err != nil {
		return err
	}
	if requested.Phase == Restoring {
		return l.finishRestore(ctx, requested)
	}
	if requested.Phase == Starting {
		// A follow-up that waited in Lambda's queue still ends inside its start's deadline, so it never
		// overwrites a retry a Member began once the start was reported failed.
		remaining := requested.RequestedAt.Add(startDeadline - finishMargin).Sub(l.Now())
		if remaining <= 0 {
			return errors.New("the start passed its deadline before its follow-up ran")
		}
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, remaining)
		defer cancel()
	}
	h, err := l.waitRunning(ctx, requested.RequestedAt)
	if err != nil {
		// Only the start this follow-up was sent for may be failed: a retry recorded meanwhile is left alone.
		return l.fail(ctx, requested, err)
	}
	session, err := l.loadSession(ctx)
	if err != nil {
		return err
	}
	if _, ok := l.sessionFor(h, session); !ok || session.Phase != Starting {
		if ok && session.Phase == Ready {
			return nil // a repeated tap's follow-up found the start already finished
		}
		return errors.New("no start of this function is under way for the running host")
	}
	session.LaunchTime = h.launchTime
	// DNS goes first, so the record propagates while the game boots. Its failure never stops the game.
	session.DNS = "current"
	if err := l.PointDNS(ctx, h.publicIP); err != nil {
		session.DNS = "failed"
	}
	if err := l.saveOwned(ctx, session); errors.Is(err, errFinished) {
		return nil
	} else if err != nil {
		return err
	}
	if err := l.waitSSM(ctx); err != nil {
		return l.fail(ctx, session, err)
	}
	started, err := l.startGame(ctx)
	if err != nil {
		return l.fail(ctx, session, err)
	}
	session.KeptArchive = started.keptArchive
	session.Phase = Ready
	session.Detail = ""
	if err := l.saveOwned(ctx, session); errors.Is(err, errFinished) {
		return nil
	} else if err != nil {
		return err
	}
	var dnsErr error
	if session.DNS == "failed" {
		dnsErr = errors.New("the game started but DNS was not updated")
	}
	return errors.Join(dnsErr, l.reportDiskUsage(ctx, started.usedPercent))
}

func (l *Launcher) reportDiskUsage(ctx context.Context, used *int) error {
	log := l.Log
	if log == nil {
		log = slog.Default()
	}
	var percent any
	if used != nil {
		percent = *used
	}
	log.InfoContext(ctx, "start disk usage", "world", l.Config.Instance, "used_percent", percent)
	if used != nil && *used >= diskWarningPercent {
		return fmt.Errorf("disk at %d%% on %s", *used, l.Config.Instance)
	}
	return nil
}

func (s Session) nextRequestAt(now time.Time) time.Time {
	if !now.After(s.RequestedAt) {
		return s.RequestedAt.Add(time.Nanosecond)
	}
	return now
}

// Only the caller that records a new request may hand off its follow-up.
func (l *Launcher) recordRequest(ctx context.Context, owner time.Time, session Session) (Status, bool, error) {
	saved, err := l.loadSession(ctx)
	if err != nil {
		return l.answer(Unknown, unreadable), false, err
	}
	if !saved.RequestedAt.Equal(owner) {
		if saved.Phase == session.Phase && saved.LaunchTime.Equal(session.LaunchTime) {
			age := l.Now().Sub(saved.RequestedAt)
			if (saved.Phase == Starting && age < startDeadline) || (saved.Phase == Stopping && age < stopDeadline) {
				return l.answer(saved.Phase, saved), false, nil
			}
		}
		return l.answer(Unknown, unreadable), false, errSuperseded
	}
	state := session.Phase
	if state == Restoring {
		state = Starting
	} else {
		session.LastRestore = saved.LastRestore
	}
	if err := l.saveSession(ctx, session); err != nil {
		return l.answer(Unknown, unreadable), false, err
	}
	return l.answer(state, session), true, nil
}

// saveOwned saves a follow-up's progress only while its request still owns the record, so a sibling
// follow-up of an older request never overwrites a retry a Member began since.
func (l *Launcher) saveOwned(ctx context.Context, session Session) error {
	return l.replaceOwned(ctx, session.RequestedAt, session)
}

// replaceOwned saves session in place of the record of the request made at requestedAt, only while that
// request still owns the record and has not finished.
func (l *Launcher) replaceOwned(ctx context.Context, requestedAt time.Time, session Session) error {
	if err := l.checkOwner(ctx, requestedAt); err != nil {
		return err
	}
	return l.saveSession(ctx, session)
}

func (l *Launcher) checkOwner(ctx context.Context, requestedAt time.Time) error {
	saved, err := l.loadSession(ctx)
	if err != nil {
		return err
	}
	switch {
	case !requestedAt.IsZero() && saved.RequestedAt.After(requestedAt):
		return errSuperseded
	case !saved.RequestedAt.Equal(requestedAt):
		return errors.New("the launcher record does not match the request")
	case finished(saved):
		return errFinished
	}
	return nil
}

var (
	errSuperseded = errors.New("a later request owns the record")
	errFinished   = errors.New("the request already finished")
)

func finished(session Session) bool {
	return session.Phase == Ready || session.Phase == Stopped || (session.Phase == Failed && session.RestoreKey != "")
}

// fail records a start or restore as failed. A deadline that ended it must not also lose its record.
func (l *Launcher) fail(ctx context.Context, session Session, cause error) error {
	return l.failWith(ctx, session, cause, Failed)
}

func (l *Launcher) failWith(ctx context.Context, session Session, cause error, phase string) error {
	return errors.Join(cause, l.record(ctx, session, cause, phase))
}

// record ends a request's record in phase with cause as its reason, and answers only whether that was saved.
func (l *Launcher) record(ctx context.Context, session Session, cause error, phase string) error {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	saved, err := l.loadSession(ctx)
	if err != nil {
		return err
	}
	if finished(saved) || session.RequestedAt.IsZero() || !saved.RequestedAt.Equal(session.RequestedAt) {
		return nil // a repeated follow-up already finished this request, or a later request owns the record now
	}
	session.Phase = phase
	session.Detail = cause.Error()
	return l.saveSession(ctx, session)
}

// waitRunning waits for the host to run with a public address. A host still stopped stoppedGrace after the
// start was requested was not started.
func (l *Launcher) waitRunning(ctx context.Context, requestedAt time.Time) (host, error) {
	for {
		h, err := l.describeHost(ctx)
		if err != nil {
			return host{}, err
		}
		switch h.state {
		case ec2types.InstanceStateNameRunning:
			if net.ParseIP(h.publicIP) != nil {
				return h, nil
			}
		case ec2types.InstanceStateNameStopped:
			// Stopped is EC2's eventual consistency right after StartInstances, for a few seconds.
			if !requestedAt.IsZero() && l.Now().Sub(requestedAt) >= stoppedGrace {
				return host{}, errors.New("EC2 did not start the host")
			}
		case ec2types.InstanceStateNamePending:
		default:
			return host{}, fmt.Errorf("host cannot reach running from %s", h.state)
		}
		if err := l.pause(ctx, "the host did not reach running"); err != nil {
			return host{}, err
		}
	}
}

func (l *Launcher) waitSSM(ctx context.Context) error {
	for {
		output, err := l.SSM.DescribeInstanceInformation(ctx, &ssm.DescribeInstanceInformationInput{
			Filters: []ssmtypes.InstanceInformationStringFilter{{Key: aws.String("InstanceIds"), Values: []string{l.Config.HostID}}},
		})
		if err != nil {
			return fmt.Errorf("describe SSM node: %w", err)
		}
		for _, node := range output.InstanceInformationList {
			if aws.ToString(node.InstanceId) == l.Config.HostID && node.PingStatus == ssmtypes.PingStatusOnline {
				return nil
			}
		}
		if err := l.pause(ctx, "the host did not come online in SSM"); err != nil {
			return err
		}
	}
}

type startResult struct {
	keptArchive string
	usedPercent *int
}

func (l *Launcher) startGame(ctx context.Context) (startResult, error) {
	// Delivery and execution together end before this run's deadline, so the remote start never outlives the
	// start it belongs to and overlaps a retry.
	timeout := 600
	if deadline, ok := ctx.Deadline(); ok {
		timeout = int(time.Until(deadline).Seconds()) - commandDelivery - 15
		if timeout < 30 {
			return startResult{}, errors.New("too little time is left to start the game")
		}
	}
	// The mods, the allowlist and the operators are read now, so a switch or a change made up to this moment
	// reaches the game.
	mods, err := l.Mods(ctx)
	if err != nil {
		return startResult{}, err
	}
	whitelist, err := l.Whitelist(ctx)
	if err != nil {
		return startResult{}, err
	}
	ops, err := l.Ops(ctx)
	if err != nil {
		return startResult{}, err
	}
	id, err := l.sendCommand(ctx, l.onHost(startScript(l.Config.Instance, mods, whitelist, ops)), "minecraft launcher start", timeout)
	if err != nil {
		return startResult{}, fmt.Errorf("send game start: %w", err)
	}
	for {
		invocation, err := l.SSM.GetCommandInvocation(ctx, &ssm.GetCommandInvocationInput{CommandId: aws.String(id), InstanceId: aws.String(l.Config.HostID)})
		var missing *ssmtypes.InvocationDoesNotExist
		switch {
		case errors.As(err, &missing):
		case err != nil:
			return startResult{}, fmt.Errorf("follow game start: %w", err)
		case invocation.Status == ssmtypes.CommandInvocationStatusSuccess:
			return l.checkStarted(aws.ToString(invocation.StandardOutputContent), invocation.ResponseCode)
		case invocation.Status == ssmtypes.CommandInvocationStatusPending, invocation.Status == ssmtypes.CommandInvocationStatusInProgress, invocation.Status == ssmtypes.CommandInvocationStatusDelayed:
		default:
			return startResult{}, fmt.Errorf("game start ended with status %s", invocation.Status)
		}
		if err := l.pause(ctx, "the game start did not finish"); err != nil {
			return startResult{}, err
		}
	}
}

// startScript writes the family's allowlist and the world's operators to private files on the host (mktemp
// creates them with mode 0600), starts the game with them and with the mods that are on, and removes them. The
// adapter writes them over the stopped server's whitelist.json and ops.json, so a restored archive never brings a
// removed player or operator back. Like a player's identity (playerScript), each file travels base64-encoded, so
// the script carries only characters the single quotes keep literal; the world's and the mods' ids are the
// manifest's, which LoadManifest checked. It runs under `set -eu` after the adapter's installation (onHost).
func startScript(instance string, mods []string, whitelist, ops []byte) string {
	return strings.Join([]string{
		`allowlist="$(mktemp)"`,
		`ops="$(mktemp)"`,
		`trap 'rm -f "$allowlist" "$ops"' EXIT`,
		"printf '%s' '" + base64.StdEncoding.EncodeToString(whitelist) + "' | base64 -d > \"$allowlist\"",
		"printf '%s' '" + base64.StdEncoding.EncodeToString(ops) + "' | base64 -d > \"$ops\"",
		remoteCommand + " start " + instance + " --mods=" + strings.Join(mods, ",") + ` --allowlist-file "$allowlist" --ops-file "$ops"`,
	}, "\n")
}

// sendCommand runs one shell command on the host through SSM and returns its command identity. The command
// may wait commandDelivery seconds for delivery and timeout seconds to run.
func (l *Launcher) sendCommand(ctx context.Context, command, comment string, timeout int) (string, error) {
	output, err := l.SSM.SendCommand(ctx, &ssm.SendCommandInput{
		InstanceIds:    []string{l.Config.HostID},
		DocumentName:   aws.String("AWS-RunShellScript"),
		Comment:        aws.String(comment),
		TimeoutSeconds: aws.Int32(commandDelivery),
		Parameters: map[string][]string{
			"commands":         {command},
			"executionTimeout": {strconv.Itoa(timeout)},
		},
	})
	if err != nil {
		return "", err
	}
	if output.Command == nil || !commandIdentity.MatchString(aws.ToString(output.Command.CommandId)) {
		return "", errors.New("SSM did not return a command identity")
	}
	return aws.ToString(output.Command.CommandId), nil
}

func (l *Launcher) validKeptArchive(key string) bool {
	name, ok := strings.CutPrefix(key, l.restoreKey(""))
	return ok && strings.HasPrefix(name, "keep/") && archiveName.MatchString(name)
}

// checkStarted applies the workstation start's rule: the adapter reports the instance running and ready.
func (l *Launcher) checkStarted(output string, code int32) (startResult, error) {
	if code != 0 {
		return startResult{}, errors.New("the host's adapter refused the start")
	}
	var result struct {
		Instance    string          `json:"instance"`
		Application string          `json:"application"`
		Ready       *bool           `json:"ready"`
		KeptArchive string          `json:"kept_archive"`
		Storage     json.RawMessage `json:"storage"`
	}
	if json.Unmarshal([]byte(output), &result) != nil || result.Instance != l.Config.Instance ||
		(result.KeptArchive != "" && !l.validKeptArchive(result.KeptArchive)) {
		return startResult{}, errors.New("the host's adapter returned invalid completion evidence")
	}
	if result.Application != "running" || result.Ready == nil || !*result.Ready {
		return startResult{}, errors.New("the game did not report ready after start")
	}
	return startResult{keptArchive: result.KeptArchive, usedPercent: diskUsedPercent(result.Storage)}, nil
}

func diskUsedPercent(raw json.RawMessage) *int {
	var storage struct {
		UsedPercent *int `json:"used_percent"`
	}
	if json.Unmarshal(raw, &storage) != nil || storage.UsedPercent == nil {
		return nil
	}
	if percent := *storage.UsedPercent; percent < 0 || percent > 100 {
		return nil
	}
	return storage.UsedPercent
}

func (l *Launcher) pause(ctx context.Context, timeout string) error {
	timer := time.NewTimer(pollEvery)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return errors.New(timeout + " in time")
	case <-timer.C:
		return nil
	}
}

func (l *Launcher) describeHost(ctx context.Context) (host, error) {
	output, err := l.EC2.DescribeInstances(ctx, &ec2.DescribeInstancesInput{InstanceIds: []string{l.Config.HostID}})
	if err != nil {
		return host{}, fmt.Errorf("describe host: %w", err)
	}
	var found []ec2types.Instance
	for _, reservation := range output.Reservations {
		found = append(found, reservation.Instances...)
	}
	return l.hostIn(found)
}

func (l *Launcher) hostIn(found []ec2types.Instance) (host, error) {
	if len(found) != 1 || aws.ToString(found[0].InstanceId) != l.Config.HostID || found[0].State == nil {
		return host{}, errors.New("describe host: AWS returned an unexpected host")
	}
	h := host{state: found[0].State.Name, publicIP: aws.ToString(found[0].PublicIpAddress)}
	if found[0].LaunchTime != nil {
		h.launchTime = found[0].LaunchTime.UTC()
	}
	if h.state == ec2types.InstanceStateNameRunning && h.launchTime.IsZero() {
		return host{}, errors.New("describe host: running host has no launch time")
	}
	return h, nil
}

func (l *Launcher) loadSession(ctx context.Context, options ...func(*ssm.Options)) (Session, error) {
	output, err := l.SSM.GetParameter(ctx, &ssm.GetParameterInput{Name: aws.String(l.Config.StateParameter)}, options...)
	if err != nil {
		return Session{}, fmt.Errorf("read launcher state: %w", err)
	}
	var session *Session
	if output.Parameter == nil || json.Unmarshal([]byte(aws.ToString(output.Parameter.Value)), &session) != nil || session == nil {
		return Session{}, errors.New("read launcher state: parameter does not hold a state object")
	}
	if session.LastRestore == (RestoreReceipt{}) {
		session.LastRestore = l.legacyReceipt(*session)
	}
	return *session, nil
}

func (l *Launcher) saveSession(ctx context.Context, session Session) error {
	encoded, err := json.Marshal(session)
	for len(encoded) > recordLimit && session.Detail != "" {
		session.Detail = strings.ToValidUTF8(session.Detail[:len(session.Detail)/2], "")
		encoded, err = json.Marshal(session)
	}
	if err != nil {
		return fmt.Errorf("encode launcher state: %w", err)
	}
	if len(encoded) > recordLimit {
		return errors.New("the launcher record exceeds the parameter limit")
	}
	_, err = l.SSM.PutParameter(ctx, &ssm.PutParameterInput{
		Name:      aws.String(l.Config.StateParameter),
		Value:     aws.String(string(encoded)),
		Overwrite: aws.Bool(true),
	})
	if err != nil {
		return fmt.Errorf("write launcher state: %w", err)
	}
	return nil
}
