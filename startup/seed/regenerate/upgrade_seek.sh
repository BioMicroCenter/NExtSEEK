#!/usr/bin/env bash
# Bring the committed SEEK seed to a newer SEEK release.
#
#   startup/seed/regenerate/upgrade_seek.sh OUT.sql.gz 1.16 1.17 1.18
#
# Install loads the seed into an empty database and starts the SEEK image docker-compose.yml names; nothing in
# between migrates it. So a SEEK bump needs this in the same change, or a fresh install answers 500 on SEEK's home
# page (startup/tests/test_seed_seek_schema.py fails until then). Name every minor release after the seed's, in
# order: SEEK's `seek:upgrade` only carries the data steps from the release before it.
#
# Reads the committed seed and nothing else, in a throwaway MySQL on its own internal network, so nothing from any
# box can reach the result. SEED=<file> reads another dump.
set -euo pipefail

OUT="${1:?usage: upgrade_seek.sh OUT.sql.gz VERSION...}"; shift
(( $# )) || { echo "name the SEEK releases to step through, e.g. 1.16 1.17 1.18" >&2; exit 2; }
SEED="${SEED:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/seek_production.sql.gz}"
P="${SEED_PREFIX:-seedrefresh}-seek"
PW="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
TMP="$OUT.tmp.$$"

cleanup() { docker rm -fv "$P-db" >/dev/null 2>&1 || true; docker network rm "$P" >/dev/null 2>&1 || true; rm -f "$TMP"; }
trap cleanup EXIT
cleanup

in_db() { docker exec -i -e MYSQL_PWD="$PW" "$P-db" "$@"; }
sql() { in_db mysql -uroot -N seek_production -e "$1"; }
counts() {
  local t
  for t in $(sql "SELECT table_name FROM information_schema.tables WHERE table_schema='seek_production' ORDER BY 1"); do
    echo "$t $(sql "SELECT COUNT(*) FROM \`$t\`")"
  done
}

docker network create --internal "$P" >/dev/null
docker run -d --name "$P-db" --network "$P" -e MYSQL_ROOT_PASSWORD="$PW" -e MYSQL_DATABASE=seek_production \
  -e MYSQL_USER=seek -e MYSQL_PASSWORD="$PW" mysql:8.0 \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci --log-error-verbosity=1 >/dev/null
# Over TCP: the entrypoint's setup server answers on the socket before the real one is up.
for _ in $(seq 1 90); do in_db mysql -uroot -h127.0.0.1 -e 'SELECT 1' >/dev/null 2>&1 && break; sleep 2; done

echo "loading $SEED"
gunzip -c "$SEED" | in_db mysql -uroot seek_production
BEFORE="$(counts)"
LAST_PROJECT="$(sql 'SELECT COALESCE(MAX(id), 0) FROM projects')"
# SEEK's 1.16 step looks samples up by policy once per sample type, a full scan each without this.
sql 'ALTER TABLE samples ADD INDEX seed_up_policy (policy_id), ADD INDEX seed_up_type (sample_type_id)'

for v in "$@"; do
  echo "== SEEK $v"
  docker run --rm --network "$P" -e RAILS_ENV=production -e NO_ENTRYPOINT_WORKERS=1 -e MYSQL_HOST="$P-db" \
    -e MYSQL_DATABASE=seek_production -e MYSQL_USER=seek -e MYSQL_PASSWORD="$PW" -e MYSQL_ROOT_PASSWORD="$PW" \
    "fairdom/seek:$v" bash -c 'docker/upgrade.sh && bundle exec rake db:abort_if_pending_migrations'
done

sql 'ALTER TABLE samples DROP INDEX seed_up_policy, DROP INDEX seed_up_type'
# SEEK 1.18's upgrade adds an empty "Default Project" even to a site that has projects.
sql "DELETE FROM rdf_generation_queues WHERE item_type='Project'
       AND item_id IN (SELECT id FROM projects WHERE title='Default Project' AND id > $LAST_PROJECT);
     DELETE FROM projects WHERE title='Default Project' AND id > $LAST_PROJECT"
# A public seed carries no login token (SEC-H07) and nobody's address on its demo account.
sql "UPDATE users SET remember_token=NULL, remember_token_expires_at=NULL, activation_code=NULL,
       reset_password_code=NULL, reset_password_code_until=NULL;
     UPDATE people SET email='demo@example.com' WHERE id = (SELECT person_id FROM users WHERE login='demo')"
# The upgrade queues a search reindex per step. The seed ships no queued work.
sql 'DELETE FROM delayed_jobs'

echo "== tables whose row count changed (- seed, + upgraded)"
diff <(echo "$BEFORE") <(counts) | sed -n 's/^</-/p; s/^>/+/p' || true

# As dump_mysql.sh: `settings` apart, without the per-instance site_base_host.
args=(-uroot --single-transaction --quick --default-character-set=utf8mb4 --column-statistics=0)
{
  in_db mysqldump "${args[@]}" --routines --triggers --ignore-table=seek_production.settings seek_production
  in_db mysqldump "${args[@]}" --where="var <> 'site_base_host'" seek_production settings
} | gzip -9n > "$TMP"
mv "$TMP" "$OUT"
echo "wrote $OUT, schema $(sql 'SELECT MAX(version) FROM schema_migrations')"
