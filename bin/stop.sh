#!/usr/bin/env bash
# 按 data/pan_download.pid 停掉 pan_download：先 SIGTERM 让它自己收尾，15 秒不退再 SIGKILL。
#
# 杀之前核对一次身份：PID 文件可能是旧的，那个号也许已经被别的进程复用。
# 优先看命令行（ps，带 pandl.server 才算），受限环境里 ps 读不到就退一步看工作目录（lsof）。
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$ROOT/data/pan_download.pid"

# 0=是本项目的进程，1=不是，2=读不到身份（按自己的进程处理，只警告）
verify_owner() {
  local pid="$1" cmd cwd
  if cmd="$(ps -p "$pid" -o command= 2>/dev/null)" && [ -n "$cmd" ]; then
    case "$cmd" in
      *pandl.server*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  if cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)" && [ -n "$cwd" ]; then
    if [ "$cwd" = "$ROOT" ]; then return 0; else return 1; fi
  fi
  return 2
}

if [ ! -f "$PID_FILE" ]; then
  echo "没有 PID 文件（data/pan_download.pid），视为未运行"
  exit 0
fi

pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
if [ -z "$pid" ]; then
  echo "PID 文件是空的，删掉"
  rm -f "$PID_FILE"
  exit 0
fi

if ! kill -0 "$pid" 2>/dev/null; then
  echo "PID ${pid} 不在运行（或不属于当前用户），清掉残留 PID 文件"
  rm -f "$PID_FILE"
  exit 0
fi

verify_owner "$pid"
case $? in
  0) ;;
  1)
    echo "PID ${pid} 不是本项目的进程，不动它，只清掉 PID 文件" >&2
    rm -f "$PID_FILE"
    exit 1
    ;;
  *)
    echo "读不到 PID ${pid} 的命令行，按 PID 文件直接停" >&2
    ;;
esac

kill -TERM "$pid" 2>/dev/null || true
for _ in $(seq 1 50); do   # 最多等 15 秒
  kill -0 "$pid" 2>/dev/null || break
  sleep 0.3
done

if kill -0 "$pid" 2>/dev/null; then
  echo "15 秒还没退出，SIGKILL"
  kill -KILL "$pid" 2>/dev/null || true
  sleep 0.5
fi

rm -f "$PID_FILE"
echo "已停止（PID ${pid}）"
