#!/usr/bin/env bash
# 更新 Ghost Downloader 运行时（底层），并把改动落进 fpk。
#
# 用法:
#   tools/update-gd.sh                 # 跟 GitHub 最新 release
#   tools/update-gd.sh v4.7.0          # 指定 tag
#   tools/update-gd.sh latest --hot    # 只热更新已装的运行时（不重打包、不卸载）
#   tools/update-gd.sh latest --build  # 只重新打包，不安装
#
# 说明:
#   - 运行时 tarball 放在 app/payload/gd.tar.xz，版本号写在 app/payload/VERSION；
#   - 应用版本（manifest.version）默认抬 patch 号，保证应用中心能识别为升级；
#   - 标准升级走 uninstall + install-fpk（fnOS 的 install-fpk 对同名应用是空操作），
#     @appdata 不会被删，任务记录保留。

set -euo pipefail

APPNAME="ghost-downloader"
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
PAYLOAD_DIR="$PROJECT/app/payload"
PAYLOAD="$PAYLOAD_DIR/gd.tar.xz"
PAYLOAD_VER_FILE="$PAYLOAD_DIR/VERSION"
APPDEST="/vol1/@appcenter/$APPNAME"
PKGVAR="/vol1/@appdata/$APPNAME"

TARGET="latest"
MODE="install"      # install | hot | build

for arg in "$@"; do
    case "$arg" in
        --hot) MODE="hot" ;;
        --build) MODE="build" ;;
        --*) echo "未知参数: $arg" >&2; exit 2 ;;
        *) TARGET="$arg" ;;
    esac
done

log() { printf '\033[36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31m错误:\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 1. 解析目标版本 ----------
if [ "$TARGET" = "latest" ]; then
    meta="$(curl -fsSL --max-time 30 https://api.github.com/repos/XiaoYouChR/Ghost-Downloader-3/releases/latest)" \
        || die "取最新 release 失败（网络/代理）"
else
    meta="$(curl -fsSL --max-time 30 "https://api.github.com/repos/XiaoYouChR/Ghost-Downloader-3/releases/tags/$TARGET")" \
        || die "取 release $TARGET 失败（tag 是否存在？）"
fi

read -r TAG URL <<<"$(printf '%s' "$meta" | python3 -c '
import json, sys
data = json.load(sys.stdin)
tag = data.get("tag_name", "")
asset = next((a for a in data.get("assets", []) if a["name"].endswith("Linux-x86_64.tar.xz")), None)
if not asset:
    sys.exit("该 release 缺少 Linux-x86_64.tar.xz")
print(tag, asset["browser_download_url"])
')" || die "解析 release 信息失败"

VERSION="${TAG#v}"
log "目标运行时: $TAG ($VERSION)"
log "下载地址: $URL"

CURRENT="$(cat "$PAYLOAD_VER_FILE" 2>/dev/null || echo none)"
log "当前 payload 版本: $CURRENT"

if [ "$CURRENT" = "$VERSION" ] && [ "$MODE" != "hot" ]; then
    log "payload 已是 $VERSION，仍继续（重下载并确认完整性）"
fi

# ---------- 2. 下载 + 校验 ----------
mkdir -p "$PAYLOAD_DIR"
TMP="$(mktemp "$PAYLOAD_DIR/.gd.XXXXXX.tar.xz")"
trap 'rm -f "$TMP" "$TMP.list"' EXIT
log "下载中…"
curl -fL --retry 3 --max-time 900 -o "$TMP" "$URL" || die "下载失败"
log "包大小: $(du -h "$TMP" | cut -f1)"

log "校验 tar 结构…"
LIST="$TMP.list"
# 注意：不能用 `tar -t | grep -q`，grep 提前退出会让 tar 收到 EPIPE，
# 在 pipefail 下被误判为「结构损坏」。
if ! tar -tJf "$TMP" >"$LIST" 2>/dev/null; then
    rm -f "$LIST"
    die "下载的文件不是可用的 tar.xz"
fi
grep -qxF "./Ghost-Downloader-3.bin" "$LIST" || { rm -f "$LIST"; die "包里没有 Ghost-Downloader-3.bin"; }
rm -f "$LIST"
mv "$TMP" "$PAYLOAD"
trap - EXIT
printf '%s' "$VERSION" > "$PAYLOAD_VER_FILE"
log "payload 已更新为 $VERSION"

# ---------- 3. 热更新（可选） ----------
if [ "$MODE" = "hot" ]; then
    [ -d "$APPDEST" ] || die "应用未安装，无法 --hot；改用普通模式"
    log "热更新：替换已安装的 payload 并重启应用"
    install -o "$APPNAME" -g "$APPNAME" -m 644 "$PAYLOAD" "$APPDEST/payload/gd.tar.xz"
    install -o "$APPNAME" -g "$APPNAME" -m 644 "$PAYLOAD_VER_FILE" "$APPDEST/payload/VERSION"
    appcenter-cli stop "$APPNAME" >/dev/null 2>&1 || true
    sleep 2
    appcenter-cli start "$APPNAME" >/dev/null 2>&1 || true
    sleep 20
    appcenter-cli status "$APPNAME" >/dev/null 2>&1 && log "应用已重启" || die "重启后状态异常，看 $PKGVAR/info.log"
    tail -n 6 "$PKGVAR/info.log"
    exit 0
fi

# ---------- 4. 抬应用版本 ----------
OLD_APPVER="$(sed -n 's/^version *=[[:space:]]*//p' "$PROJECT/manifest" | head -n 1)"
NEW_APPVER="$(python3 -c "
import sys
parts = (sys.argv[1].split('.') + ['0', '0', '0'])[:3]
parts[2] = str(int(parts[2]) + 1)
print('.'.join(parts))
" "$OLD_APPVER")"
sed -i "s/^version *=.*/version               = $NEW_APPVER/" "$PROJECT/manifest"
sed -i "s/^VERSION = os.environ.get(\"TRIM_APPVER\") or \".*\"/VERSION = os.environ.get(\"TRIM_APPVER\") or \"$NEW_APPVER\"/" \
    "$PROJECT/app/server/main.py"
log "应用版本: $OLD_APPVER → $NEW_APPVER"

# ---------- 5. 打包 ----------
log "预检…"
bash /vol1/@appdata/deepseek.harness/dsh-data/skills/fnnas-app-dev/scripts/check-fpk-project.sh "$PROJECT" >/dev/null \
    || log "（预检有告警，继续）"

log "打包…"
( cd "$PROJECT" && fnpack build --nosign >/dev/null ) || die "fnpack build 失败"
FPK="$PROJECT/$APPNAME.fpk"
log "产物: $FPK ($(du -h "$FPK" | cut -f1))"

[ "$MODE" = "build" ] && { log "--build 模式，跳过安装"; exit 0; }

# ---------- 6. 安装 ----------
log "卸载旧版本（保留 @appdata，任务记录不丢）…"
appcenter-cli uninstall "$APPNAME" >/dev/null 2>&1 || true
sleep 3
log "安装新版本…"
appcenter-cli install-fpk "$FPK" >/dev/null 2>&1 || die "安装失败"
sleep 2
appcenter-cli start "$APPNAME" >/dev/null 2>&1 || true
sleep 20

log "状态:"
appcenter-cli list 2>/dev/null | grep "$APPNAME" || true
tail -n 8 "$PKGVAR/info.log"

echo
log "完成。浏览器里把控制台窗口关掉重开（或 Ctrl+Shift+R）即可看到新版本号。"
