#!/bin/sh
# Run only bundled demo apps in a new, isolated workspace.
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if [ "$#" -gt 1 ]; then
    printf '%s\n' 'Usage: AppLoop Mobile Lab.command [AVD_NAME]' >&2
    exit 2
fi
printf '%s\n' 'AppLoop 将离线构建示例，启动两台临时模拟器，展示 iPad 和 Android 画面。' \
    '演示最多 15 分钟。点击「结束演示」或回到此处按 Control-C 回收设备。'
exec "$root/scripts/apploop" canvas --mobile-demo "${1:-AppLoop_API_35}"
