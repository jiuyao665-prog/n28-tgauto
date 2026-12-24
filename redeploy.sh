#!/bin/bash
# N28 安全重新部署脚本（服务器端执行）
# 用法：将部署包及校验和放到 root 独占目录 /var/lib/n28-deploy/（权限 0700）后运行：
#   sudo bash /opt/n28/redeploy.sh /var/lib/n28-deploy/n28_deploy.tar.gz [expected_sha256]
set -euo pipefail

DEPLOY_DIR="/var/lib/n28-deploy"
PKG="${1:-$DEPLOY_DIR/n28_deploy.tar.gz}"
EXPECTED_SHA256="${2:-}"
TARGET_DIR="/opt/n28"

if [ ! -f "$PKG" ] || [ -L "$PKG" ]; then
  echo "[ERROR] 部署包不存在或为软链接: $PKG" >&2
  exit 1
fi

# 禁止从全局可写目录（如 /tmp）直接以 root 解压不可信归档
REAL_PKG="$(readlink -f "$PKG")"
case "$REAL_PKG" in
  /tmp/*|/var/tmp/*|/dev/shm/*)
    echo "[ERROR] 禁止从全局可写目录解压部署包: $REAL_PKG" >&2
    exit 1
    ;;
esac

if [ -n "$EXPECTED_SHA256" ]; then
  ACTUAL_SHA256="$(sha256sum "$REAL_PKG" | awk '{print $1}')"
  if [ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]; then
    echo "[ERROR] SHA256 校验失败: expected=$EXPECTED_SHA256 actual=$ACTUAL_SHA256" >&2
    exit 1
  fi
fi

# 预检归档条目：拒绝绝对路径、.. 目录穿越、软链接/硬链接/设备节点
if tar -tzvf "$REAL_PKG" | grep -E '(^[lhbc])|([[:space:]]/)|((^|[[:space:]]|/)(\.\.)(/|$))' >/dev/null; then
  echo "[ERROR] 部署包包含非法路径或链接条目，已中止解压" >&2
  exit 1
fi

# 以非特权用户身份安全解压，不使用 root 执行递归 chown
sudo -u ubuntu tar --no-same-owner --no-same-permissions -xzf "$REAL_PKG" -C "$TARGET_DIR"
systemctl restart n28
sleep 6
systemctl is-active n28
curl -s -o /dev/null -w 'ping=%{http_code}\n' http://127.0.0.1:8899/api/ping
