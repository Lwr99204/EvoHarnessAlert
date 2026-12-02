#!/usr/bin/env bash
# 备份 docker compose 里的 MySQL 到 backups/，默认保留最近 7 份。
# 用法：bash scripts/backup_mysql.sh [保留份数]
# 说明：压缩在 mysql 容器内完成（宿主机不要求装 gzip，Windows MSYS 也能跑）。
set -euo pipefail

KEEP="${1:-7}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p backups

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="backups/evoharness_alert-${STAMP}.sql.gz"

echo "[backup] dumping database to ${OUT}"
docker compose exec -T mysql sh -c \
  'mysqldump --single-transaction --quick --routines --triggers -uroot -proot evoharness_alert 2>/dev/null | gzip -9' \
  > "${OUT}"

if [ ! -s "${OUT}" ]; then
  echo "[backup] ERROR: dump is empty" >&2
  rm -f "${OUT}"
  exit 1
fi

SIZE="$(wc -c < "${OUT}" | awk '{printf "%.1f KB", $1/1024}')"
echo "[backup] done: ${OUT} (${SIZE})"

# 只保留最近 KEEP 份，避免磁盘被备份撑满
ls -1t backups/evoharness_alert-*.sql.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do
  echo "[backup] pruning ${old}"
  rm -f "${old}"
done

echo "[backup] current backups:"
ls -1t backups/evoharness_alert-*.sql.gz | head -n "${KEEP}" | sed 's/^/  /'
