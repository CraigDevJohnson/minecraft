#!/usr/bin/env bash
# Usage: launcher_call.sh status [--world ID]
#        launcher_call.sh start [--world ID]
#        launcher_call.sh stop [--world ID] [--force]
#        launcher_call.sh restore --archive NAME [--world ID]
#        launcher_call.sh archives --world ID
#        launcher_call.sh drill --world ID
#        launcher_call.sh release --world ID --archive keep/NAME
#        launcher_call.sh mods
#        launcher_call.sh mods-save|mods-preview --world ID --file PATH
#        launcher_call.sh mods-apply --world ID --file PATH --confirm
#        launcher_call.sh mod-on|mod-off --world ID --mod ID
#        launcher_call.sh allowlist-add|allowlist-remove --edition java|bedrock --player NAME
#
# Each world has its own host. The archives, drill and release actions require --world.
# Without it, status lists every world and start, stop and restore use the first.
# A mod switch applies at the next start. The allowlist covers every world.
#
# A restore takes 20261016T031500Z.tar.gz or keep/20261016T031500Z.tar.gz.
# An S3 key or URI requires --world matching the world in the key.
# A release takes keep/20261016T031500Z.tar.gz only.
#
# LAUNCHER_URL names the Function URL. Credentials come from the environment
# (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN) or, when they
# are missing and AWS_PROFILE is set, from `aws configure export-credentials`.
# They reach curl through a private configuration file, never its arguments.
set -euo pipefail

usage() {
	printf 'usage: %s status [--world ID] | start [--world ID] | stop [--world ID] [--force] | restore --archive NAME [--world ID] | archives --world ID | drill --world ID | release --world ID --archive keep/NAME | mods | mods-save|mods-preview --world ID --file PATH | mods-apply --world ID --file PATH --confirm | mod-on|mod-off --world ID --mod ID | allowlist-add|allowlist-remove --edition java|bedrock --player NAME\n' "${0##*/}" >&2
	exit 2
}

action="${1:-}"
[[ -n "$action" ]] || usage
shift
profile_action=""
case "$action" in
mods-save | mods-preview | mods-apply) profile_action=true ;;
archives | drill)
	if [[ $# != 2 || "$1" != --world || -z "$2" || "$2" == none ]]; then
		printf '%s requires exactly one --world ID. Select a world.\n' "$action" >&2
		exit 2
	fi
	;;
release)
	if [[ $# != 4 || "$1" != --world || -z "$2" || "$2" == none || "$3" != --archive ||
		! "$4" =~ ^keep/[0-9]{8}T[0-9]{6}Z\.tar\.gz$ ]]; then
		printf 'release requires --world ID --archive keep/NAME. Select a world and a kept archive.\n' >&2
		exit 2
	fi
	;;
esac
force=""
world=""
file=""
confirm=""
mod=""
archive=""
edition=""
player=""
while [[ $# -gt 0 ]]; do
	if [[ -n "$profile_action" ]]; then
		case "$1" in
		--world | --file | --confirm) ;;
		*) usage ;;
		esac
	fi
	case "$1" in
	--force) force=true ;;
	--world)
		[[ -z "$profile_action" || -z "$world" ]] || usage
		world="${2:-}"
		[[ "$world" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || usage
		shift
		;;
	--file)
		[[ -n "$profile_action" && -z "$file" && -n "${2:-}" && "$2" != --* ]] || usage
		file="$2"
		shift
		;;
	--confirm)
		[[ "$action" == mods-apply && -z "$confirm" ]] || usage
		confirm=--confirm
		;;
	--mod)
		mod="${2:-}"
		[[ "$mod" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || usage
		shift
		;;
	--archive)
		[[ -n "${2:-}" && "$2" != --* ]] || usage
		archive="$2"
		shift
		;;
	--edition)
		[[ -n "${2:-}" && "$2" != --* ]] || usage
		edition="$2"
		shift
		;;
	--player)
		[[ -n "${2:-}" && "$2" != --* ]] || usage
		player="$2"
		shift
		;;
	*) usage ;;
	esac
	# An option missing its value leaves nothing here to shift.
	shift || usage
done
if [[ -n "$profile_action" ]]; then
	[[ -n "$world" && "$world" != none && -n "$file" ]] || usage
	if [[ "$action" == mods-apply && -z "$confirm" ]]; then
		printf 'Run mods-preview first, then pass --confirm to mods-apply.\n' >&2
		exit 2
	fi
	script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
	validated_profile_snapshot=""
	if [[ "$action" == mods-save ]]; then
		if [[ -d "$file" ]]; then
			printf 'Choose a file for the profile. The destination is a directory.\n' >&2
			exit 1
		fi
	else
		validated_profile_snapshot="$(python3 "$script_dir/mod_profiles.py" check "$world" "$file")"
	fi
fi
# The allowlist is one list for every world, and the mods list shows them all.
case "$action" in
mods | allowlist-add | allowlist-remove) [[ -z "$world" ]] || usage ;;
esac

if [[ "$action" == restore ]]; then
	name='(keep/)?[0-9]{8}T[0-9]{6}Z\.tar\.gz'
	if [[ "$archive" =~ ^(s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/)?instances/([a-z][a-z0-9-]{0,31})/crafty/($name)$ ]]; then
		[[ "${BASH_REMATCH[1]}" != *..* ]] || usage
		if [[ "${BASH_REMATCH[2]}" != "$world" ]]; then
			printf 'An S3 key or URI requires --world matching the world in the key.\n' >&2
			exit 2
		fi
		archive="${BASH_REMATCH[3]}"
	elif [[ ! "$archive" =~ ^$name$ ]]; then
		usage
	fi
fi

# Where the chosen world's status is read; the launcher answers for its first world when none is named.
server="/server${world:+?world=$world}"

url="${LAUNCHER_URL:-}"
if [[ ! "$url" =~ ^https://[a-z0-9]+\.lambda-url\.([a-z0-9-]+)\.on\.aws/?$ ]]; then
	printf 'LAUNCHER_URL must be the launcher'\''s Function URL (https://<id>.lambda-url.<region>.on.aws/)\n' >&2
	exit 2
fi
region="${BASH_REMATCH[1]}"
url="${url%/}"

if [[ -z "${AWS_ACCESS_KEY_ID:-}" && -n "${AWS_PROFILE:-}" ]]; then
	eval "$(aws configure export-credentials --profile "$AWS_PROFILE" --format env)"
fi
if [[ -z "${AWS_ACCESS_KEY_ID:-}" || -z "${AWS_SECRET_ACCESS_KEY:-}" ]]; then
	printf 'AWS credentials are required: set AWS_PROFILE, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY\n' >&2
	exit 2
fi

credentials="$(mktemp)"
trap 'rm -f "$credentials"' EXIT
{
	printf 'user = "%s:%s"\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY"
	if [[ -n "${AWS_SESSION_TOKEN:-}" ]]; then
		printf 'header = "x-amz-security-token: %s"\n' "$AWS_SESSION_TOKEN"
	fi
} >"$credentials"

status=""
answer=""
readonly restore_minutes=60 stop_minutes=80

request() {
	local method="$1" path="$2" body="${3:-}" output
	local args=(--silent --show-error --config "$credentials" --aws-sigv4 "aws:amz:$region:lambda"
		--request "$method" --header "content-type: application/json" --write-out '\n%{http_code}')
	if [[ -n "${4:-}" ]]; then
		# --disable must come first so a local curl configuration cannot retry a write.
		args=(--disable --connect-timeout 15 --max-time "$4" "${args[@]}")
	fi
	if [[ -n "$body" && "$body" != "{}" ]]; then
		args+=(--data "$body")
	fi
	output="$(curl "${args[@]}" "$url$path")" || return $?
	status="${output##*$'\n'}"
	answer="${output%$'\n'*}"
}

# object NAME VALUE...: prints a JSON object of those names and values. An empty value is left out, and force
# and enabled are sent as booleans.
object() {
	python3 -c '
import json, sys
pairs = zip(sys.argv[1::2], sys.argv[2::2])
print(json.dumps({name: value == "true" if name in ("force", "enabled") else value for name, value in pairs if value}))' "$@"
}

# show KIND: prints the last answer for reading. worlds is a line for each world of a status, mods each
# world's mods and whether each is on, and allowlist which running worlds an allowlist change also reached.
show() {
	printf '%s' "$answer" | python3 -c '
import json, re, sys
text = sys.stdin.read()
kind, selected = sys.argv[1:]
lines = []

def kept(status, world):
    key = status.get("kept_archive")
    if (status.get("state") == "ready" and not status.get("start_pending") and isinstance(key, str)
            and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", world)
            and re.fullmatch(rf"instances/{world}/crafty/keep/[0-9]{{8}}T[0-9]{{6}}Z\.tar\.gz", key)):
        return key
    return ""

try:
    answer = json.loads(text)
    if kind == "kept":
        key = kept(answer, selected or answer["worlds"][0]["id"])
        if key:
            lines.append("kept_archive: " + key)
    elif kind in ("status", "request"):
        result = {k: answer[k] for k in ("name", "state", "last_known", "connection", "start_pending", "code") if k in answer}
        if kind == "status" and kept(answer, selected):
            result["kept_archive"] = answer["kept_archive"]
        if result:
            lines.append(json.dumps(result))
    elif kind == "worlds":
        for world in answer["worlds"]:
            address = world.get("connection", {}).get("java", {}).get("address", "")
            lines.append("{:<12} {:<12} {}".format(world["id"], world["state"], address).rstrip())
            key = kept(world, world["id"])
            if key:
                lines.append("  kept_archive: " + key)
    elif kind == "mods":
        for world in answer["worlds"]:
            lines.append("{} ({})".format(world["id"], world["name"]))
            for mod in world["mods"]:
                setting = "on" if mod["enabled"] else "off"
                usual = "" if mod["enabled"] == mod["default"] else " (usually {})".format("on" if mod["default"] else "off")
                lines.append("  {:<16} {:<3} {} {}{}".format(mod["id"], setting, mod["name"], mod["version"], usual))
    else:
        reached = ", ".join(answer["worlds"])
        lines = [text, "running worlds changed now: " + reached if reached else "no world is running; each takes the list at its start"]
except (ValueError, KeyError, TypeError, AttributeError, IndexError):
    lines = [text] if kind in ("mods", "allowlist") else []
for line in lines:
    print(line)' "$1" "$world"
}

# field NAME: prints that field of the last answer, or nothing.
field() {
	printf '%s' "$answer" | python3 -c '
import json, sys
try:
    value = json.load(sys.stdin).get(sys.argv[1], "")
except (ValueError, AttributeError):
    value = ""
if isinstance(value, bool):
    print(json.dumps(value))
else:
    print(value if isinstance(value, (str, int)) else "")' "$1"
}

start_result() {
	local deadline="$1" attempt state
	for ((attempt = 0; attempt < 6 && SECONDS < deadline; attempt++)); do
		sleep 10
		request GET "$server" || continue
		[[ "$status" == 200 ]] || continue
		state="$(field state)"
		if [[ "$state" == ready && "$(field start_pending)" != true ]]; then
			show kept
			return 0
		fi
		if [[ "$state" != ready && "$state" != unknown && "$state" != starting ]]; then
			printf 'the server ended %s, not ready\n' "${state:-unread}" >&2
			return 1
		fi
	done
	printf 'The host result is still pending. Check status for the kept archive.\n'
}

# settle WANT WAITING MINUTES: judges a 200 answer, which means the launcher changed nothing. The server is
# already WANT, or someone else's transition to it is under way and gets followed; anything else fails.
settle() {
	local state
	state="$(field state)"
	case "$state" in
	"$1")
		if [[ "$state" == ready && "$(field start_pending)" == true ]]; then
			start_result "$((SECONDS + $3 * 60))"
		else
			printf 'nothing to do: the server is already %s\n' "$state"
		fi
		;;
	"$2")
		printf 'a change to %s is already under way\n' "$1"
		follow "$2" "$1" "$3"
		;;
	*)
		printf 'nothing changed: the server is %s, not %s\n' "${state:-unread}" "$1" >&2
		return 1
		;;
	esac
}

# follow WAITING WANT MINUTES: polls GET /server until the state leaves WAITING. Reaching WANT succeeds; any
# other state, or MINUTES passing, fails. An unknown state (AWS could not be read) is waited out.
follow() {
	local waiting="$1" want="$2" deadline=$((SECONDS + $3 * 60)) state
	while :; do
		sleep 10
		request GET "$server"
		state="$(field state)"
		printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "${state:-($status)}"
		if [[ "$state" == "$want" ]]; then
			if [[ "$want" == ready && "$status" == 200 ]]; then
				if [[ "$(field start_pending)" == true ]]; then
					start_result "$deadline"
				else
					show kept
				fi
			fi
			return 0
		fi
		if [[ "$state" != "$waiting" && "$state" != unknown && "$status" == 200 ]]; then
			printf 'the server ended %s, not %s\n' "$state" "$want" >&2
			return 1
		fi
		if ((SECONDS >= deadline)); then
			printf 'gave up after %s minutes; the server is %s\n' "$3" "${state:-unread}" >&2
			return 1
		fi
	done
}

fail() {
	printf '%s\n' "$1" >&2
	exit 1
}

backup_request() {
	local remaining=$((deadline - SECONDS)) timeout="Launcher request timed out. Check world status before retrying."
	((remaining > 0)) || fail "$timeout"
	if ((remaining > 60)); then
		remaining=60
	fi
	if ! request "$1" "$2" "${3:-}" "$remaining" 2>/dev/null; then
		status=""
		answer=""
	fi
	((SECONDS < deadline)) || fail "$timeout"
}

archives() {
	backup_request GET "/server/archives?world=$world"
	[[ "$status" == 200 ]] || fail "Could not list archives. Check the world and try again later."
	printf '%s' "$answer" | python3 -c '
import datetime, json, re, sys
action, world = sys.argv[1:]
try:
    data = json.load(sys.stdin)
    rows = data["archives"]
    if data["world"] != world or not isinstance(rows, list):
        raise ValueError
    ordinary = []
    for row in rows:
        name, size = row["name"], row["size"]
        match = re.fullmatch(r"(keep/)?([0-9]{8}T[0-9]{6}Z)\.tar\.gz", name)
        if not match or type(size) is not int or size < 0:
            raise ValueError
        datetime.datetime.strptime(match[2], "%Y%m%dT%H%M%SZ")
        kept = bool(match[1])
        if row.get("kept", kept) is not kept:
            raise ValueError
        if not kept:
            ordinary.append(name)
except (KeyError, TypeError, ValueError, RecursionError):
    sys.exit("Invalid archive list for this world. Check the Launcher.")
if action == "drill":
    if not ordinary:
        sys.exit("No ordinary archive to restore. Check the backups for this world.")
    print(max(ordinary))
elif not rows:
    print("No archives found.")
else:
    for row in rows:
        print(row["name"], row["size"], "bytes")' "$action" "$world"
}

drill_state() {
	printf '%s' "$answer" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
    state = data["state"]
    pending = data.get("start_pending", False)
    if (state in ("stopped", "starting", "ready", "stopping", "unknown", "failed", "maintenance")
            and type(pending) is bool and (not pending or state == "ready")
            and "worlds" not in data and "code" not in data
            and data.get("world", sys.argv[1]) == sys.argv[1]):
        print("host_result_pending" if pending else state)
except (KeyError, TypeError, ValueError, RecursionError):
    pass' "$world"
}

drill_wait() {
	local waiting="$1" want="$2" state
	while :; do
		sleep 10
		backup_request GET "$server"
		case "$status" in
		200) ;;
		"" | 408 | 429 | 5??) continue ;;
		*) fail "Could not check whether the world reached $want. Check its status before trying again." ;;
		esac
		state="$(drill_state)"
		case "$state" in
		"$want") return 0 ;;
		"$waiting" | unknown) continue ;;
		host_result_pending)
			[[ "$want" == ready ]] || fail "The world is starting again. Check its status."
			;;
		ready) fail "The world is still ready. Someone may have joined. Check status and stop it only when empty." ;;
		*) fail "Expected $want but the world is ${state:-unconfirmed}. Check its status and the Launcher logs." ;;
		esac
	done
}

check_archive_error() {
	case "$status:$1" in
	404:archive_not_found) fail 'The archive was not found for this world. Check the world and archive name.' ;;
	409:archive_incomplete) fail 'The archive is missing its checksum. Choose another archive.' ;;
	502:archives_unconfirmed) fail 'The launcher could not check the archive in S3. Try again later.' ;;
	esac
}

release() {
	local body code
	body="$(object world "$world" archive "$archive")" || fail "Could not prepare the release request."
	backup_request POST /server/archives/release "$body"
	if [[ "$status" == 200 ]] && printf '%s' "$answer" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
    confirmed = data["world"] == sys.argv[1] and data["released"] == sys.argv[2] and "code" not in data
except (KeyError, TypeError, ValueError, RecursionError):
    confirmed = False
sys.exit(0 if confirmed else 1)' "$world" "$archive"; then
		printf 'Released: %s\n' "$archive"
		return 0
	fi
	code="$(field code)"
	check_archive_error "$code"
	case "$status:$code" in
	400:bad_request) fail "Release refused. Enter a kept archive name, such as keep/20261016T031500Z.tar.gz." ;;
	409:unknown_world) fail "Release refused. The launcher does not know this world." ;;
	409:no_newer_archive) fail "Release refused. The world needs a newer ordinary archive first. The next normal stop makes one." ;;
	409:restore_in_progress) fail "Release refused. This archive is being restored. Try again when the restore ends." ;;
	*) fail "The release was not confirmed. Repeat the same release with the same world and archive." ;;
	esac
}

drill() {
	local started ready stopped body state code overall=$deadline
	backup_request GET "$server"
	[[ "$status" == 200 ]] || fail "Could not confirm a stopped world. Check its status."
	state="$(drill_state)"
	[[ "$state" == stopped ]] || fail "The world must be stopped for a drill. Current state is ${state:-unconfirmed}."
	archive="$(archives)"
	printf 'Archive: %s\n' "$archive"
	body="$(object world "$world" archive "$archive")" || fail "Could not prepare the restore request."
	started=$SECONDS
	local restore_end=$((started + restore_minutes * 60))
	deadline=$((restore_end < overall ? restore_end : overall))
	backup_request POST /server/restore "$body"
	if [[ "$status" != 202 || "$(drill_state)" != starting ]]; then
		code="$(field code)"
		check_archive_error "$code"
		[[ "$status:$code" != 409:not_stopped ]] || fail "Restore refused. The world is no longer stopped."
		fail "Restore refused or unconfirmed. Check world status and archives."
	fi
	drill_wait starting ready
	ready=$SECONDS
	local stop_end=$((ready + stop_minutes * 60))
	deadline=$((stop_end < overall ? stop_end : overall))
	printf 'Restore to ready: %d seconds\n' "$((ready - started))"

	body="$(object world "$world")" || fail "Could not prepare the stop request. Check world status."
	backup_request POST /server/stop "$body"
	case "$status:$(drill_state)" in
	202:stopping | 200:stopping) drill_wait stopping stopped ;;
	200:stopped) ;;
	409:*)
		case "$(field code)" in
		players_online) fail "Stop refused (players_online). Wait for everyone to leave before stopping." ;;
		players_unknown) fail "Stop refused (players_unknown). Confirm the game is empty before stopping." ;;
		*) fail "Stop refused. Check world status." ;;
		esac
		;;
	*) fail "Stop unconfirmed. Check world status." ;;
	esac
	stopped=$SECONDS
	printf 'Ready to stopped: %d seconds\nTotal: %d seconds\n' "$((stopped - ready))" "$((stopped - started))"
}

case "$action" in
mods-save | mods-preview | mods-apply)
	python3 "$script_dir/mod_profiles.py" "$action" "$world" "$file" "$credentials" "$region" "$confirm" <<<"$validated_profile_snapshot"
	;;
archives | drill | release)
	readonly workflow_minutes=90 setup_and_reporting_minutes=5
	deadline=$((SECONDS + (workflow_minutes - setup_and_reporting_minutes) * 60))
	if [[ "$action" != release ]]; then
		printf 'World: %s\n' "$world"
	fi
	"$action"
	;;
status)
	request GET "$server"
	if [[ -z "$world" && "$status" == 200 ]]; then
		show worlds
	else
		show status
	fi
	if [[ "$status" != 200 ]]; then
		printf 'the launcher answered %s\n' "$status" >&2
		exit 1
	fi
	;;
start)
	request POST /server/start "$(object world "$world")"
	show request
	case "$status" in
	202) follow starting ready 20 ;;
	200) settle ready starting 20 ;;
	*)
		printf 'the launcher answered %s\n' "$status" >&2
		exit 1
		;;
	esac
	;;
stop)
	request POST /server/stop "$(object world "$world" force "$force")"
	printf '%s\n' "$answer"
	case "$status" in
	202) follow stopping stopped "$stop_minutes" ;;
	200) settle stopped stopping "$stop_minutes" ;;
	409)
		printf 'the stop was refused: %s\n' "$(field code)" >&2
		exit 1
		;;
	*)
		printf 'the launcher answered %s\n' "$status" >&2
		exit 1
		;;
	esac
	;;
restore)
	request POST /server/restore "$(object world "$world" archive "$archive")"
	show request
	if [[ "$status" == 202 ]]; then
		follow starting ready "$restore_minutes"
	else
		code="$(field code)"
		check_archive_error "$code"
		case "$status:$code" in
		409:*)
			state="$(field state)"
			printf 'the restore was refused: %s; the server is %s\n' "$code" "${state:-unread}" >&2
			;;
		*) printf 'the launcher answered %s\n' "$status" >&2 ;;
		esac
		exit 1
	fi
	;;
allowlist-add | allowlist-remove)
	if [[ -z "$edition" || -z "$player" ]]; then
		usage
	fi
	body="$(python3 -c 'import json, sys; print(json.dumps({"operation": sys.argv[1], "edition": sys.argv[2], "name": sys.argv[3]}))' \
		"${action#allowlist-}" "$edition" "$player")"
	request POST /server/allowlist "$body"
	show allowlist
	[[ "$status" == 200 ]]
	;;
mods)
	request GET /mods
	show mods
	[[ "$status" == 200 ]]
	;;
mod-on | mod-off)
	if [[ -z "$world" || -z "$mod" ]]; then
		usage
	fi
	enabled=false
	if [[ "$action" == mod-on ]]; then
		enabled=true
	fi
	request POST /mods "$(object world "$world" mod "$mod" enabled "$enabled")"
	show mods
	if [[ "$status" != 200 ]]; then
		printf 'the launcher answered %s\n' "$status" >&2
		exit 1
	fi
	printf '%s is %s for %s from its next start\n' "$mod" "${action#mod-}" "$world"
	;;
*)
	usage
	;;
esac
