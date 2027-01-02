#!/usr/bin/env bash
# 分流：只有模型平台走校园网隧道，GitHub 仍走机器原来的网络，这样连着 VPN 也能随时存档。
#   split.sh on    隧道建好以后调用；任何一步不对就返回非零，由主程序改用“连上发题、断开存档”轮流模式
#   split.sh off   断开以后调用：确认真断干净了，再把系统解析恢复原样
set -u
API=agi.tongji.edu.cn
SAVE=/tmp/r16-resolv.conf
STEP=/tmp/r19-split.txt           # 走到哪一步、花了几秒；超时的时候主程序靠它写明原因
IPS=/tmp/r19-campus-ip            # 上次登录查到的校内地址，校内域名解析慢的时候直接用
say() { echo "$1@${SECONDS}s" >> "$STEP" 2> /dev/null; }
fix_dns() {
  sudo -n timeout 15 resolvectl revert tun0 > /dev/null 2>&1
  if [ -s "$SAVE" ] && ! cmp -s "$SAVE" /etc/resolv.conf; then
    sudo -n cp --remove-destination "$SAVE" /etc/resolv.conf 2> /dev/null
  fi
}
if [ "${1:-on}" = off ]; then
  # 登录脚本只是请 openconnect 退出。过几秒它还在就强杀：没断干净，接班的机器一登录就是两处同时在线
  for n in 1 2 3 4 5 6 7; do
    pgrep -x openconnect > /dev/null || break
    [ "$n" -ge 5 ] && sudo -n pkill -KILL -x openconnect
    sleep 1
  done
  fix_dns
  [ -s "$SAVE" ] || cp -L /etc/resolv.conf "$SAVE" 2> /dev/null      # 第一次登录之前记下原来的解析设置
  h=$(hostname 2> /dev/null); [ -n "$h" ] && ! grep -q "[[:space:]]$h\$" /etc/hosts && echo "127.0.1.1 $h" | sudo -n tee -a /etc/hosts > /dev/null     # 不然校内解析一慢，每条 sudo 都要先卡几秒找自己的名字
  exit 0
fi
SECONDS=0; : > "$STEP" 2> /dev/null
for n in 1 2 3; do
  ip=$(timeout 12 getent ahostsv4 "$API" | awk '{print $1}' | grep -m1 '^10\.') && break
  say "dns$n"
done
[ -n "$ip" ] && echo "$ip" > "$IPS" 2> /dev/null
[ -n "$ip" ] || ip=$(grep -m1 '^10\.' "$IPS" 2> /dev/null) || { echo "no campus address"; exit 3; }
say ip
grep -q " $API\$" /etc/hosts || echo "$ip $API" | sudo -n tee -a /etc/hosts > /dev/null
sudo -n ip route replace "$ip/32" dev tun0 || { echo "no host route"; exit 4; }
for r in default 0.0.0.0/1 128.0.0.0/1; do
  sudo -n ip route del $r dev tun0 > /dev/null 2>&1
done
say route
fix_dns
say dns
ip route get 140.82.112.3 | grep -q 'dev tun0' && { echo "default still in tunnel"; exit 5; }
ip route get "$ip" | grep -q 'dev tun0' || { echo "campus not in tunnel"; exit 6; }
for n in 1 2 3; do
  curl -s -o /dev/null -m 10 https://api.github.com/ && exit 0
  say "curl$n"
  sleep 2
done
echo "github unreachable"
exit 7
