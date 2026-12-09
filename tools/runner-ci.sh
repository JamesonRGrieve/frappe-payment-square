#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Runs tools/ci.sh, the same gate the Forgejo workflow runs, in a throwaway podman container on a build runner,
# for iterating under a Chief of Staff GO (Zephyrex SOP → Build Runner Budget). Launch it inside the granted scope:
#
#   PORT_BASE=<first granted port> systemd-run --user --scope -p MemoryMax=<cap> -p MemorySwapMax=0 nice -n 19 ionice -c3 \
#     taskset -a -c "$(/var/cache/runner/bin/lane-cores <lane>)" bash tools/runner-ci.sh <granted sha> <result dir>
#
# Never pass --unit: the start check accepts only a run-*.scope. The job tests the granted commit, never the working
# tree: before anything else it exports that commit's tracked files from the checkout's object store (a temporary
# index, so .gitattributes export-ignore can't drop files the way git archive would), and refuses to start if the SHA
# isn't a full commit id the checkout has. Edits to the checkout after launch change nothing. The export is mounted
# read-only and the job works in the container's own /tmp (Bench Gotchas: a container must not run in a read-only
# mount). The podman root and runroot are per job on local /var/tmp. --cgroups=disabled keeps the container inside
# this job's scope, and the start check stops the job if the container's processes are anywhere else.
main() {
	set -uo pipefail
	local checkout sha root result job podman_root run_root name image status
	checkout="${APP_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
	sha="${1:?usage: PORT_BASE=<first granted port> $0 <granted sha> <result dir>}"
	result="${2:?usage: PORT_BASE=<first granted port> $0 <granted sha> <result dir>}"
	local port_base="${PORT_BASE:?PORT_BASE is the first port of the granted block}"
	job="square-ci-$$"
	root="/var/tmp/$job/src"
	podman_root="/var/tmp/$job/root"
	run_root="/var/tmp/$job/run"
	name="$job-bench"
	mkdir -p "$result" "$root" "$podman_root" "$run_root"
	p() { podman --root "$podman_root" --runroot "$run_root" "$@"; }
	# The trap runs after main returns, when its locals are gone (under set -u it would stop at the first one and
	# leave the container running), so the values are written into it now.
	local quoted
	printf -v quoted 'podman --root %q --runroot %q rm -f -t 5 %q >/dev/null 2>&1; ' "$podman_root" "$run_root" "$name"
	printf -v quoted '%spodman --root %q --runroot %q system reset --force >/dev/null 2>&1; rm -rf %q' \
		"$quoted" "$podman_root" "$run_root" "/var/tmp/$job"
	trap "$quoted" EXIT

	if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]] || [[ "$(git -C "$checkout" rev-parse --verify --quiet "$sha^{commit}")" != "$sha" ]]; then
		echo "export: $sha is not a full commit id in $checkout" | tee "$result/summary.txt"
		return 1
	fi
	GIT_INDEX_FILE="/var/tmp/$job/index" git -C "$checkout" read-tree "$sha" &&
		GIT_INDEX_FILE="/var/tmp/$job/index" git -C "$checkout" checkout-index --all --prefix="$root/" || {
		echo "export: FAIL" | tee "$result/summary.txt"
		return 1
	}
	echo "export: $sha" | tee "$result/summary.txt"
	image="$(sed -n 's/^ *image: *//p' "$root/.forgejo/workflows/ci.yml")"

	local port
	for port in "$port_base" "$((port_base + 1))"; do
		if ss -ltnH "sport = :$port" | grep -q .; then
			echo "port $port is already in use" | tee -a "$result/summary.txt"
			return 1
		fi
	done

	local scope
	scope="$(cut -d: -f3 /proc/self/cgroup)"
	case "$scope" in
	*/run-*.scope) ;;
	*)
		echo "job is not in a run-*.scope: $scope" | tee -a "$result/summary.txt"
		return 1
		;;
	esac

	echo "image: $image" | tee -a "$result/summary.txt"
	p pull --quiet "$image" >/dev/null || { echo "pull: FAIL" | tee -a "$result/summary.txt"; return 1; }
	p run -d --cgroups=disabled --name "$name" --network=host --user 0 -w /tmp \
		-v "$root:/src:ro" --entrypoint sleep "$image" infinity >/dev/null || return 1

	# Start check (Build Runner Budget → Rootless Podman): the container's processes are in this job's scope.
	local pid container_cgroup
	pid="$(p inspect -f '{{.State.Pid}}' "$name")"
	container_cgroup="$(cut -d: -f3 "/proc/$pid/cgroup")"
	case "$container_cgroup" in
	"$scope" | "$scope"/*) echo "start check: container in $container_cgroup" | tee -a "$result/summary.txt" ;;
	*)
		echo "start check: FAIL, container in $container_cgroup, not $scope" | tee -a "$result/summary.txt"
		return 1
		;;
	esac

	# ci.sh reads the checkout from its own path, so it runs from a writable copy inside the container.
	p exec -e DB_PORT="$port_base" -e REDIS_PORT="$((port_base + 1))" "$name" \
		bash -c "cp -a /src /tmp/checkout && bash /tmp/checkout/tools/ci.sh" >"$result/ci.log" 2>&1
	status=$?
	grep -E "^(== |Ran |OK|FAILED|TOTAL|[A-Z_]+_[A-Z_]+|square doctypes|after uninstall|TEST_NOT_RUN)" "$result/ci.log" \
		>>"$result/summary.txt"
	echo "ci.sh rc=$status" | tee -a "$result/summary.txt"
	echo "memory peak: $(cat "/sys/fs/cgroup$scope/memory.peak")" | tee -a "$result/summary.txt"
	return "$status"
}
# One line, so bash has read all of it before main runs and never reads this file again: the checkout is on an NFS
# mount on the runners, and a file replaced during the run makes that read fail with "Stale file handle", which ends
# the job before its EXIT trap runs.
main "$@"; exit "$?"
