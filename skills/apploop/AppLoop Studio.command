#!/bin/sh
# Finder launch for the isolated demo workspace. Pass a project directory from
# Terminal when Studio should also see sessions started by an agent.
set -eu
umask 077
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
pencil=false
if [ "${1:-}" = "--pencil" ]; then
    pencil=true
    shift
fi
if [ "$#" -gt 1 ]; then
    printf '%s\n' 'Usage: AppLoop Studio.command [--pencil] [PROJECT_DIRECTORY]' >&2
    exit 2
fi
if [ "$#" -eq 1 ]; then
    project=$1
else
    project="${APPLOOP_HOME:-$HOME/Library/Application Support/AppLoop}/Studio"
    mkdir -p -- "$project"
fi
if ! [ -d "$project" ]; then
    printf '%s\n' 'TouchRig Studio 找不到项目目录。' >&2
    exit 2
fi
printf '%s\n' 'TouchRig Studio 将在默认浏览器打开。' '结束时先在画布中停止设备，再回到此窗口按 Control-C 关闭工作台。'
set -- canvas --project "$project"
if [ "$pencil" = true ]; then
    set -- "$@" --pencil
    printf '%s\n' '鼠标左键拖动书写，滚轮调压力。选择「启动 iPad 模拟器」后，新笔划会写入应用。'
fi
exec "$root/scripts/apploop" "$@"
