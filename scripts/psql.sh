#!/usr/bin/env bash
# 在 mini 上执行 SQL。开发机不装 PostgreSQL，psql 经 ssh 调用 mini 本机的客户端。
# 连接串取自项目根目录的 .env；密码经 ssh 标准输入传递，不出现在任何进程的命令行参数里。
#
# 用法：
#   scripts/psql.sh dw_owner -f db/dw/01_schema.sql
#   scripts/psql.sh dw_ro    -c 'select count(*) from af_fct_loan_snapshot;'
#   scripts/psql.sh app      -c '\dt'
#   scripts/psql.sh admin    -f db/bootstrap/01_roles_and_databases.sql   # 超级用户，仅限初始化
#   echo "ALTER ROLE ..." | scripts/psql.sh admin                          # SQL 从标准输入读
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a
# shellcheck disable=SC1091
source "$ROOT/.env"
set +a

SSH_CONFIG="${ASKDATA_MINI_SSH_CONFIG:?.env 缺少 ASKDATA_MINI_SSH_CONFIG}"
SSH_HOST="${ASKDATA_MINI_SSH_HOST:?.env 缺少 ASKDATA_MINI_SSH_HOST}"
REMOTE_PSQL=/opt/homebrew/bin/psql
SUPERUSER=zhoushaolin

role="${1:?用法: scripts/psql.sh <dw_owner|dw_ro|app|admin|admin_dw|admin_app> [psql 参数...]}"
shift

# -f 指向本地文件时先传到 mini，再在远端按远端路径执行
args=()
while [ $# -gt 0 ]; do
  if [ "$1" = "-f" ] && [ -f "${2:-}" ]; then
    remote="/tmp/askdata_$(basename "$2")"
    scp -q -F "$SSH_CONFIG" "$2" "$SSH_HOST:$remote"
    args+=(-f "$remote")
    shift 2
  else
    args+=("$1")
    shift
  fi
done
# macOS 自带 bash 3.2 在 set -u 下展开空数组会报错，用 ${arr[@]+...} 形式规避
quoted_args=""
if [ "${#args[@]}" -gt 0 ]; then
  quoted_args="$(printf '%q ' "${args[@]}")"
fi

# 超级用户走 mini 本机的本地连接，不需要密码
case "$role" in
  admin)     db=postgres ;;
  admin_dw)  db=askdata_dw ;;
  admin_app) db=askdata_app ;;
  *) db="" ;;
esac
if [ -n "$db" ]; then
  exec ssh -F "$SSH_CONFIG" "$SSH_HOST" \
    "$REMOTE_PSQL -U $SUPERUSER -d $db -v ON_ERROR_STOP=1 $quoted_args"
fi

case "$role" in
  dw_owner) dsn="$ASKDATA_DW_OWNER_DSN" ;;
  dw_ro)    dsn="$ASKDATA_DW_DSN" ;;
  app)      dsn="$ASKDATA_APP_DSN" ;;
  *) echo "未知角色: $role" >&2; exit 2 ;;
esac

dsn_re='^postgresql://([^:]+):([^@]+)@([^:/]+):([0-9]+)/([^?]+)$'
if [[ ! "$dsn" =~ $dsn_re ]]; then
  echo "连接串格式应为 postgresql://用户:密码@主机:端口/库名" >&2
  exit 2
fi
user="${BASH_REMATCH[1]}"
password="${BASH_REMATCH[2]}"
host="${BASH_REMATCH[3]}"
port="${BASH_REMATCH[4]}"
database="${BASH_REMATCH[5]}"

# 密码作为第一行写入 ssh 标准输入，远端读入环境变量后再启动 psql，其余标准输入原样交给 psql
{ printf '%s\n' "$password"; cat; } | exec ssh -F "$SSH_CONFIG" "$SSH_HOST" \
  "IFS= read -r PGPASSWORD; export PGPASSWORD; \
   exec $REMOTE_PSQL -h $host -p $port -U $user -d $database -v ON_ERROR_STOP=1 $quoted_args"
