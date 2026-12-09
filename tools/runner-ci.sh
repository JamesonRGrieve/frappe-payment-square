#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Runs tools/ci.sh, the same gate the Forgejo workflow runs, in a throwaway podman container on a build runner,
# for iterating under a Chief of Staff GO (Zephyrex SOP → Build Runner Budget). Launch it inside the granted scope:
#
#   PORT_BASE=<first granted port> systemd-run --user --scope -p MemoryMax=<cap> -p MemorySwapMax=0 nice -n 19 ionice -c3 \
#     taskset -a -c "$(/var/cache/runner/bin/lane-cores <lane>)" bash tools/runner-ci.sh <result dir>
#
# Never pass --unit: the start check accepts only a run-*.scope. The checkout is mounted read-only and the job
# works in the container's own /tmp (Bench Gotchas: a container must not run in a read-only mount). The podman root
# store is kept between jobs on the runner's local /var/tmp (PODMAN_STORE, default /var/tmp/moneris-podman), so the
# image is fetched once per runner (Chief of Staff, 2026-12-09); each job removes only its own container and job
# dir. --cgroups=disabled keeps the container inside this job's scope, and the start check stops the job if the
# container's processes are anywhere else.
main() {
	set -uo pipefail
	local root result job podman_root run_root name image status
	root="${APP_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
	result="${1:?usage: PORT_BASE=<first granted port> $0 <result dir>}"
	local port_base="${PORT_BASE:?PORT_BASE is the first port of the granted block}"
	job="square-ci-$$"
	local store="${PODMAN_STORE:-/var/tmp/moneris-podman}"
	podman_root="$store/storage"
	run_root="$store/run"
	name="$job-bench"
	image="$(sed -n 's/^ *image: *//p' "$root/.forgejo/workflows/ci.yml")"
	mkdir -p "$result" "$podman_root" "$run_root" "$store/libpod-tmp" "/var/tmp/$job"
	# The store's libpod database remembers the paths it was created with, so every call passes the same ones.
	p() { podman --root "$podman_root" --runroot "$run_root" --tmpdir "$store/libpod-tmp" --cgroup-manager=cgroupfs --events-backend=file "$@"; }
	# The trap runs after main returns, when its locals are gone (under set -u it would stop at the first one and
	# leave the container running), so the values are written into it now.
	local quoted
	printf -v quoted 'podman --root %q --runroot %q --tmpdir %q --cgroup-manager=cgroupfs --events-backend=file rm -f -t 5 %q >/dev/null 2>&1; rm -rf %q' \
		"$podman_root" "$run_root" "$store/libpod-tmp" "$name" "/var/tmp/$job"
	trap "$quoted" EXIT

	local port
	for port in "$port_base" "$((port_base + 1))"; do
		if ss -ltnH "sport = :$port" | grep -q .; then
			echo "port $port is already in use" | tee "$result/summary.txt"
			return 1
		fi
	done

	local scope
	scope="$(cut -d: -f3 /proc/self/cgroup)"
	case "$scope" in
	*/run-*.scope) ;;
	*)
		echo "job is not in a run-*.scope: $scope" | tee "$result/summary.txt"
		return 1
		;;
	esac

	echo "image: $image" | tee "$result/summary.txt"
	if p image exists "$image"; then
		echo "image: already in $store" | tee -a "$result/summary.txt"
	else
		TMPDIR="/var/tmp/$job" p pull --quiet "$image" >/dev/null || { echo "pull: FAIL" | tee -a "$result/summary.txt"; return 1; }
	fi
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
main "$@"
