#!/usr/bin/env bash
# 守着心跳：主程序和看着它的父进程万一都不动了，也要把校园网断掉，免得接班的机器登录时两处同时在线。
#   guard.sh 心跳文件 秒数     登录成功后放到后台，和主程序脱钩；校园网断开后自己退出
[ -e "$1" ] || exit 0          # 预检那台没有心跳文件，用不着守
while sleep 10; do
  pgrep -x openconnect > /dev/null || exit 0
  if [ $(($(date +%s) - $(stat -c %Y "$1" 2> /dev/null || echo 0))) -gt "$2" ]; then
    bash scripts/cloud_vpn.sh down
    bash split.sh off
    exit 0
  fi
done
