#!/usr/bin/env python3
"""Ghost 下载器 · 轻量网页控制台后端。

纯标准库实现：监听一个 Unix Socket（供飞牛统一网关转发），
把 HTTP 请求翻译成 `ghd` 命令行调用，返回 JSON 给前端页面。

设计约束：
- Ghost Downloader 没有网页前端，这里只做「任务控制台」：
  加任务 / 看进度 / 暂停 / 继续 / 删除 / 看日志。
- 只信任网关注入的 X-Trim-Userid 头（本地调试可设 GHD_DEV=1）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer

def _resolve_version() -> str:
    """热更新不会改进程环境里的版本号，所以优先读文件（由 tools/update-app.sh 写入）。"""
    pkgvar = os.environ.get("GHD_PKVAR") or ""
    if pkgvar:
        try:
            value = (Path(pkgvar) / "version.txt").read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            pass
    return os.environ.get("TRIM_APPVER") or "dev"


VERSION = _resolve_version()
TASK_ID_RE = re.compile(r"^tsk_[0-9a-zA-Z]{8,64}$")

SERVER_DIR = Path(__file__).resolve().parent
APPDEST = SERVER_DIR.parent
WEBROOT = APPDEST / "www"

GHD_CLI = os.environ.get("GHD_CLI", "")
GHD_HOME = Path(os.environ.get("GHD_HOME", str(Path.home())))
GHD_PID = Path(os.environ.get("GHD_PID", str(GHD_HOME / "gd.pid")))
GHD_LOG = Path(os.environ.get("GHD_LOG", str(GHD_HOME / "gd.log")))
PREFIX = os.environ.get("GHD_PREFIX", "/app/ghost-downloader")
DEFAULT_DOWNLOAD_DIR = Path(os.environ.get("GHD_DOWNLOAD_DIR", "/tmp"))
DATASHARE_DIR = Path(os.environ.get("GHD_DATASHARE_DIR", os.environ.get("GHD_DOWNLOAD_DIR", "/tmp")))
DEV_MODE = os.environ.get("GHD_DEV") == "1"
APPVER = os.environ.get("TRIM_APPVER", "")
GDDIR = Path(os.environ.get("GHD_GDDIR", str(GHD_HOME / "gd")))
PKGVAR = Path(os.environ.get("GHD_PKVAR", str(GHD_HOME.parent)))
PAYLOAD_DIR = APPDEST / "payload"
USER_CONFIG = GHD_HOME / ".local" / "share" / "GhostDownloader" / "UserConfig.json"
CONSOLE_CONFIG = PKGVAR / "console-settings.json"
RELEASE_API = "https://api.github.com/repos/XiaoYouChR/Ghost-Downloader-3/releases/latest"
ASSET_SUFFIX = "Linux-x86_64.tar.xz"
VNC_HOST = os.environ.get("GHD_VNC_HOST", "127.0.0.1")
VNC_PORT = int(os.environ.get("GHD_VNC_PORT", "5901"))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

GHD_ENV = {**os.environ, "HOME": str(GHD_HOME), "XDG_RUNTIME_DIR": str(GHD_HOME / "run")}
XVNC_BIN = shutil.which("Xvnc") or ""
VNC_DISPLAY = os.environ.get("GHD_DESKTOP_DISPLAY", ":21")
VNC_GEOMETRY = os.environ.get("GHD_DESKTOP_GEOMETRY", "1440x900")
DESKTOP_IDLE = int(os.environ.get("GHD_DESKTOP_IDLE", "180"))
XVNC_PID_FILE = PKGVAR / "xvnc.pid"
XVNC_LOG = PKGVAR / "xvnc.log"

_desktop_lock = threading.RLock()   # 可重入：持锁路径里会读状态，用 Lock 会自锁
_desktop_transition = threading.Lock()   # start/stop 串行执行，避免互相重启
_desktop = {"display": "", "clients": 0, "lastSeen": 0.0, "startedAt": 0.0,
            "geometry": VNC_GEOMETRY}


def engine_env(display: str = "") -> dict:
    env = dict(GHD_ENV)
    if display:
        env["DISPLAY"] = display
        env.pop("QT_QPA_PLATFORM", None)
    else:
        env["QT_QPA_PLATFORM"] = "offscreen"
        env.pop("DISPLAY", None)
    return env
(GHD_HOME / "run").mkdir(parents=True, exist_ok=True)

_log_lock = threading.Lock()
_FIXED_TASKS: set[str] = set()
_ENGINE_VERSION: list[str] = []
_ORIGIN_PROBE_LOGGED = False   # 网关转发请求的请求头只记录一次，避免刷日志


def log(message: str) -> None:
    with _log_lock:
        try:
            with open(GHD_HOME / "console.log", "a", encoding="utf-8") as fp:
                fp.write(f"{message}\n")
        except OSError:
            pass


class GHDError(Exception):
    pass


def run_ghd(args: list[str], timeout: int = 30) -> dict:
    if not GHD_CLI or not Path(GHD_CLI).exists():
        raise GHDError("未找到 ghd 命令，应用可能安装不完整")
    try:
        proc = subprocess.run(
            [GHD_CLI, *args],
            cwd=str(GHD_HOME), env=engine_env(current_display()), capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise GHDError(f"命令超时（{timeout}s）：ghd {' '.join(args[:3])}") from None
    except OSError as error:
        raise GHDError(f"无法执行 ghd：{error}") from None
    out, err = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    if not out:
        raise GHDError(err or f"ghd 无输出（exit {proc.returncode}）")
    try:
        payload = json.loads(out.splitlines()[-1])
    except ValueError:
        raise GHDError(f"ghd 输出无法解析：{out[:300]}") from None
    if isinstance(payload, dict) and payload.get("error"):
        error = payload["error"]
        raise GHDError(error.get("message") or str(error))
    return payload.get("result") if isinstance(payload, dict) else payload


def daemon_alive() -> bool:
    return engine_running()


def configured_roots() -> list[Path]:
    """当前进程可见的目录：下载目录 + 数据共享目录 + 用户授权目录。

    每次请求现读环境变量——用户刚授权文件夹时，飞牛会重启应用并下发新的
    TRIM_DATA_ACCESSIBLE_PATHS，这样重连后立刻就能看到，不需要再改代码。
    """
    raw = [DATASHARE_DIR, DEFAULT_DOWNLOAD_DIR]
    raw += [p for p in os.environ.get("TRIM_DATA_SHARE_PATHS", "").split(":") if p]
    raw += [p for p in os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS", "").split(":") if p]
    return [Path(p) for p in raw if p]


def current_display() -> str:
    with _desktop_lock:
        return _desktop["display"]


def desktop_available() -> bool:
    if not current_display():
        return False
    try:
        with socket.create_connection((VNC_HOST, VNC_PORT), timeout=1.5):
            return True
    except OSError:
        return False


def gd_download_folder() -> Path | None:
    try:
        data = json.loads(USER_CONFIG.read_text(encoding="utf-8"))
        value = str((data.get("GeneralDownload") or {}).get("DownloadFolder") or "").strip()
        return Path(value) if value else None
    except (OSError, ValueError):
        return None


def default_download_dir() -> Path:
    roots = available_roots()
    configured = gd_download_folder()
    if configured:
        try:
            resolved = configured.resolve()
            if any(resolved == root or root in resolved.parents for root in roots):
                return resolved
        except OSError:
            pass
    return roots[0]


def available_roots() -> list[Path]:
    roots = []
    for root in configured_roots():
        try:
            resolved = Path(root).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def resolve_folder(raw: str | None) -> Path:
    roots = available_roots()
    if not raw or not raw.strip():
        return default_download_dir()
    candidate = Path(raw.strip())
    if not candidate.is_absolute():
        candidate = roots[0] / candidate
    try:
        resolved = candidate.resolve()
    except OSError as error:
        raise GHDError(f"路径不可用：{error}") from None
    if not any(resolved == root or root in resolved.parents for root in roots):
        allowed = "、".join(str(root) for root in roots)
        raise GHDError(f"只允许写入这些目录：{allowed}")
    if resolved.exists() and not resolved.is_dir():
        raise GHDError(f"{resolved} 不是目录")
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise GHDError(f"无法创建目录 {resolved}：{error}") from None
    return resolved


def tail_log(lines: int = 120) -> str:
    try:
        with open(GHD_LOG, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - 64 * 1024))
            text = fp.read().decode("utf-8", "replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError:
        return ""



# ---------------------------------------------------------------- 底层更新

_UPDATE_LOCK = threading.Lock()
_UPDATE: dict = {
    "state": "idle",        # idle | checking | downloading | verifying | extracting | swapping | restarting | done | failed
    "progress": 0,
    "message": "",
    "current": "",
    "latest": "",
    "tag": "",
    "hasUpdate": False,
    "publishedAt": "",
    "size": 0,
    "url": "",
}


def update_snapshot() -> dict:
    with _UPDATE_LOCK:
        data = dict(_UPDATE)
    if not data["current"]:
        data["current"] = engine_version()
    return data


def set_update(**fields) -> None:
    with _UPDATE_LOCK:
        _UPDATE.update(fields)
    if fields.get("message"):
        log(f"[update] {fields['state'] if 'state' in fields else ''} {fields['message']} "
            f"{fields.get('progress', '')}")


def version_key(text: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", text or "")[:3]]
    return tuple((parts + [0, 0, 0])[:3])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """只为拿到 302 的 Location，不跟随后续跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def resolve_release() -> dict:
    """解析最新 release。

    优先走 releases/latest 的 302（不消耗 GitHub API 配额，未认证只有 60 次/小时），
    API 只作为兜底。
    """
    tag = ""
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            opener.open(f"https://github.com/XiaoYouChR/Ghost-Downloader-3/releases/latest", timeout=20)
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location") or ""
            if "/releases/tag/" in location:
                tag = location.rstrip("/").rsplit("/", 1)[-1]
    except (urllib.error.URLError, OSError) as error:
        log(f"[update] 302 解析失败: {error!r}")

    if not tag:
        release = httpJson(RELEASE_API)
        tag = str(release.get("tag_name") or "")
        asset = next((a for a in release.get("assets") or []
                      if str(a.get("name", "")).endswith(ASSET_SUFFIX)), None)
        if not tag or not asset:
            raise RuntimeError("该 release 没有 Linux-x86_64.tar.xz")
        return {"tag": tag, "url": str(asset["browser_download_url"]),
                "size": int(asset.get("size") or 0), "publishedAt": str(release.get("published_at") or "")}

    url = (f"https://github.com/XiaoYouChR/Ghost-Downloader-3/releases/download/"
           f"{tag}/Ghost-Downloader-{tag}-{ASSET_SUFFIX}")
    size = 0
    try:
        head = urllib.request.urlopen(urllib.request.Request(url, method="HEAD",
                                    headers={"User-Agent": f"GhostDownloaderConsole/{VERSION}"}), timeout=20)
        size = int(head.headers.get("Content-Length") or 0)
    except (urllib.error.URLError, OSError, ValueError) as error:
        log(f"[update] 取包大小失败（忽略）: {error!r}")
    return {"tag": tag, "url": url, "size": size, "publishedAt": ""}


def httpJson(url: str) -> dict:
    request = urllib.request.Request(url, headers={
        "User-Agent": f"GhostDownloaderConsole/{VERSION}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode())


def check_update() -> dict:
    current = engine_version()
    set_update(state="checking", message="正在查询 GitHub 最新版本 …", current=current, progress=0)
    try:
        release = resolve_release()
    except (urllib.error.URLError, OSError, ValueError, RuntimeError) as error:
        set_update(state="failed", message=f"查询失败：{error}")
        return update_snapshot()
    tag = release["tag"]
    latest = tag.lstrip("v")
    has_update = version_key(latest) > version_key(current)
    set_update(state="idle", current=current, latest=latest, tag=tag, hasUpdate=has_update,
               publishedAt=release.get("publishedAt", ""), size=release.get("size", 0),
               url=release["url"],
               message="" if has_update else f"已是最新（{current or '未知'}）", progress=0)
    return update_snapshot()


def engine_pid() -> int | None:
    try:
        return int(GHD_PID.read_text().strip())
    except (OSError, ValueError):
        return None


def process_pids() -> list[int]:
    """扫 /proc 找真正的引擎进程：pid 文件可能指向一个已经退出的尝试。"""
    binary = str(GDDIR / "Ghost-Downloader-3.bin")
    found: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fp:
                cmdline = fp.read().decode("utf-8", "replace")
        except OSError:
            continue
        if binary in cmdline:
            found.append(int(entry))
    return found


def engine_running() -> bool:
    pid = engine_pid()
    if pid:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            pass
    return bool(process_pids())


def stop_engine(timeout: int = 15) -> None:
    """停干净：先 TERM 再 KILL，直到进程真的消失（单实例锁会让新进程起不来）。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = process_pids()
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not process_pids():
                return
            time.sleep(0.4)


def _probe_engine() -> bool:
    try:
        probe = subprocess.run([GHD_CLI, "tasks"], cwd=str(GHD_HOME), env=engine_env(current_display()),
                               capture_output=True, text=True, timeout=10)
        return probe.returncode == 0 and probe.stdout.strip().startswith("{")
    except (OSError, subprocess.SubprocessError):
        return False


def start_engine(timeout: int = 75, attempts: int = 3, display_override: str | None = None) -> bool:
    binary = GDDIR / "Ghost-Downloader-3.bin"
    if not binary.exists():
        return False
    log_file = PKGVAR / "gd.log"
    display = display_override if display_override is not None else current_display()
    args = [str(binary)] if display else [str(binary), "--silence"]
    env = engine_env(display)
    for attempt in range(1, attempts + 1):
        if process_pids():  # 残留会抢单实例锁
            stop_engine()
        try:
            with open(log_file, "ab") as stream:
                process = subprocess.Popen(
                    args, cwd=str(GDDIR), env=env,
                    stdout=stream, stderr=stream, stdin=subprocess.DEVNULL, start_new_session=True,
                )
        except OSError as error:
            log(f"[engine] 启动失败（第 {attempt} 次）: {error!r}")
            continue
        GHD_PID.write_text(str(process.pid))
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1)
            if process.poll() is not None:
                log(f"[engine] 进程提前退出（第 {attempt} 次，exit={process.returncode}）")
                break
            if _probe_engine() and process_pids():
                return True
        log(f"[engine] 第 {attempt} 次未就绪，重试")
        time.sleep(1.5)
    return False


def _vnc_listening() -> bool:
    try:
        with socket.create_connection((VNC_HOST, VNC_PORT), timeout=1.5):
            return True
    except OSError:
        return False


def _pid_is_xvnc(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fp:
            cmdline = fp.read().decode("utf-8", "replace")
    except OSError:
        return False
    return "Xvnc" in cmdline and VNC_DISPLAY in cmdline


def _stop_xvnc() -> None:
    pid = None
    try:
        pid = int(XVNC_PID_FILE.read_text().strip())
    except (OSError, ValueError):
        pass
    pids = [pid] if pid and _pid_is_xvnc(pid) else []
    for candidate in pids:
        try:
            os.kill(candidate, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 8
    while time.time() < deadline and _vnc_listening():
        time.sleep(0.3)
    if _vnc_listening():
        for candidate in pids:
            try:
                os.kill(candidate, signal.SIGKILL)
            except OSError:
                pass
    try:
        XVNC_PID_FILE.unlink()
    except OSError:
        pass


def sanitize_geometry(width, height) -> str:
    """把浏览器窗口尺寸换成 Xvnc 能用的分辨率：偶数、限制在 1024x600 – 2560x1600。"""
    try:
        w = int(float(width))
        h = int(float(height))
    except (TypeError, ValueError):
        return VNC_GEOMETRY
    w = max(1024, min(2560, w - (w % 2)))
    h = max(600, min(1600, h - (h % 2)))
    return f"{w}x{h}"


def write_window_geometry(geometry: str) -> None:
    """让 GD 的窗口铺满虚拟屏（它启动时读 Software.Geometry）。"""
    try:
        w_str, h_str = geometry.split("x")
        want = f"0,0,{max(320, int(w_str) - 8)},{max(240, int(h_str) - 8)}"
    except (ValueError, AttributeError):
        return
    config = load_gd_config()
    software = config.setdefault("Software", {})
    software["Geometry"] = want
    try:
        USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        tmp = USER_CONFIG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=4), encoding="utf-8")
        os.replace(tmp, USER_CONFIG)
    except OSError as error:
        log(f"[desktop] 写窗口尺寸失败: {error!r}")


def desktop_status() -> dict:
    with _desktop_lock:
        state = dict(_desktop)
    display = state["display"]
    return {
        "supported": bool(XVNC_BIN),
        "running": bool(display) and _vnc_listening(),
        "display": display or VNC_DISPLAY,
        "port": VNC_PORT,
        "geometry": state.get("geometry") or VNC_GEOMETRY,
        "clients": state["clients"],
        "idleSeconds": int(time.time() - state["lastSeen"]) if state["lastSeen"] else None,
        "idleTimeout": DESKTOP_IDLE,
        "busy": bool(state.get("busy")),
    }


def _run_desktop_transition(func, *args) -> None:
    """把耗时切换放到后台线程：接口立即返回，静态资源请求不会被卡住。"""
    def runner() -> None:
        acquired = False
        try:
            acquired = _desktop_transition.acquire(timeout=20)
            if not acquired:
                log("[desktop] 切换排队超时，跳过本次")
                return
            func(*args)
        except Exception as error:  # noqa: BLE001 - 后台线程不能把异常吞掉不记
            log(f"[desktop] 切换失败: {error!r}")
            with _desktop_lock:
                _desktop["display"] = ""
        finally:
            # 无论成功、失败还是排队超时，都必须清掉 busy，
            # 否则界面会一直停在"正在启动"。
            with _desktop_lock:
                _desktop["busy"] = False
            if acquired:
                _desktop_transition.release()

    threading.Thread(target=runner, name="desktop-transition", daemon=True).start()


def desktop_start_async(width=None, height=None) -> dict:
    """立即返回当前状态（busy=true 表示正在切换），由前端轮询等待。"""
    if not XVNC_BIN:
        raise GHDError("系统没有 Xvnc，无法提供桌面界面")
    geometry = sanitize_geometry(width, height) if (width and height) else VNC_GEOMETRY
    state = desktop_status()
    if state["running"] and _desktop.get("geometry") == geometry:
        return state
    if state.get("busy"):
        return state
    with _desktop_lock:
        _desktop["busy"] = True
        _desktop["geometry"] = geometry
    _run_desktop_transition(_desktop_start_locked, geometry)
    out = desktop_status()
    out["busy"] = True
    return out


def desktop_start(width=None, height=None) -> dict:
    """按需启动：拉起 Xvnc（分辨率按浏览器窗口来），再把引擎切到窗口模式。"""
    if not XVNC_BIN:
        raise GHDError("系统没有 Xvnc，无法提供桌面界面")
    geometry = sanitize_geometry(width, height) if (width and height) else VNC_GEOMETRY

    # 另一次切换正在进行时直接返回，让前端稍后重试（不要排队干等）
    if not _desktop_transition.acquire(timeout=3):
        state = desktop_status()
        state["busy"] = True
        return state
    try:
        return _desktop_start_locked(geometry)
    finally:
        _desktop_transition.release()


def _desktop_start_locked(geometry: str) -> dict:

    with _desktop_lock:
        running = bool(_desktop["display"]) and _vnc_listening()
        current = _desktop.get("geometry", "")
        if running and current == geometry:
            _desktop["lastSeen"] = time.time()
            already_ready = True
        else:
            already_ready = False
        if not already_ready and running:
            # 尺寸变了：收掉旧会话，用新分辨率重开
            log(f"[desktop] 尺寸变化 {current} → {geometry}，重建会话")
            _desktop["geometry"] = geometry
            _desktop["busy"] = True
            need_recreate = True
        elif not already_ready:
            _desktop["geometry"] = geometry
            _desktop["busy"] = True
            need_recreate = False
    if already_ready:
        return desktop_status()
    if need_recreate:
        _desktop_stop_locked("切换分辨率")
        with _desktop_lock:
            _desktop["geometry"] = geometry
            _desktop["busy"] = True
    try:
        _stop_xvnc()
        log("[desktop] 启动 Xvnc " + f"{VNC_DISPLAY} {geometry}")
        with open(XVNC_LOG, "ab") as stream:
            proc = subprocess.Popen(
                [XVNC_BIN, VNC_DISPLAY, "-geometry", geometry, "-depth", "24",
                 "-SecurityTypes", "None", "-AlwaysShared", "-localhost",
                 # 页面刷新/重连会被当成"未认证连接"，默认 5 次就拉黑 60 秒，
                 # 本地单用户环境没有这个必要，直接关掉黑名单
                 "-UseBlacklist", "0", "-BlacklistThreshold", "1000",
                 "-rfbport", str(VNC_PORT), "-nolisten", "tcp"],
                stdout=stream, stderr=stream, stdin=subprocess.DEVNULL, start_new_session=True,
            )
        XVNC_PID_FILE.write_text(str(proc.pid))
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.5)
            if _vnc_listening():
                break
            if proc.poll() is not None:
                raise GHDError("Xvnc 启动失败，详见 xvnc.log")
        else:
            raise GHDError("Xvnc 没能在 20 秒内就绪")
        with _desktop_lock:
            _desktop["display"] = VNC_DISPLAY
            _desktop["geometry"] = geometry
            _desktop["startedAt"] = time.time()
            _desktop["lastSeen"] = time.time()
        # 先停引擎再写几何：GD 退出时会回写 UserConfig，顺序反了会被它覆盖
        stop_engine()
        write_window_geometry(geometry)
        if not start_engine(display_override=VNC_DISPLAY):
            with _desktop_lock:
                _desktop["display"] = ""
            _stop_xvnc()
            raise GHDError("引擎切到窗口模式失败，已退回无头模式")
        log("[desktop] 会话就绪")
        return desktop_status()
    finally:
        with _desktop_lock:
            _desktop["busy"] = False


def desktop_stop(reason: str = "手动退出") -> dict:
    if not _desktop_transition.acquire(timeout=5):
        state = desktop_status()
        state["busy"] = True
        return state
    try:
        return _desktop_stop_locked(reason)
    finally:
        _desktop_transition.release()


def _desktop_stop_locked(reason: str) -> dict:
    with _desktop_lock:
        running = bool(_desktop["display"])
        _desktop["busy"] = True
    try:
        if not running:
            return desktop_status()
        log(f"[desktop] 关闭会话（{reason}）")
        with _desktop_lock:
            _desktop["display"] = ""
            _desktop["clients"] = 0
        stop_engine()
        _stop_xvnc()
        start_engine()          # 回到无头模式
        return desktop_status()
    finally:
        with _desktop_lock:
            _desktop["busy"] = False


def _desktop_watchdog() -> None:
    """没有人连着看且超过空闲阈值，就自动收掉会话，省内存。"""
    while True:
        time.sleep(20)
        try:
            with _desktop_lock:
                display = _desktop["display"]
                clients = _desktop["clients"]
                last = _desktop["lastSeen"]
                busy = _desktop.get("busy", False)
            if not display or clients > 0 or busy:
                continue
            if not _desktop_transition.acquire(blocking=False):
                continue
            try:
                if last and time.time() - last > DESKTOP_IDLE:
                    _desktop_stop_locked(f"空闲 {DESKTOP_IDLE}s")
            finally:
                _desktop_transition.release()
        except Exception as error:  # noqa: BLE001 - 看门狗不能死
            log(f"[desktop] watchdog 异常: {error!r}")


threading.Thread(target=_desktop_watchdog, name="desktop-watchdog", daemon=True).start()


def download_asset(url: str, target: Path, total: int) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": f"GhostDownloaderConsole/{VERSION}"})
    done = 0
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as stream:
        chunk = 1024 * 256
        while True:
            data = response.read(chunk)
            if not data:
                break
            stream.write(data)
            done += len(data)
            percent = 5 + int(60 * done / total) if total else 35
            set_update(state="downloading", progress=min(percent, 65),
                       message=f"下载中 … {done / 1048576:.1f}"
                               + (f" / {total / 1048576:.1f} MB" if total else " MB"))


def apply_update() -> None:
    snapshot = update_snapshot()
    url, version = snapshot.get("url") or "", snapshot.get("latest") or ""
    if not url or not version:
        set_update(state="failed", progress=0, message="没有可更新的版本，先点「检查更新」")
        return
    if snapshot["state"] not in ("idle", "done", "failed", "checking"):
        return

    work = PKGVAR / "update"
    new_dir = work / "gd.new"
    old_dir = GDDIR.parent / (GDDIR.name + ".old")
    tarball = work / "gd.tar.xz"
    previous_version = engine_version()

    try:
        set_update(state="downloading", progress=3, message=f"准备下载 {version} …", current=previous_version)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        download_asset(url, tarball, int(snapshot.get("size") or 0))

        set_update(state="verifying", progress=68, message="校验压缩包 …")
        with tarfile.open(tarball, "r:xz") as archive:
            names = archive.getnames()
            if "./Ghost-Downloader-3.bin" not in names and "Ghost-Downloader-3.bin" not in names:
                raise RuntimeError("压缩包里没有 Ghost-Downloader-3.bin")
            set_update(state="extracting", progress=72, message="解压运行时 …")
            shutil.rmtree(new_dir, ignore_errors=True)
            new_dir.mkdir(parents=True, exist_ok=True)
            try:
                archive.extractall(new_dir, filter="data")
            except TypeError:  # Python < 3.11.4 没有 filter 参数
                archive.extractall(new_dir)
        binary = new_dir / "Ghost-Downloader-3.bin"
        binary.chmod(0o755)
        if not binary.exists():
            raise RuntimeError("解压后缺少可执行文件")

        set_update(state="swapping", progress=84, message="替换运行时（停引擎）…")
        stop_engine()
        shutil.rmtree(old_dir, ignore_errors=True)
        if GDDIR.exists():
            GDDIR.rename(old_dir)
        new_dir.rename(GDDIR)
        marker = f"{APPVER}:{version}"
        try:
            (GDDIR / ".version").write_text(marker, encoding="utf-8")
        except OSError:
            pass

        set_update(state="restarting", progress=90, message="重启下载引擎 …")
        _ENGINE_VERSION.clear()
        if not start_engine():
            raise RuntimeError("新运行时启动失败")
        _ENGINE_VERSION.clear()
        running = engine_version()
        if version_key(running) < version_key(version):
            raise RuntimeError(f"引擎报告版本 {running}，与目标 {version} 不一致")

        # 只有新运行时真的跑起来了，才同步已安装的 payload；
        # 否则回滚后应用中心再启动会解压到坏包。
        try:
            PAYLOAD_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tarball, PAYLOAD_DIR / "gd.tar.xz")
            (PAYLOAD_DIR / "VERSION").write_text(version, encoding="utf-8")
        except OSError as error:
            log(f"[update] 同步 payload 失败（不影响当前运行）: {error!r}")

        set_update(state="done", progress=100, hasUpdate=False,
                   message=f"已更新到 {version}（原 {previous_version}）")
        shutil.rmtree(old_dir, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)  # 临时包不再需要（已同步进 payload）
    except Exception as error:  # noqa: BLE001 - 任何失败都要回滚并落日志
        log(f"[update] 失败: {error!r}")
        try:
            stop_engine()
            if old_dir.exists():
                shutil.rmtree(GDDIR, ignore_errors=True)
                old_dir.rename(GDDIR)
            _ENGINE_VERSION.clear()
            start_engine()
        except Exception as rollback_error:  # noqa: BLE001
            log(f"[update] 回滚失败: {rollback_error!r}")
        shutil.rmtree(work, ignore_errors=True)
        set_update(state="failed", progress=0, message=f"更新失败：{error}")


def start_update() -> dict:
    with _UPDATE_LOCK:
        if _UPDATE["state"] in ("downloading", "verifying", "extracting", "swapping", "restarting"):
            return dict(_UPDATE)
    threading.Thread(target=apply_update, name="gd-update", daemon=True).start()
    return update_snapshot()


def relax_permissions(task: dict) -> None:
    """下载完成后把产物改成 644/755：GD 自己以 700 落盘，否则文件管理器/Jellyfin 读不到。"""
    task_id = str(task.get("taskId") or "")
    if not task_id or task.get("status") != "completed" or task_id in _FIXED_TASKS:
        return
    _FIXED_TASKS.add(task_id)
    folder = Path(str(task.get("outputFolder") or ""))
    roots = available_roots()
    try:
        folder_r = folder.resolve()
        if not any(folder_r == root or root in folder_r.parents for root in roots):
            return          # 不在授权目录内，绝不动权限
        name = str(task.get("name") or "")
        target = (folder_r / name).resolve()
        if folder_r not in target.parents and target != folder_r:
            target = folder_r   # 任务名带 ../ 时退回目录本身
    except OSError:
        return
    if not target.exists():
        target = folder_r
    try:
        paths = [target, *target.rglob("*")] if target.is_dir() else [target]
    except OSError:
        return
    for path in paths:
        try:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        except OSError:
            continue


def engine_version() -> str:
    """运行时版本号（ghd --version → "ghd (Ghost Downloader) 4.6.5"），取不到就留空。"""
    if _ENGINE_VERSION:
        return _ENGINE_VERSION[0]
    try:
        proc = subprocess.run([GHD_CLI, "--version"], cwd=str(GHD_HOME), env=engine_env(current_display()),
                              capture_output=True, text=True, timeout=15)
        text = (proc.stdout or "").strip().splitlines()
        if text:
            _ENGINE_VERSION.append(text[0].rsplit(" ", 1)[-1])
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    return _ENGINE_VERSION[0] if _ENGINE_VERSION else ""


SETTING_SPEC: dict[str, dict] = {
    "downloadFolder": {"section": "GeneralDownload", "key": "DownloadFolder", "type": "folder"},
    "maxTasks": {"section": "GeneralDownload", "key": "MaxTaskNum", "type": "int", "min": 1, "max": 8},
    "blocks": {"section": "GeneralDownload", "key": "PreBlockNum", "type": "int", "min": 1, "max": 96},
    "speedLimitEnabled": {"section": "GeneralDownload", "key": "isSpeedLimitEnabled", "type": "bool"},
    "speedLimitMB": {"section": "GeneralDownload", "key": "SpeedLimitation", "type": "mbs"},
    "nameConflict": {"section": "GeneralDownload", "key": "NameConflict", "type": "enum",
                     "options": ["keepBoth", "overwrite"]},
    "preserveMtime": {"section": "GeneralDownload", "key": "PreserveLastModified", "type": "bool"},
    "verifySsl": {"section": "GeneralDownload", "key": "shouldVerifySsl", "type": "bool"},
}
CONSOLE_DEFAULTS = {"pollSeconds": 2, "autoRefreshRoots": True}


def load_gd_config() -> dict:
    try:
        data = json.loads(USER_CONFIG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def console_settings() -> dict:
    console = dict(CONSOLE_DEFAULTS)
    try:
        stored = json.loads(CONSOLE_CONFIG.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            console.update({k: v for k, v in stored.items() if k in CONSOLE_DEFAULTS})
    except (OSError, ValueError):
        pass
    return console


def read_settings() -> dict:
    general = load_gd_config().get("GeneralDownload") or {}
    gd = {
        "downloadFolder": str(general.get("DownloadFolder") or ""),
        "maxTasks": int(general.get("MaxTaskNum") or 3),
        "blocks": int(general.get("PreBlockNum") or 8),
        "speedLimitEnabled": bool(general.get("isSpeedLimitEnabled")),
        "speedLimitMB": round((int(general.get("SpeedLimitation") or 0) or 4194304) / 1048576, 1),
        "nameConflict": str(general.get("NameConflict") or "keepBoth"),
        "preserveMtime": bool(general.get("PreserveLastModified")),
        "verifySsl": bool(general.get("shouldVerifySsl")),
    }
    return {"gd": gd, "console": console_settings(),
            "meta": {"engineVersion": engine_version(), "appVersion": VERSION,
                     "roots": [str(root) for root in available_roots()],
                     "configPath": str(USER_CONFIG)}}


def coerce_setting(name: str, value) -> object:
    spec = SETTING_SPEC[name]
    kind = spec["type"]
    if kind == "bool":
        if not isinstance(value, bool):
            raise GHDError(f"{name} 需要 true/false")
        return value
    if kind == "int":
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise GHDError(f"{name} 需要整数") from None
        if not spec["min"] <= number <= spec["max"]:
            raise GHDError(f"{name} 需要在 {spec['min']}–{spec['max']} 之间")
        return number
    if kind == "mbs":
        try:
            mbs = float(value)
        except (TypeError, ValueError):
            raise GHDError("限速需要数字（MB/s）") from None
        if not 0.1 <= mbs <= 1024:
            raise GHDError("限速需要在 0.1–1024 MB/s 之间")
        return int(mbs * 1048576)
    if kind == "enum":
        if value not in spec["options"]:
            raise GHDError(f"{name} 只能取 {spec['options']}")
        return value
    if kind == "folder":
        return str(resolve_folder(str(value)))
    raise GHDError(f"未知设置 {name}")


def save_settings(body: dict) -> dict:
    incoming = body.get("gd")
    console_incoming = body.get("console")
    if incoming is not None and not isinstance(incoming, dict):
        raise GHDError("gd 需要是对象")
    if console_incoming is not None and not isinstance(console_incoming, dict):
        raise GHDError("console 需要是对象")

    config = load_gd_config()
    general = config.setdefault("GeneralDownload", {})
    changed: list[str] = []
    pending: list[dict] = []
    for name, raw in (incoming or {}).items():
        if name not in SETTING_SPEC:
            continue
        spec = SETTING_SPEC[name]
        value = coerce_setting(name, raw)
        if general.get(spec["key"]) != value:
            changed.append(name)
        pending.append({"section": spec["section"], "key": spec["key"], "value": value})

    needs_restart = bool(changed)
    backup = None
    write_error = None
    if pending:
        if needs_restart:
            stop_engine()          # GD 退出时会回写配置，先停再写
        try:
            if USER_CONFIG.exists():
                backup = USER_CONFIG.with_suffix(".json.bak")
                try:
                    shutil.copyfile(USER_CONFIG, backup)
                except OSError:
                    backup = None
            for item in pending:
                config.setdefault(item["section"], {})[item["key"]] = item["value"]
            USER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
            tmp = USER_CONFIG.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(config, ensure_ascii=False, indent=4), encoding="utf-8")
            os.replace(tmp, USER_CONFIG)
        except OSError as error:
            write_error = error
            log(f"[settings] 写配置失败: {error!r}")

    if console_incoming:
        console = console_settings()
        for key, value in console_incoming.items():
            if key not in CONSOLE_DEFAULTS:
                continue
            if key == "pollSeconds":
                try:
                    seconds = int(value)
                except (TypeError, ValueError):
                    raise GHDError("刷新间隔需要整数") from None
                console[key] = max(1, min(30, seconds))
            else:
                console[key] = bool(value)
        CONSOLE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONSOLE_CONFIG.write_text(json.dumps(console, ensure_ascii=False, indent=2), encoding="utf-8")

    # 只要停过引擎（无论写配置成功与否）就必须拉回来，否则下载会一直停摆
    restarted = False
    warning = ""
    if needs_restart:
        restarted = start_engine()
        if not restarted:
            warning = "下载引擎没起来，请在应用中心把应用重启一次"
    if write_error is not None:
        _ENGINE_VERSION.clear()
        raise GHDError(f"写入配置失败：{write_error}")
    _ENGINE_VERSION.clear()
    return {"changed": changed, "restarted": restarted, "warning": warning,
            "backup": str(backup) if backup else "", "settings": read_settings()}


def overview() -> dict:
    alive = daemon_alive()
    data: dict = {
        "version": VERSION,
        "engineVersion": engine_version(),
        "update": update_snapshot(),
        "daemon": {"running": alive},
        "downloadDir": str(default_download_dir()),
        "allowedRoots": [str(root) for root in available_roots()],
        "rootsSource": {
            "share": os.environ.get("TRIM_DATA_SHARE_PATHS", ""),
            "authorized": os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS", ""),
        },
        "tasks": [],
    }
    if not alive:
        data["warning"] = "下载引擎未运行：请在飞牛应用中心把「Ghost 下载器」启动一次"
        return data
    try:
        data["tasks"] = run_ghd(["tasks"], timeout=20) or []
        for task in data["tasks"]:
            if isinstance(task, dict):
                relax_permissions(task)
    except GHDError as error:
        data["warning"] = str(error)
    return data


def do_add(body: dict) -> dict:
    if not daemon_alive():
        raise GHDError("下载引擎未运行，请先在应用中心启动应用")
    urls = body.get("urls")
    if isinstance(body.get("url"), str):
        urls = [body["url"]]
    if not isinstance(urls, list):
        raise GHDError("缺少 URL")
    urls = [str(url).strip() for url in urls if str(url).strip()]
    if not urls:
        raise GHDError("缺少 URL")
    if len(urls) > 20:
        raise GHDError("一次最多添加 20 个链接")
    for url in urls:
        if len(url) > 4096 or any(ch in url for ch in "\r\n\x00"):
            raise GHDError("链接格式不合法")
    folder = resolve_folder(body.get("folder"))
    result = run_ghd(["add", *urls, "-o", str(folder)], timeout=300) or []
    added = [item for item in result if isinstance(item, dict) and item.get("taskId")]
    failed = [item for item in result if isinstance(item, dict) and item.get("error")]
    return {"added": added, "failed": failed, "folder": str(folder)}


def do_action(body: dict) -> dict:
    if not daemon_alive():
        raise GHDError("下载引擎未运行，请先在应用中心启动应用")
    action = body.get("action")
    if action not in ("pause", "start", "remove"):
        raise GHDError("未知操作")
    ids = body.get("ids")
    if not isinstance(ids, list):
        raise GHDError("缺少任务 ID")
    ids = [str(task_id) for task_id in ids]
    if not ids or len(ids) > 50:
        raise GHDError("任务数量不合法")
    for task_id in ids:
        if not TASK_ID_RE.match(task_id):
            raise GHDError("任务 ID 格式不合法")
    args = [action, *ids]
    if action == "remove" and body.get("deleteFiles"):
        args.append("--delete-files")
    run_ghd(args, timeout=60)
    return {"action": action, "ids": ids}


WS_GUID_BYTES = WS_GUID.encode()


_FILE_CACHE: dict[str, tuple[float, bytes, str]] = {}
_FILE_CACHE_LOCK = threading.Lock()


def _cached_file(path: Path):
    """返回 (bytes, etag)；文件不存在返回 (None, "")。小文件常驻内存，避免每次读盘。"""
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, ""
    with _FILE_CACHE_LOCK:
        hit = _FILE_CACHE.get(key)
        if hit and hit[0] == mtime:
            return hit[1], hit[2]
    try:
        data = path.read_bytes()
    except OSError:
        return None, ""
    etag = '"%s"' % hashlib.md5(data).hexdigest()[:16]
    with _FILE_CACHE_LOCK:
        if len(_FILE_CACHE) > 512:
            _FILE_CACHE.clear()
        _FILE_CACHE[key] = (mtime, data, etag)
    return data, etag


def _ws_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header += length.to_bytes(2, "big")
    else:
        header.append(127)
        header += length.to_bytes(8, "big")
    return bytes(header) + payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"GhostDownloaderConsole/{VERSION}"
    sys_version = ""

    # ---- 基础设施 ----
    def log_message(self, fmt, *args):  # noqa: A003 - 基类签名
        # Unix Socket 下 client_address 是空串，基类 address_string() 会抛 IndexError
        peer = "-"
        if isinstance(self.client_address, tuple) and self.client_address:
            peer = str(self.client_address[0])
        try:
            log(f"{peer} {fmt % args}")
        except Exception:  # noqa: BLE001 - 日志绝不能影响响应
            pass

    def route_path(self) -> str:
        path = self.path.split("?", 1)[0]
        if PREFIX and path.startswith(PREFIX):
            path = path[len(PREFIX):] or "/"
        return path or "/"

    def send_json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path: Path, cache_seconds: int = 0) -> None:
        data, etag_file = _cached_file(path)
        if data is None:
            self.send_json({"ok": False, "error": "文件不存在"}, 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".png": "image/png",
            ".svg": "image/svg+xml",
        }.get(path.suffix, "application/octet-stream")
        etag = etag_file
        if cache_seconds and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", f"public, max-age={cache_seconds}")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control",
                         f"public, max-age={cache_seconds}" if cache_seconds else "no-store")
        if cache_seconds:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(data)

    def authorized(self) -> bool:
        if DEV_MODE:
            return True
        return bool((self.headers.get("X-Trim-Userid") or "").strip())

    def same_origin(self) -> bool:
        """挡住跨站请求（CSRF）。

        只信 Sec-Fetch-Site：浏览器明确说 cross-site 才拒绝。飞牛的 trim_http_cgi
        网关会把请求重写成一条本地请求再转给应用，Sec-Fetch-* 会被剥掉、Host 也可能
        被改写，此时 Origin 与 Host 天然对不上；早先按 Origin==Host 兜底，结果网关
        转发的所有 POST（加任务、存设置、检查更新）都被判成跨站而 403。
        没有 Sec-Fetch-Site 时不再用 Origin/Host 猜，交给网关鉴权（X-Trim-Userid）
        兜底；另外控制台 POST 一律 Content-Type: application/json，跨站会先触发
        预检（OPTIONS 未实现），本身也构不成简单请求。
        """
        global _ORIGIN_PROBE_LOGGED
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site:
            if site not in ("same-origin", "same-site", "none"):
                log(f"[csrf] 拒绝 {self.command} {self.path}: Sec-Fetch-Site={site}")
                return False
            return True
        if not _ORIGIN_PROBE_LOGGED:
            _ORIGIN_PROBE_LOGGED = True
            log(f"[csrf] 网关未转发 Sec-Fetch-Site；origin={self.headers.get('Origin')!r} "
                f"host={self.headers.get('Host')!r} referer={self.headers.get('Referer')!r}")
        return True

    def read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 256 * 1024:
            raise GHDError("请求体过大")
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise GHDError("请求体不是合法 JSON") from None
        if not isinstance(body, dict):
            raise GHDError("请求体必须是对象")
        return body

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802 - 基类签名
        path = self.route_path()
        if not self.same_origin():
            self.send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
            return
        if not self.authorized():
            self.send_json({"ok": False, "error": "未登录"}, 401)
            return
        try:
            if path == "/desktop/ws":
                self.handleWebSocket()
                return
            if path in ("/", "/index.html"):
                self.send_file(WEBROOT / "index.html")
            elif path in ("/desktop", "/desktop/"):
                self.send_file(WEBROOT / "desktop.html")
            elif path.startswith("/novnc/"):
                candidate = (WEBROOT / "novnc" / path[len("/novnc/"):]).resolve()
                root = (WEBROOT / "novnc").resolve()
                if root == candidate or root in candidate.parents:
                    self.send_file(candidate, cache_seconds=86400)
                else:
                    self.send_json({"ok": False, "error": "路径不合法"}, 400)
            elif path == "/api/desktop":
                # 桌面页会轮询这里，当作心跳，避免刚打开就被空闲回收
                with _desktop_lock:
                    if _desktop["display"]:
                        _desktop["lastSeen"] = time.time()
                state = desktop_status()
                self.send_json({"ok": True, "data": {**state, "available": state["running"]}})
            elif path == "/api/overview":
                self.send_json({"ok": True, "data": overview()})
            elif path == "/api/settings":
                self.send_json({"ok": True, "data": read_settings()})
            elif path == "/api/folders":
                self.send_json({"ok": True, "data": {
                    "default": str(available_roots()[0]),
                    "roots": [str(root) for root in available_roots()],
                }})
            elif path == "/api/update":
                self.send_json({"ok": True, "data": update_snapshot()})
            elif path == "/api/logs":
                self.send_json({"ok": True, "data": {"log": tail_log()}})
            elif path.startswith("/static/"):
                candidate = (WEBROOT / path[len("/static/"):]).resolve()
                if WEBROOT.resolve() in candidate.parents:
                    self.send_file(candidate)
                else:
                    self.send_json({"ok": False, "error": "路径不合法"}, 400)
            else:
                self.send_json({"ok": False, "error": "接口不存在"}, 404)
        except GHDError as error:
            self.send_json({"ok": False, "error": str(error)}, 400)
        except Exception as error:  # noqa: BLE001 - 兜底，避免服务被单次请求打挂
            log(f"GET {path} 异常: {error!r}")
            self.send_json({"ok": False, "error": "服务内部错误，请查看引擎日志"}, 500)

    # ---- WebSocket → VNC ----
    def handleWebSocket(self) -> None:
        if not self.same_origin():
            self.send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
            return
        if not self.authorized():
            self.send_json({"ok": False, "error": "未登录"}, 401)
            return
        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if not key or upgrade != "websocket":
            self.send_json({"ok": False, "error": "需要 WebSocket 升级请求"}, 400)
            return
        if not current_display():
            self.send_json({"ok": False, "error": "桌面会话未启动，请回控制台点「桌面界面」"}, 503)
            return
        # 会话正在启动时等一会儿，别把刚打开页面的连接直接顶掉
        deadline = time.time() + 15
        upstream = None
        while time.time() < deadline:
            try:
                upstream = socket.create_connection((VNC_HOST, VNC_PORT), timeout=5)
                break
            except OSError:
                time.sleep(0.5)
        if upstream is None:
            self.send_json({"ok": False, "error": "桌面服务还没就绪（Xvnc 未监听）"}, 503)
            return
        accept = base64.b64encode(hashlib.sha1(key.encode() + WS_GUID_BYTES).digest()).decode()
        try:
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode())
            self.wfile.flush()
        except OSError:
            upstream.close()
            return
        self.close_connection = True
        with _desktop_lock:
            _desktop["clients"] += 1
            _desktop["lastSeen"] = time.time()
        lock = threading.Lock()
        alive = threading.Event()
        alive.set()

        def pump_upstream() -> None:
            try:
                upstream.settimeout(1.0)
                while alive.is_set():
                    try:
                        chunk = upstream.recv(65536)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    with lock:
                        self.wfile.write(_ws_frame(0x2, chunk))
                        self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                alive.clear()

        reader = threading.Thread(target=pump_upstream, daemon=True)
        reader.start()
        try:
            self.connection.settimeout(None)
            while alive.is_set():
                frame = self.readWsFrame()
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    with lock:
                        self.wfile.write(_ws_frame(0xA, payload))
                        self.wfile.flush()
                    continue
                if opcode in (0x0, 0x1, 0x2) and payload:
                    upstream.sendall(payload)
        except (OSError, ValueError):
            pass
        finally:
            alive.clear()
            with _desktop_lock:
                _desktop["clients"] = max(0, _desktop["clients"] - 1)
                _desktop["lastSeen"] = time.time()
            try:
                upstream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            upstream.close()

    MAX_WS_FRAME = 1024 * 1024   # RFB 客户端→服务端的键鼠/剪贴板帧远小于 1 MB

    def readWsFrame(self):
        header = self.rfile.read(2)
        if not header or len(header) < 2:
            return None
        first, second = header[0], header[1]
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = int.from_bytes(self.rfile.read(2), "big")
        elif length == 127:
            length = int.from_bytes(self.rfile.read(8), "big")
        # 先卡上限再读：否则客户端声明 2^63 长度会让我们一直读到 OOM
        if length > self.MAX_WS_FRAME:
            log(f"[ws] 拒绝超长帧 {length} 字节")
            return None
        if opcode >= 0x8 and not masked:
            return None
        mask = self.rfile.read(4) if masked else b"\x00\x00\x00\x00"
        payload = self.rfile.read(length) if length else b""
        if len(payload) < length:
            return None
        if masked:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        return opcode, payload

    def do_POST(self):  # noqa: N802 - 基类签名
        path = self.route_path()
        if not self.same_origin():
            self.send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
            return
        if not self.authorized():
            self.send_json({"ok": False, "error": "未登录"}, 401)
            return
        try:
            body = self.read_body()
            if path == "/api/add":
                self.send_json({"ok": True, "data": do_add(body)})
            elif path == "/api/action":
                self.send_json({"ok": True, "data": do_action(body)})
            elif path == "/api/desktop/start":
                self.send_json({"ok": True, "data": desktop_start_async(
                    body.get("width"), body.get("height"))})
            elif path == "/api/desktop/resize":
                self.send_json({"ok": True, "data": desktop_start_async(
                    body.get("width"), body.get("height"))})
            elif path == "/api/desktop/stop":
                _run_desktop_transition(_desktop_stop_locked, "界面请求")
                out = desktop_status()
                out["busy"] = True
                self.send_json({"ok": True, "data": out})
            elif path == "/api/settings":
                self.send_json({"ok": True, "data": save_settings(body)})
            elif path == "/api/update/check":
                self.send_json({"ok": True, "data": check_update()})
            elif path == "/api/update/apply":
                self.send_json({"ok": True, "data": start_update()})
            else:
                self.send_json({"ok": False, "error": "接口不存在"}, 404)
        except GHDError as error:
            self.send_json({"ok": False, "error": str(error)}, 400)
        except Exception as error:  # noqa: BLE001
            log(f"POST {path} 异常: {error!r}")
            self.send_json({"ok": False, "error": "服务内部错误，请查看引擎日志"}, 500)


class Server(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 256   # 默认 5 太小：静态资源并发时连接会被丢弃


def main() -> int:
    socket_path = sys.argv[1] if len(sys.argv) > 1 else f"{APPDEST}/app.sock"
    Path(socket_path).parent.mkdir(parents=True, exist_ok=True)
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    server = Server(socket_path, Handler)
    os.chmod(socket_path, 0o660)
    log(f"console listening on {socket_path} (prefix {PREFIX}, dev={DEV_MODE})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
