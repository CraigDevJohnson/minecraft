#!/usr/bin/env bash
set -euo pipefail

root_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
tools_dir="$root_dir/.tools/bin"
mode="${1:-check}"

require_tool() {
	if [[ ! -x "$tools_dir/$1" ]]; then
		printf 'missing project tool: %s (run python3 scripts/bootstrap_tools.py)\n' "$1" >&2
		exit 1
	fi
}

validate_infra() {
	python3 "$root_dir/scripts/validate_infra.py"
}

check_go() {
	if ! command -v go >/dev/null 2>&1; then
		printf 'missing Go toolchain for lambda/ (see docs/development.md)\n' >&2
		exit 1
	fi
	local module toolchain unformatted
	for module in idlestop launcher; do
		unformatted="$(cd "$root_dir/lambda/$module" && gofmt -l .)"
		if [[ -n "$unformatted" ]]; then
			printf 'gofmt needed:\n%s\n' "$unformatted" >&2
			exit 1
		fi
		# GitHub and the Deploy use the Go that go.mod pins. A newer one packs the Launcher's host command smaller, so
		# the size test would pass here for a command that is too long there.
		toolchain="$(sed -n 's/^toolchain \(go[0-9.]*\).*$/\1/p' "$root_dir/lambda/$module/go.mod")"
		(cd "$root_dir/lambda/$module" && export GOTOOLCHAIN="${toolchain:?lambda/$module/go.mod has no toolchain directive}" && go vet ./... && go test -race -count=1 ./...)
	done
}

require_tool tofu
python3 -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11 or newer is required"'

case "$mode" in
check)
	require_tool gitleaks
	require_tool shellcheck
	require_tool shfmt
	"$tools_dir/gitleaks" dir --redact --verbose --no-banner "$root_dir"
	for script in "$root_dir"/scripts/*.sh "$root_dir"/scripts/*.sh.tftpl; do
		[[ -f "$script" ]] || continue
		bash -n "$script"
		"$tools_dir/shellcheck" "$script"
		"$tools_dir/shfmt" -d "$script"
	done
	"$tools_dir/tofu" -chdir="$root_dir/infra" fmt -check -diff -recursive
	python3 -m compileall -q "$root_dir/scripts" "$root_dir/tests"
	python3 -m unittest discover -s "$root_dir/tests" -p 'test_*.py'
	check_go
	validate_infra
	;;
infra:validate)
	validate_infra
	;;
*)
	printf 'usage: %s [check|infra:validate]\n' "$0" >&2
	exit 2
	;;
esac
