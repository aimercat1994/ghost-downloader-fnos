#!/usr/bin/env bash
# 热替换应用本体（www / server / cmd / ui），不卸载重装。
#
# 为什么需要它：飞牛目前只能通过 uninstall + install-fpk 升级版本，而卸载会
# 丢掉用户在「应用设置 → 权限」里授权的文件夹（TRIM_DATA_ACCESSIBLE_PATHS 变空）。
# 只改界面或后端逻辑时，用这个脚本原地替换文件并重启应用，授权与任务记录都不动。
#
# 用法：
#   tools/update-app.sh --hot            # 原地替换 + 重启
#   tools/update-app.sh --hot --no-restart
#   tools/update-app.sh --pack           # 打新 fpk（供别人安装/上架），不动本机

set -euo pipefail

APPNAME="ghost-downloader"
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
APPDEST="/vol1/@appcenter/$APPNAME"
APPSYS="/var/apps/$APPNAME"
PKGVAR="/vol1/@appdata/$APPNAME"

MODE="hot"
RESTART=1
for arg in "$@"; do
    case "$arg" in
        --hot) MODE="hot" ;;
        --pack) MODE="pack" ;;
        --no-restart) RESTART=0 ;;
        *) echo "未知参数: $arg" >&2; exit 2 ;;
    esac
done

log() { printf '\033[36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31m错误:\033[0m %s\n' "$*" >&2; exit 1; }

if [ "$MODE" = "pack" ]; then
    VER="$(sed -n 's/^version *= *//p' "$PROJECT/manifest" | head -n 1)"
    NEXT="$(python3 -c "p=(sys.argv[1].split('.')+['0']*3)[:3]; p[2]=str(int(p[2])+1); print('.'.join(p))" "$VER" 2>/dev/null || true)"
    if [ -n "${NEXT:-}" ]; then
        sed -i "s/^version *=.*/version               = $NEXT/" "$PROJECT/manifest"
        sed -i "s/^VERSION = os.environ.get(\"TRIM_APPVER\") or \".*\"/VERSION = os.environ.get(\"TRIM_APPVER\") or \"$NEXT\"/" \
            "$PROJECT/app/server/main.py"
        log "版本 $VER → $NEXT"
    fi
    ( cd "$PROJECT" && fnpack build --nosign )
    log "产物: $PROJECT/$APPNAME.fpk"
    exit 0
fi

[ -d "$APPDEST" ] || die "$APPDEST 不存在，应用没装？先 appcenter-cli install-fpk"

log "同步后端与页面…"
install -o "$APPNAME" -g "$APPNAME" -m 644 "$PROJECT/app/server/main.py" "$APPDEST/server/main.py"
install -o "$APPNAME" -g "$APPNAME" -m 644 "$PROJECT/app/www/index.html" "$APPDEST/www/index.html"
install -o "$APPNAME" -g "$APPNAME" -m 644 "$PROJECT/app/www/desktop.html" "$APPDEST/www/desktop.html"
if [ -d "$PROJECT/app/www/novnc" ]; then
    rm -rf "$APPDEST/www/novnc"
    cp -r "$PROJECT/app/www/novnc" "$APPDEST/www/novnc"
    chown -R "$APPNAME:$APPNAME" "$APPDEST/www/novnc"
fi
if [ -f "$PROJECT/app/ui/config" ]; then
    install -o "$APPNAME" -g "$APPNAME" -m 644 "$PROJECT/app/ui/config" "$APPDEST/ui/config"
fi

VER="$(sed -n 's/^version *= *//p' "$PROJECT/manifest" | head -n 1)"
printf '%s' "$VER" > "$PKGVAR/version.txt"
chown "$APPNAME:$APPNAME" "$PKGVAR/version.txt" 2>/dev/null || true
log "版本标记: $VER"

log "同步生命周期脚本…"
if [ -d "$APPSYS/cmd" ]; then
    for f in "$PROJECT"/cmd/*; do
        [ -f "$f" ] || continue
        install -o root -g root -m 755 "$f" "$APPSYS/cmd/$(basename "$f")"
    done
fi

if [ "$RESTART" = "1" ]; then
    log "重启应用（不卸载，权限与任务保留）…"
    appcenter-cli stop "$APPNAME" >/dev/null 2>&1 || true
    sleep 2
    appcenter-cli start "$APPNAME" >/dev/null 2>&1 || true
    sleep 18
    appcenter-cli list 2>/dev/null | grep "$APPNAME" || true
    tail -n 4 "$PKGVAR/info.log" 2>/dev/null || true
fi

log "完成。浏览器 Ctrl+Shift+R 刷新即可。"
