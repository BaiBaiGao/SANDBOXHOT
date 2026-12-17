#!/usr/bin/env bash
# 同一 VPN 账号双登录测试：只连线、只做不带 Key 的连通探测（HTTP 401 也算连通），不发任何计费请求。
# 用法：vpn_dual.sh ROLE CONNECT_AT DISCONNECT_AT END_AT   （UTC 秒）
# 日志只打印时间和三个布尔量，不打印 openconnect 原始输出（公开仓库）。
set -uo pipefail
ROLE=$1; CONNECT_AT=$2; DISCONNECT_AT=$3; END_AT=$4
HOST="${TONGJI_VPN_HOST:-vpn.tongji.cn}"; VPN_IP="202.120.189.34"; API_HOST=agi.tongji.edu.cn
PIDFILE=/tmp/oc.pid; OCLOG=/tmp/oc.log
now() { date -u +%s; }
say() { echo "$ROLE $(date -u +%H:%M:%S) $*"; }
wait_until() { local d=$(( $1 - $(now) )); [ "$d" -gt 0 ] && sleep "$d"; true; }
alive() { local p; p=$(sudo cat "$PIDFILE" 2>/dev/null) && [ -n "$p" ] && sudo kill -0 "$p" 2>/dev/null && echo 1 || echo 0; }
tun() { ip -4 addr show tun0 2>/dev/null | grep -q inet && echo 1 || echo 0; }
probe() {
  local ip; ip=$(getent ahostsv4 "$API_HOST" | awk '{print $1}' | grep -m1 '^10\.' || true)
  [ -z "$ip" ] && ip=$(dig +short +time=2 +tries=1 @202.120.190.208 "$API_HOST" A 2>/dev/null | grep -m1 '^10\.' || true)
  [ -z "$ip" ] && { echo 000; return; }
  curl -s -o /dev/null -w '%{http_code}' -m 6 --resolve "$API_HOST:443:$ip" "https://$API_HOST/v1/models" || true
}
words() { for w in terminat logout "logged out" expire kick reconnect "Session" "Failed" "error"; do
  printf '%s=%s ' "${w// /_}" "$(sudo grep -ic "$w" "$OCLOG" 2>/dev/null || echo 0)"; done; }

say "计划：连线 $(date -u -d @$CONNECT_AT +%T) 断开 $(date -u -d @$DISCONNECT_AT +%T) 结束 $(date -u -d @$END_AT +%T)"
wait_until "$CONNECT_AT"
say "开始登录（仅此一次）"
if printf '%s\n' "$TONGJI_VPN_PASS" | sudo openconnect --protocol=array --user="$TONGJI_VPN_USER" \
    --form-entry="form:method=${TONGJI_VPN_METHOD:-}" --form-entry="form:uname=$TONGJI_VPN_USER" \
    --resolve="$HOST:$VPN_IP" --passwd-on-stdin --non-inter --background --pid-file="$PIDFILE" \
    --interface=tun0 --timestamp "$HOST" > "$OCLOG" 2>&1; then
  say "登录成功"
else
  say "登录失败 $(words)"; exit 0
fi
for _ in $(seq 1 15); do [ "$(tun)" = 1 ] && break; sleep 2; done
while [ "$(now)" -lt "$END_AT" ]; do
  if [ "$(now)" -ge "$DISCONNECT_AT" ] && [ "$(alive)" = 1 ]; then
    sudo kill -INT "$(sudo cat $PIDFILE)" 2>/dev/null; sleep 3; say "主动断开"
  fi
  say "进程=$(alive) 隧道=$(tun) 探测=$(probe)"
  sleep 10
done
say "结束 关键词计数：$(words)"
sudo pkill -INT openconnect 2>/dev/null || true
