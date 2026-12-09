#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The whole check in ONE container, for a Zephyrex Forgejo runner (rootless podman, a fresh container per job, no
# service containers or container DNS). Runs as root inside the official ERPNext image the workflow pins:
#   1. lint: ruff format and ruff check (pyproject.toml's settings), and every recorded Square exchange validated
#      against Square's OpenAPI document (tools.validate_fixtures);
#   2. bench: MariaDB and Redis inside the container, frappe and erpnext at prod-frappe's commits (NetBox SI 188's
#      instance extensions), payments at prod's commit, this checkout installed on a fresh site, and the app's
#      tests run with JUnit output.
# Exits non-zero unless tests ran and every `def test_…` in the tree is in the JUnit report.
#
# usage (in the job container, from the checkout): bash tools/ci.sh
{
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP=payment_square
BENCH_DIR=/home/frappe/frappe-bench
SITE=square.test
DB_ROOT_PASSWORD=ci-root
JUNIT="$BENCH_DIR/sites/$APP-junit.xml"
LOG="$BENCH_DIR/$APP-tests.log"
RUFF_VERSION=0.17.4
DB_WAIT_SECONDS=60

# prod-frappe's pins, read from NetBox SI 188's instance extensions (frappe ext 269, erpnext ext 270, payments
# ext 272) on 2026-12-08. Move these with prod: a bench green on other commits is not deploy proof.
FRAPPE_REF=5cd95b920cbf849abe4064a8f83b882d2f9f4ff2   # v16.62.2
FRAPPE_VERSION=16.62.2
ERPNEXT_REF=76df2a3f07707d8741862b28f2dfa18078763580  # v16.62.0
ERPNEXT_VERSION=16.62.0
PAYMENTS_REF=cca07d9f9392e2ea0e521c5975151db9e4b6c321

as_frappe() { su frappe -s /bin/bash -c "cd $BENCH_DIR && $*"; }

# The image's copy of an app, if it isn't the release prod runs, is replaced wholesale (never copied over: files
# only the newer release has would stay behind and be imported).
pin_app() {
	local name="$1" ref="$2" version="$3" have
	have="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$BENCH_DIR/apps/$name/$name/__init__.py")"
	if [ "$have" = "$version" ]; then
		echo "$name $have (the image's, prod's release)"
		return
	fi
	echo "$name $have in the image; replacing with $version ($ref)"
	rm -rf "$BENCH_DIR/apps/$name"
	git init --quiet "$BENCH_DIR/apps/$name"
	git -C "$BENCH_DIR/apps/$name" fetch --quiet --depth 1 "https://github.com/frappe/$name" "$ref"
	git -C "$BENCH_DIR/apps/$name" checkout --quiet FETCH_HEAD
}

echo "== lint $(date -u +%T)"
python3 -m venv /tmp/lint
/tmp/lint/bin/pip install --quiet "ruff==$RUFF_VERSION"
(cd "$ROOT" && /tmp/lint/bin/ruff format --check . && /tmp/lint/bin/ruff check .)
# Not -I: since Python 3.11 it implies -P, which leaves the checkout off sys.path, so tools.* would not import.
(cd "$ROOT" && python3 -m tools.validate_fixtures)

echo "== services $(date -u +%T)"
# The runners have no IPv6 egress, and Debian's mirrors answer AAAA first.
echo 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99force-ipv4
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends mariadb-server redis-server >/dev/null
mkdir -p /run/mysqld && chown mysql:mysql /run/mysqld
cat > /etc/mysql/conf.d/frappe.cnf <<'CNF'
[mysqld]
character-set-server = utf8mb4
collation-server = utf8mb4_unicode_ci
skip-character-set-client-handshake
CNF
mysqld_safe >/dev/null 2>&1 &
redis-server --daemonize yes >/dev/null
# mariadb-admin retries the connection itself until the server answers.
mariadb-admin --wait="$DB_WAIT_SECONDS" --connect-timeout=2 --silent ping
mariadb -e "ALTER USER 'root'@'localhost' IDENTIFIED VIA mysql_native_password USING PASSWORD('$DB_ROOT_PASSWORD') OR unix_socket; FLUSH PRIVILEGES;"

echo "== apps $(date -u +%T)"
pin_app frappe "$FRAPPE_REF" "$FRAPPE_VERSION"
pin_app erpnext "$ERPNEXT_REF" "$ERPNEXT_VERSION"
git clone --quiet https://github.com/frappe/payments "$BENCH_DIR/apps/payments"
git -C "$BENCH_DIR/apps/payments" checkout --quiet "$PAYMENTS_REF"
mkdir -p "$BENCH_DIR/apps/$APP"
tar -C "$ROOT" --exclude=.git --exclude=.cache -cf - . | tar -C "$BENCH_DIR/apps/$APP" -xf -
# The frappe user's group is named differently across ERPNext images; use its ids.
chown -R "$(id -u frappe):$(id -g frappe)" "$BENCH_DIR/apps"
as_frappe "env/bin/pip install --quiet -e apps/frappe -e apps/erpnext -e apps/payments"
as_frappe "env/bin/pip install --quiet --no-deps -e apps/$APP"
as_frappe "env/bin/pip install --quiet unittest-xml-reporting==3.2.0"
printf '%s\n' frappe erpnext payments "$APP" > "$BENCH_DIR/sites/apps.txt"
as_frappe "bench set-config -g db_host 127.0.0.1 && bench set-config -gp db_port 3306"
for key in redis_cache redis_queue redis_socketio; do
	as_frappe "bench set-config -g $key redis://127.0.0.1:6379"
done
# The image keeps its built assets beside sites/ (a volume); email rendering reads sites/assets/assets.json.
as_frappe "ln -sfn $BENCH_DIR/assets sites/assets"

echo "== new-site $(date -u +%T)"
as_frappe "bench new-site $SITE --db-root-password $DB_ROOT_PASSWORD --admin-password ci-admin --mariadb-user-host-login-scope=localhost --install-app erpnext --install-app payments --install-app $APP >/dev/null"
as_frappe "bench --site $SITE set-config allow_tests true"

echo "== run-tests $APP $(date -u +%T)"
set +e
as_frappe "bench --site $SITE run-tests --app $APP --junit-xml-output $JUNIT" 2>&1 | tee "$LOG"
rc=${PIPESTATUS[0]}
set -e
# A run that discovered nothing exits 0 too: it only counts if tests ran, and every test defined in the tree ran.
grep -Eq "^Ran [1-9][0-9]* " "$LOG" || { echo "NO_TESTS_RAN"; rc=3; }
mapfile -t DEFINED_TESTS < <(grep -rhoP '^\s*def \Ktest_\w+' --include='test_*.py' "$ROOT/$APP" | sort -u)
for test in "${DEFINED_TESTS[@]}"; do
	grep -q "name=\"$test\"" "$JUNIT" 2>/dev/null || { echo "TEST_NOT_RUN $test"; rc=4; }
done
echo "== RESULT rc=$rc tests_defined=${#DEFINED_TESTS[@]} $(date -u +%T)"
exit "$rc"
}
