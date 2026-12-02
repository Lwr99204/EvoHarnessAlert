#!/usr/bin/env bash
# 从 backups/ 里的 .sql.gz 恢复到一个库（默认恢复到临时库做演练，不动现网库）。
# 用法：
#   bash scripts/restore_mysql.sh                    # 取最新备份，恢复到 evoharness_alert_restore
#   bash scripts/restore_mysql.sh <dump.sql.gz> <库名>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

FILE="${1:-$(ls -1t backups/evoharness_alert-*.sql.gz 2>/dev/null | head -1)}"
TARGET_DB="${2:-evoharness_alert_restore}"

if [ -z "${FILE}" ] || [ ! -s "${FILE}" ]; then
  echo "[restore] ERROR: dump file not found (run scripts/backup_mysql.sh first)" >&2
  exit 1
fi

echo "[restore] ${FILE} -> database ${TARGET_DB}"
docker compose exec -T mysql sh -c \
  "mysql -uroot -proot -e 'DROP DATABASE IF EXISTS \`${TARGET_DB}\`; CREATE DATABASE \`${TARGET_DB}\` DEFAULT CHARACTER SET utf8mb4;'"
# 压缩包在容器内解压后直接灌入，宿主机不需要 gzip/gunzip
cat "${FILE}" | docker compose exec -T mysql sh -c "gunzip -c | mysql -uroot -proot '${TARGET_DB}'"

for table in alert_events incidents agent_run_traces; do
  count="$(docker compose exec -T mysql mysql -uroot -proot -N -B -e "SELECT COUNT(*) FROM ${TARGET_DB}.${table};" 2>/dev/null)"
  echo "[restore] ${table}: ${count} rows"
done
echo "[restore] OK（演练完可 DROP DATABASE ${TARGET_DB}）"
