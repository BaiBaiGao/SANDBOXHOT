#!/usr/bin/env bash
# 临时机器上的准备：装三个系统包。软件源抽风时自己退避重试，不等人。
need="openconnect dnsutils python3-cryptography"
for n in $(seq 1 25); do
  dpkg -s $need > /dev/null 2>&1 && exit 0
  sudo -n timeout 240 apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 update -qq > /dev/null 2>&1
  sudo -n DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a timeout 300 apt-get -o DPkg::Lock::Timeout=120 install -y -qq $need < /dev/null > /dev/null 2>&1 && exit 0
  sleep $((n < 6 ? n * 10 : 60))
done
exit 1
