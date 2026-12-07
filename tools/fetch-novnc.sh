#!/usr/bin/env bash
# 拉取 noVNC 静态文件到 app/www/novnc（构建 fpk 前需要）
set -euo pipefail

VERSION="${1:-1.6.0}"
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$PROJECT/app/www/novnc"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

log() { printf '\033[36m==>\033[0m %s\n' "$*"; }

log "下载 noVNC ${VERSION}"
curl -fsSL --retry 3 --max-time 300 \
    -o "$TMP/novnc.tar.gz" \
    "https://github.com/novnc/noVNC/archive/refs/tags/v${VERSION}.tar.gz"
tar -xzf "$TMP/novnc.tar.gz" -C "$TMP"
SRC="$TMP/noVNC-${VERSION}"

rm -rf "$DEST"
mkdir -p "$DEST"
cp -r "$SRC"/{app,core,vendor,vnc.html,vnc_lite.html,LICENSE.txt,defaults.json,mandatory.json,package.json} "$DEST"/
find "$DEST" -name "*.map" -delete

log "已安装到 app/www/novnc（$(du -sh "$DEST" | cut -f1)）"
