#!/usr/bin/env bash
# Looks for known vulnerabilities that each Lambda's code can reach, using the Go version its go.mod pins.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

version=1.11.0 # govulncheck
result=0

for module in lambda/launcher lambda/idlestop; do
	toolchain="$(sed -n 's/^toolchain \(go[0-9.]*\).*$/\1/p' "$module/go.mod")"
	if [[ -z "$toolchain" ]]; then
		printf '%s/go.mod has no toolchain directive\n' "$module" >&2
		result=1
		continue
	fi
	printf '== %s, %s from go.mod\n' "$module" "$toolchain"
	(
		export GOTOOLCHAIN="$toolchain"
		cd "$module" && go version && go run "golang.org/x/vuln/cmd/govulncheck@v$version" ./...
	) || result=1
done

if [[ "$result" != 0 ]]; then
	printf '== Newest patch of each pinned Go line\n'
	python3 scripts/check_upstream.py --go-only || true
fi
exit "$result"
