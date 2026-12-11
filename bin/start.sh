#!/usr/bin/env bash
# 后台启动 pan_download（`python -m pandl.server`），PID 写到 data/pan_download.pid。
#
# 只负责本机/开发机的起停；正式环境的飞牛 NAS 用 systemd 单元（见 docs/deploy.md），
# 那边不要再混用这几个脚本，否则两套东西抢同一个端口。
#
# 监听地址沿用服务自己的约定：默认 127.0.0.1:8770，要放开就
#   PAN_DL_HOST=0.0.0.0 PAN_DL_PORT=8770 bin/start.sh
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$ROOT/data/pan_download.pid"
LOG_FILE="$ROOT/data/logs/nohup.log"
PY="$ROOT/.venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "找不到 $PY，先建好虚拟环境：python3.12 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

if [ -f "$PID_FILE" ]; then
  pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    echo "已在运行（PID ${pid}）。要重启用：bin/restart.sh"
    exit 0
  fi
  echo "清理残留 PID 文件（${pid:-空} 已不在运行）"
  rm -f "$PID_FILE"
fi

mkdir -p "$ROOT/data/logs"
cd "$ROOT" || exit 1

# nohup：脚本退出后进程继续；输出只兜住"接管日志之前"的那几行
# （正常跑起来以后服务自己把 stdout 换成了 data/logs/server.log）。
nohup "$PY" -m pandl.server >>"$LOG_FILE" 2>&1 &
pid=$!
echo "$pid" > "$PID_FILE"

# 起来之前先看几眼：端口被占、配置写错、import 失败都会让进程秒退，
# 这时候直接报错比留下一个空 PID 文件强。
for _ in $(seq 1 15); do
  if ! kill -0 "$pid" 2>/dev/null; then
    # 服务接管日志之前（配置写错、import 失败）落在 nohup.log；
    # 接管之后（端口被占这类）已经在 server.log 里了，两个都看一眼。
    echo "启动失败（进程已退出），日志尾部：" >&2
    for f in "$LOG_FILE" "$ROOT/data/logs/server.log"; do
      if [ -s "$f" ]; then
        echo "--- $f ---" >&2
        tail -n 15 "$f" >&2 || true
      fi
    done
    rm -f "$PID_FILE"
    exit 1
  fi
  sleep 0.2
done

host="${PAN_DL_HOST:-127.0.0.1}"
port="${PAN_DL_PORT:-8770}"
echo "已启动（PID ${pid}）http://${host}:${port}/"
echo "进程日志：data/logs/server.log"
