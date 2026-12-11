#!/usr/bin/env bash
# 重启 pan_download：先 bin/stop.sh 再 bin/start.sh。
# 没在跑的时候也能直接用，等同于启动。
set -eu

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$HERE/stop.sh"
"$HERE/start.sh"
