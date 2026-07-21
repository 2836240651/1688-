#!/usr/bin/env python3
"""有头浏览器打开 1688 登录页，等待人工登录后保存 Cookie。

用法：
  python alibaba_1688_login.py
  python alibaba_1688_login.py --probe-url "https://detail.1688.com/offer/xxx.html"

输出（本地，勿提交 git）：
  exports/cookies/1688.cookie.txt
  exports/cookies/1688.storage.json
  exports/cookies/1688.login.status.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
COOKIE_DIR = ROOT / "exports" / "cookies"

# ---------- Chrome User Data 目录 ----------
# 默认使用本机真实 Chrome 数据目录，确保用的是你日常能正常访问 1688 的浏览器。
# 可通过环境变量 ALIBABA_1688_PROFILE_DIR 覆盖。
_DEFAULT_CHROME_USER_DATA = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data"
)
PROFILE_DIR = Path(
    os.environ.get("ALIBABA_1688_PROFILE_DIR", str(_DEFAULT_CHROME_USER_DATA))
).resolve()
# Chrome profile 名（Default / Profile 1 / …）
CHROME_PROFILE_NAME = os.environ.get("ALIBABA_1688_CHROME_PROFILE", "Default")
# 独立调试资料目录：日常 Chrome 已占用真实 User Data 时，用此目录保证 --remote-debugging-port 生效
DEDICATED_CDP_PROFILE = Path(
    os.environ.get(
        "ALIBABA_1688_CDP_PROFILE_DIR",
        str(COOKIE_DIR / "chrome-cdp-profile"),
    )
).resolve()
COOKIE_TXT = COOKIE_DIR / "1688.cookie.txt"
STORAGE_JSON = COOKIE_DIR / "1688.storage.json"
STATUS_JSON = COOKIE_DIR / "1688.login.status.json"
CONFIRM_FILE = COOKIE_DIR / "1688.login.confirm"
CANCEL_FILE = COOKIE_DIR / "1688.login.cancel"
CAPTCHA_CONFIRM_FILE = COOKIE_DIR / "1688.captcha.confirm"
FETCH_CANCEL_FILE = COOKIE_DIR / "1688.fetch.cancel"
FETCH_GEN_FILE = COOKIE_DIR / "1688.fetch.gen"
FETCH_STATUS_JSON = COOKIE_DIR / "1688.fetch.status.json"
LOGIN_LOG = COOKIE_DIR / "1688.login.log"

STEALTH_INIT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = window.chrome || { runtime: {} };
"""

CHROME_EXE_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)
EDGE_EXE_CANDIDATES = (Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),)

_system_browser_proc: subprocess.Popen | None = None

LOGIN_URL = "https://login.1688.com/member/signin.htm?Done=https://www.1688.com/"
PROBE_URL_DEFAULT = "https://detail.1688.com/offer/735580842917.html"
LOGIN_COOKIE_MARKERS = {"lid", "unb", "cookie2", "_nk_", "sgcookie", "cna"}
DETAIL_DOMAINS = (".1688.com", "1688.com", "detail.1688.com")
LOGIN_URL_MARKERS = ("login.taobao.com", "login.1688.com/member/signin")
CAPTCHA_URL_MARKERS = ("_____tmd_____", "/punish", "x5secdata")


def is_captcha_redirect(url: str) -> bool:
    u = (url or "").lower()
    return any(m in u for m in CAPTCHA_URL_MARKERS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_line(message: str) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{_now_iso()}] {message}\n"
    with LOGIN_LOG.open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(message, flush=True)


def write_status(state: str, message: str = "", **extra: Any) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": state,
        "message": message,
        "updated_at": _now_iso(),
        **extra,
    }
    STATUS_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_status() -> dict:
    if not STATUS_JSON.is_file():
        return {"state": "idle", "message": "", "updated_at": None, "session_id": None}
    try:
        return json.loads(STATUS_JSON.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"state": "error", "message": "status 文件损坏", "session_id": None}


def resolve_session_id(session_id: str | None = None) -> str:
    if session_id:
        return session_id
    st = read_status()
    if st.get("session_id"):
        return str(st["session_id"])
    return str(uuid.uuid4())


def request_captcha_confirm() -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    CAPTCHA_CONFIRM_FILE.write_text(_now_iso(), encoding="utf-8")


def consume_captcha_confirm() -> bool:
    if CAPTCHA_CONFIRM_FILE.is_file():
        CAPTCHA_CONFIRM_FILE.unlink(missing_ok=True)
        return True
    return False


def reset_captcha_confirm() -> None:
    CAPTCHA_CONFIRM_FILE.unlink(missing_ok=True)


def request_fetch_cancel() -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    FETCH_CANCEL_FILE.write_text(_now_iso(), encoding="utf-8")


def consume_fetch_cancel() -> bool:
    if FETCH_CANCEL_FILE.is_file():
        FETCH_CANCEL_FILE.unlink(missing_ok=True)
        return True
    return False


def reset_fetch_cancel() -> None:
    FETCH_CANCEL_FILE.unlink(missing_ok=True)


def set_fetch_generation(gen: int) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    FETCH_GEN_FILE.write_text(str(int(gen)), encoding="utf-8")


def get_fetch_generation() -> int:
    if not FETCH_GEN_FILE.is_file():
        return 0
    try:
        return int(FETCH_GEN_FILE.read_text(encoding="utf-8").strip() or "0")
    except ValueError:
        return 0


def write_fetch_status(
    state: str,
    message: str = "",
    *,
    expected_generation: int | None = None,
    **extra: Any,
) -> bool:
    """写入采集状态。若指定 expected_generation 且已过期，则跳过写入（防旧任务覆盖新任务）。"""
    if expected_generation is not None and get_fetch_generation() != expected_generation:
        log_line(
            f"skip fetch status write state={state} stale gen={expected_generation} "
            f"current={get_fetch_generation()}"
        )
        return False
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"state": state, "message": message, "updated_at": _now_iso(), **extra}
    if expected_generation is not None:
        payload["generation"] = expected_generation
    FETCH_STATUS_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def read_fetch_status() -> dict[str, Any]:
    if not FETCH_STATUS_JSON.is_file():
        return {"state": "idle", "message": ""}
    try:
        return json.loads(FETCH_STATUS_JSON.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"state": "idle", "message": ""}


def _browser_channels() -> list[str | None]:
    preferred = os.environ.get("ALIBABA_1688_BROWSER_CHANNEL", "chrome").strip().lower()
    order: list[str | None] = []
    if preferred in ("chrome", "msedge", "chromium"):
        order.append(None if preferred == "chromium" else preferred)
    for ch in ("chrome", "msedge"):
        if ch not in order:
            order.append(ch)
    if None not in order:
        order.append(None)
    return order


def _persistent_context_kwargs(*, headless: bool) -> dict[str, Any]:
    return {
        "headless": headless,
        "locale": "zh-CN",
        "viewport": {"width": 1320, "height": 900},
        "args": ["--disable-blink-features=AutomationControlled"],
        "ignore_default_args": ["--enable-automation", "--no-sandbox"],
    }


def find_system_browser() -> tuple[Path, str]:
    custom = os.environ.get("ALIBABA_1688_BROWSER_PATH", "").strip()
    if custom:
        path = Path(custom)
        if path.is_file():
            return path, "custom"
        raise FileNotFoundError(f"ALIBABA_1688_BROWSER_PATH 不存在: {custom}")

    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe"
    for path in (*CHROME_EXE_CANDIDATES, local):
        if path.is_file():
            return path, "chrome"
    for path in EDGE_EXE_CANDIDATES:
        if path.is_file():
            return path, "edge"
    raise FileNotFoundError(
        "未找到本机 Chrome/Edge。请安装 Google Chrome，或设置环境变量 ALIBABA_1688_BROWSER_PATH"
    )


def _profile_locked() -> bool:
    lock = PROFILE_DIR / "SingletonLock"
    lock2 = PROFILE_DIR / "lockfile"
    if lock.exists() or lock2.exists():
        return True
    if _system_browser_proc is not None and _system_browser_proc.poll() is None:
        return True
    return False


def wait_profile_unlock(*, timeout_sec: float = 120.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _system_browser_proc is not None and _system_browser_proc.poll() is not None:
            break
        if not _profile_locked():
            time.sleep(0.8)
            if not _profile_locked():
                return True
        time.sleep(1.0)
    return not _profile_locked()


CDP_PORT = int(os.environ.get("ALIBABA_1688_CDP_PORT", "9223"))
CDP_HOST = "127.0.0.1"


def is_cdp_port_open(*, timeout_sec: float = 0.8) -> bool:
    sock = socket.socket()
    sock.settimeout(timeout_sec)
    try:
        return sock.connect_ex((CDP_HOST, CDP_PORT)) == 0
    finally:
        sock.close()


def wait_cdp_ready(*, timeout_sec: float = 8.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if is_cdp_port_open(timeout_sec=0.8):
            return True
        time.sleep(0.5)
    return False


def _cdp_http_json(path: str, *, method: str = "GET", timeout: float = 10.0) -> Any:
    import urllib.error
    import urllib.request

    url = f"http://{CDP_HOST}:{CDP_PORT}{path}"
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        if not raw:
            raise
    return json.loads(raw) if raw.strip() else {}


def _cdp_browser_ws_url() -> str:
    try:
        info = _cdp_http_json("/json/version")
        ws_url = str(info.get("webSocketDebuggerUrl") or "")
    except Exception as exc:
        raise RuntimeError(
            f"无法连接 Chrome DevTools (port {CDP_PORT})。"
            "请确认 Chrome 仍在运行，且是由本工具带调试口启动的。"
        ) from exc
    if not ws_url:
        raise RuntimeError(f"CDP /json/version 未返回 webSocketDebuggerUrl (port {CDP_PORT})")
    return ws_url


def _cdp_call(ws: Any, method: str, params: dict | None = None, *, msg_id: int = 1) -> dict:
    payload: dict[str, Any] = {"id": msg_id, "method": method}
    if params is not None:
        payload["params"] = params
    ws.send(json.dumps(payload))
    while True:
        data = json.loads(ws.recv())
        if data.get("id") == msg_id:
            if data.get("error"):
                raise RuntimeError(f"CDP {method} 失败: {data['error']}")
            return data
        # 忽略事件推送


def _offer_id_from_url(url: str) -> str | None:
    m = re.search(r"offer/(\d+)", url or "", re.I)
    return m.group(1) if m else None


def list_cdp_tabs() -> list[dict[str, Any]]:
    try:
        tabs = _cdp_http_json("/json/list")
    except Exception:
        return []
    if not isinstance(tabs, list):
        return []
    return [t for t in tabs if isinstance(t, dict)]


def find_existing_tab_for_url(url: str) -> dict[str, Any] | None:
    """优先复用已打开的同商品/同 URL 标签，避免新开页再次触发验证码。"""
    offer_id = _offer_id_from_url(url)
    url_norm = (url or "").rstrip("/")
    exact: dict[str, Any] | None = None
    by_offer: dict[str, Any] | None = None
    by_id_loose: dict[str, Any] | None = None
    for t in list_cdp_tabs():
        tab_type = str(t.get("type") or "page")
        if tab_type not in ("page", "iframe"):
            continue
        if not t.get("webSocketDebuggerUrl"):
            continue
        tab_url = str(t.get("url") or "")
        tab_norm = tab_url.rstrip("/")
        if url_norm and (tab_norm == url_norm or url_norm in tab_url or tab_norm in url_norm):
            exact = t
            break
        if offer_id and f"offer/{offer_id}" in tab_url and by_offer is None:
            by_offer = t
        # 验证码/punish 页常把 offerId 嵌在 query 里，不含 offer/ 路径
        if offer_id and offer_id in tab_url and "1688" in tab_url.lower() and by_id_loose is None:
            by_id_loose = t
    return exact or by_offer or by_id_loose


def get_tab_by_id(tab_id: str | None) -> dict[str, Any] | None:
    if not tab_id:
        return None
    for t in list_cdp_tabs():
        if str(t.get("id") or "") == str(tab_id) and t.get("webSocketDebuggerUrl"):
            return t
    return None


def open_tab_via_cdp(url: str) -> dict[str, Any]:
    """在已运行且暴露调试口的 Chrome 中打开新标签（不 Popen 新进程）。"""
    import urllib.parse

    # 优先 Target.createTarget：传原始 URL，避免 /json/new 过度编码导致 1688 404
    try:
        ws = _cdp_ws_connect(_cdp_browser_ws_url(), timeout=15)
        try:
            result = _cdp_call(ws, "Target.createTarget", {"url": url}, msg_id=1)
            target_id = result.get("result", {}).get("targetId")
            if target_id:
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    for t in list_cdp_tabs():
                        if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                            log_line(f"CDP open tab via Target.createTarget id={target_id}")
                            return t
                    time.sleep(0.25)
                return {"id": target_id, "url": url}
        finally:
            ws.close()
    except Exception as exc:
        log_line(f"Target.createTarget failed, fallback /json/new: {exc}")

    # /json/new：保留 URL 结构字符，切勿 quote(safe="") 把 :// 编掉（会打开成错误页）
    encoded = urllib.parse.quote(url, safe=":/?&=%#")
    tab = _cdp_http_json(f"/json/new?{encoded}", method="PUT")
    if isinstance(tab, dict) and tab.get("webSocketDebuggerUrl"):
        log_line(f"CDP open tab via /json/new id={tab.get('id')} final={str(tab.get('url') or '')[:100]}")
        return tab
    raise RuntimeError(f"无法通过 CDP 打开标签: {url}")


def navigate_page_via_cdp(
    url: str,
    *,
    preferred_tab_id: str | None = None,
    wait_sec: float = 2.0,
) -> dict[str, Any]:
    """在已有标签上 Page.navigate（优先 about:blank），比 /json/new 更稳。"""
    tab: dict[str, Any] | None = get_tab_by_id(preferred_tab_id) if preferred_tab_id else None
    if not tab:
        blank: dict[str, Any] | None = None
        any_page: dict[str, Any] | None = None
        for t in list_cdp_tabs():
            if not t.get("webSocketDebuggerUrl"):
                continue
            if str(t.get("type") or "page") not in ("page", "iframe"):
                continue
            tu = str(t.get("url") or "")
            if tu.startswith("about:blank") and blank is None:
                blank = t
            if any_page is None:
                any_page = t
        tab = blank or any_page
    if not tab:
        tab = open_tab_via_cdp("about:blank")

    ws_url = str(tab.get("webSocketDebuggerUrl") or "")
    if not ws_url:
        raise RuntimeError("navigate_page_via_cdp: 无 webSocketDebuggerUrl")

    ws = _cdp_ws_connect(ws_url, timeout=30)
    try:
        _cdp_call(ws, "Page.enable", msg_id=1)
        _cdp_call(ws, "Page.navigate", {"url": url}, msg_id=2)
        deadline = time.time() + max(wait_sec, 1.0) + 10.0
        while time.time() < deadline:
            try:
                raw = ws.recv()
            except Exception:
                break
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if ev.get("method") in ("Page.loadEventFired", "Page.frameStoppedLoading"):
                break
        time.sleep(min(wait_sec, 1.5))
    finally:
        try:
            ws.close()
        except Exception:
            pass

    tid = str(tab.get("id") or "")
    refreshed = get_tab_by_id(tid) if tid else None
    final = refreshed or tab
    log_line(
        f"CDP navigate tab={tid} -> {url[:100]} "
        f"now={str(final.get('url') or '')[:100]}"
    )
    return final


def close_tab_via_cdp(tab_id: str) -> None:
    if not tab_id:
        return
    try:
        _cdp_http_json(f"/json/close/{tab_id}", method="GET", timeout=5.0)
        log_line(f"CDP closed tab id={tab_id}")
    except Exception as exc:
        log_line(f"CDP close tab failed id={tab_id}: {exc}")


def _chrome_process_running() -> bool:
    """本机是否已有 chrome.exe（含未带调试口的日常实例）。"""
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
            text=True,
            errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "chrome.exe" in out.lower()
    except Exception:
        return _profile_locked()


def _launch_chrome_args(
    exe: Path,
    url: str,
    *,
    user_data_dir: Path | None,
    profile_directory: str | None,
) -> list[str]:
    args = [
        str(exe),
        f"--remote-debugging-port={CDP_PORT}",
        # Chrome 111+：无此参数时 websocket-client 连 CDP 会 403，导致 Cookie 注入/读页失败
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-features=TranslateUI",
    ]
    if user_data_dir is not None:
        user_data_dir.mkdir(parents=True, exist_ok=True)
        args.append(f"--user-data-dir={user_data_dir}")
    if profile_directory:
        args.append(f"--profile-directory={profile_directory}")
    args.append(url or "about:blank")
    return args


def _cookies_from_storage_json() -> list[dict[str, Any]]:
    if not STORAGE_JSON.is_file():
        return []
    try:
        data = json.loads(STORAGE_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    out: list[dict[str, Any]] = []
    for c in data.get("cookies") or []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        item: dict[str, Any] = {
            "name": str(c.get("name")),
            "value": str(c.get("value") or ""),
            "domain": str(c.get("domain") or ".1688.com"),
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
            "sameSite": _normalize_samesite(c.get("sameSite")),
        }
        exp = c.get("expires")
        try:
            exp_f = float(exp) if exp is not None else -1.0
        except (TypeError, ValueError):
            exp_f = -1.0
        if exp_f > 0:
            item["expires"] = exp_f
        out.append(item)
    return out


def _cookies_from_header_multidomain(header: str) -> list[dict[str, Any]]:
    """Cookie header 无 domain 时，写入 1688/taobao/alibaba 三域以保证 SSO。"""
    out: list[dict[str, Any]] = []
    for part in (header or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if not name:
            continue
        for domain in (".1688.com", ".taobao.com", ".alibaba.com"):
            out.append(
                {
                    "name": name,
                    "value": value.strip(),
                    "domain": domain,
                    "path": "/",
                    "secure": True,
                    "httpOnly": False,
                    "sameSite": "Lax",
                }
            )
    return out


def _load_inject_cookie_payload() -> list[dict[str, Any]]:
    """构造 CDP Network.setCookies 载荷：优先多域 storage，否则用 cookie header 扩域。"""
    storage = _cookies_from_storage_json()
    domains = {str(c.get("domain") or "") for c in storage}
    has_sso_domain = any(("taobao" in d or "alibaba" in d) for d in domains)

    header = ""
    try:
        from cookie_store import get_active_cookie_header

        header = get_active_cookie_header()
    except Exception:
        if COOKIE_TXT.is_file():
            header = COOKIE_TXT.read_text(encoding="utf-8").strip()

    if storage and has_sso_domain:
        # storage 已含跨域信息：再合并 header 扩域补漏
        payload = list(storage)
        if header:
            seen = {(c["name"], c["domain"]) for c in payload}
            for c in _cookies_from_header_multidomain(header):
                key = (c["name"], c["domain"])
                if key not in seen:
                    payload.append(c)
                    seen.add(key)
        return payload

    if header:
        return _cookies_from_header_multidomain(header)
    return storage


def _cdp_ws_connect(ws_url: str, *, timeout: float = 15):
    """连接 CDP WebSocket；兼容 Chrome 对 Origin 的限制。"""
    import websocket

    try:
        return websocket.create_connection(
            ws_url,
            timeout=timeout,
            suppress_origin=True,
        )
    except TypeError:
        # 旧版 websocket-client 无 suppress_origin
        return websocket.create_connection(ws_url, timeout=timeout)
    except Exception:
        # 再试带允许的 Origin
        return websocket.create_connection(
            ws_url,
            timeout=timeout,
            header=[f"Origin: http://127.0.0.1:{CDP_PORT}"],
        )


def _cdp_page_ws_url() -> str:
    """取得一个 page target 的 WebSocket（Network.* 只能在页面会话调用，不能用 browser 根连接）。"""
    blank: dict[str, Any] | None = None
    any_page: dict[str, Any] | None = None
    for t in list_cdp_tabs():
        if not t.get("webSocketDebuggerUrl"):
            continue
        tab_type = str(t.get("type") or "page")
        if tab_type not in ("page", "iframe"):
            continue
        url = str(t.get("url") or "")
        if url.startswith("about:blank") and blank is None:
            blank = t
        if any_page is None:
            any_page = t
    tab = blank or any_page
    if not tab:
        tab = open_tab_via_cdp("about:blank")
    ws_url = str((tab or {}).get("webSocketDebuggerUrl") or "")
    if not ws_url:
        raise RuntimeError("无法取得页面级 CDP WebSocket，Cookie 注入/读取不可用")
    return ws_url


def inject_saved_cookies_via_cdp() -> int:
    """把本地 Cookie 库注入当前 CDP Chrome，返回注入条数。"""
    cookies_payload = _load_inject_cookie_payload()
    if not cookies_payload:
        log_line("inject: no cookies to inject")
        return 0

    # 必须连 page target：browser 根连接没有 Network domain（会报 Network.enable wasn't found）
    ws = _cdp_ws_connect(_cdp_page_ws_url(), timeout=15)
    try:
        _cdp_call(ws, "Network.setCookies", {"cookies": cookies_payload}, msg_id=1)
        result = _cdp_call(ws, "Network.getAllCookies", msg_id=2)
        got = result.get("result", {}).get("cookies", []) or []
        relevant = [
            c
            for c in got
            if isinstance(c, dict) and _is_relevant_cookie_domain(str(c.get("domain") or ""))
        ]
        log_line(
            f"inject: setCookies sent={len(cookies_payload)} "
            f"readable_relevant={len(relevant)}"
        )
        if not relevant:
            raise RuntimeError(
                "Cookie 已调用 setCookies，但 Chrome 中读回为空；请重新登录一次写入完整 Cookie"
            )
    finally:
        ws.close()
    return len(cookies_payload)


def _wait_tab_for_url(url: str, *, timeout_sec: float = 8.0) -> dict[str, Any] | None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        tab = find_existing_tab_for_url(url)
        if tab:
            return tab
        time.sleep(0.25)
    return None


def _launch_dedicated_chrome_with_cdp(url: str) -> tuple[subprocess.Popen, dict[str, Any] | None]:
    """用独立 user-data-dir 启动带调试口的 Chrome（可与日常 Chrome 并存）。"""
    global _system_browser_proc

    exe, kind = find_system_browser()
    # 先 about:blank 起来再注 Cookie，再打开目标页，避免未登录态直接撞验证码页
    boot_url = "about:blank"
    args = _launch_chrome_args(
        exe,
        boot_url,
        user_data_dir=DEDICATED_CDP_PROFILE,
        profile_directory="Default",
    )
    log_line(
        f"launch DEDICATED CDP Chrome kind={kind} user_data={DEDICATED_CDP_PROFILE} port={CDP_PORT}"
    )
    _system_browser_proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if not wait_cdp_ready(timeout_sec=15.0):
        raise RuntimeError(
            f"独立调试 Chrome 已启动，但端口 {CDP_PORT} 仍未就绪。"
            "请检查是否被安全软件拦截，或更换 ALIBABA_1688_CDP_PORT 后重试。"
        )

    try:
        n = inject_saved_cookies_via_cdp()
        log_line(f"dedicated profile cookie inject done n={n}")
        if n <= 0:
            raise RuntimeError("本地没有可注入的 1688 Cookie，请先登录/选用账号")
    except Exception as exc:
        log_line(f"dedicated profile cookie inject failed: {exc}")
        raise RuntimeError(f"Cookie 注入失败（新窗口将无登录态）: {exc}") from exc

    tab: dict[str, Any] | None = None
    if url and url != "about:blank":
        try:
            # 在已注入 Cookie 的 about:blank 上直接 navigate，避免 /json/new 开出 404 页
            tab = navigate_page_via_cdp(url)
            final = str(tab.get("url") or "")
            if "wrongpage" in final or "404" in final:
                log_line(f"navigate landed on error page, retry Target.createTarget: {final[:120]}")
                tab = open_tab_via_cdp(url)
        except Exception as exc:
            log_line(f"dedicated navigate failed: {exc}")
            try:
                tab = open_tab_via_cdp(url)
            except Exception as exc2:
                log_line(f"dedicated open_tab also failed: {exc2}")
                tab = _wait_tab_for_url(url)
    return _system_browser_proc, tab


def _cdp_websocket_usable() -> tuple[bool, str]:
    """探测当前 CDP 端口的 WebSocket 是否可用（Chrome 111+ 可能因 Origin 被拒）。"""
    try:
        ws = _cdp_ws_connect(_cdp_browser_ws_url(), timeout=5)
        try:
            ws.close()
        except Exception:
            pass
        return True, ""
    except Exception as exc:
        return False, str(exc)


def ensure_chrome_with_cdp(url: str = "about:blank") -> tuple[subprocess.Popen | None, dict[str, Any] | None]:
    """确保可用的 CDP Chrome。

    策略：
    1) 调试口已开且 WebSocket 可用 → 注入 Cookie 后复用
    2) 调试口开着但 WebSocket 被拒 → 提示关闭旧调试窗后走独立 Profile 重开
    3) 日常 Chrome 已在跑（无调试口）→ 开独立调试 Profile
    4) 无 Chrome → 尝试真实 User Data；失败再回退独立 Profile
    """
    global _system_browser_proc

    if is_cdp_port_open():
        ok_ws, ws_err = _cdp_websocket_usable()
        if not ok_ws:
            log_line(f"CDP port open but websocket unusable: {ws_err}")
            raise RuntimeError(
                f"调试端口 {CDP_PORT} 已占用，但 CDP WebSocket 被拒绝（常见于旧调试窗缺少 "
                "--remote-allow-origins）。请先关闭所有「本工具打开的调试 Chrome」窗口，再重试。"
            )
        log_line(f"CDP already listening on {CDP_PORT}, reuse existing Chrome")
        try:
            n = inject_saved_cookies_via_cdp()
            log_line(f"reuse Chrome cookie inject n={n}")
        except Exception as exc:
            log_line(f"reuse Chrome cookie inject failed: {exc}")
            raise RuntimeError(f"向已打开的调试 Chrome 注入 Cookie 失败: {exc}") from exc
        tab: dict[str, Any] | None = None
        if url and url != "about:blank":
            tab = find_existing_tab_for_url(url)
            if tab:
                log_line(f"ensure_chrome reuse tab id={tab.get('id')}")
            else:
                try:
                    tab = navigate_page_via_cdp(url)
                except Exception:
                    tab = open_tab_via_cdp(url)
        return _system_browser_proc, tab

    chrome_busy = _chrome_process_running() or _profile_locked()
    if chrome_busy:
        log_line(
            "Chrome already running without CDP — skip doomed relaunch, use dedicated profile"
        )
        return _launch_dedicated_chrome_with_cdp(url)

    exe, kind = find_system_browser()
    args = _launch_chrome_args(
        exe,
        url or "about:blank",
        user_data_dir=None,
        profile_directory=CHROME_PROFILE_NAME,
    )
    log_line(
        f"launch system Chrome with CDP kind={kind} path={exe} "
        f"profile={CHROME_PROFILE_NAME} port={CDP_PORT}"
    )
    _system_browser_proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if wait_cdp_ready(timeout_sec=10.0):
        ok_ws, ws_err = _cdp_websocket_usable()
        if ok_ws:
            tab = None
            if url and url != "about:blank":
                tab = _wait_tab_for_url(url)
                if tab:
                    log_line(f"ensure_chrome launched tab id={tab.get('id')}")
            return _system_browser_proc, tab
        log_line(f"system Chrome CDP websocket unusable: {ws_err}")

    log_line("system Chrome CDP not ready — fallback to dedicated profile")
    return _launch_dedicated_chrome_with_cdp(url)


def open_system_browser(url: str) -> tuple[subprocess.Popen | None, dict[str, Any] | None]:
    """打开 URL：CDP 已开则新标签；否则启动带调试口的系统/独立 Chrome。返回 (proc, tab)。"""
    return ensure_chrome_with_cdp(url)


def _is_relevant_cookie_domain(domain: str) -> bool:
    d = (domain or "").lower()
    return any(m in d for m in ("1688", "taobao", "alibaba"))


def _normalize_samesite(value: Any) -> str:
    raw = str(value or "Lax")
    # CDP 有时返回 "None" / "no_restriction" 等
    lowered = raw.lower().replace("_", "")
    if lowered in ("strict",):
        return "Strict"
    if lowered in ("none", "norestriction", "no_restriction"):
        return "None"
    return "Lax"


def _cdp_cookies_raw() -> list[dict[str, Any]]:
    """从 CDP Network.getAllCookies 读取 1688/taobao/alibaba Cookie（保留完整字段）。"""
    ws = _cdp_ws_connect(_cdp_page_ws_url(), timeout=15)
    try:
        result = _cdp_call(ws, "Network.getAllCookies", msg_id=1)
    finally:
        ws.close()

    cookies = result.get("result", {}).get("cookies", []) or []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for c in cookies:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "")
        if not _is_relevant_cookie_domain(domain):
            continue
        name = str(c.get("name") or "")
        key = (name, domain)
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(c)
    if not out:
        raise RuntimeError("Chrome 中未找到 1688/taobao Cookie，请先在 Chrome 中登录 1688")
    return out


def _cookie_header_from_cdp_cookies(cookies: list[dict[str, Any]]) -> str:
    """拼 Cookie header：按 (name,domain) 保留；同名时优先 1688 域。"""
    # 先按优先级排序：1688 > alibaba > taobao，同优先级保留首次出现顺序
    def _domain_score(domain: str) -> int:
        d = domain.lower()
        if "1688" in d:
            return 3
        if "alibaba" in d:
            return 2
        if "taobao" in d:
            return 1
        return 0

    ranked = sorted(
        cookies,
        key=lambda c: -_domain_score(str(c.get("domain") or "")),
    )
    parts: list[str] = []
    seen_names: set[str] = set()
    # header 里同名通常只保留一条（优先 1688）；storage state 仍保留全量
    for c in ranked:
        name = str(c.get("name") or "")
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        parts.append(f"{name}={c.get('value', '')}")
    return "; ".join(parts)


def _write_storage_state_from_cdp_cookies(cookies: list[dict[str, Any]]) -> None:
    """把 CDP Cookie 原样写入 Playwright storage state（保留 domain/path/secure 等）。"""
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    pw_cookies: list[dict[str, Any]] = []
    for c in cookies:
        expires = c.get("expires")
        try:
            exp_f = float(expires) if expires is not None else -1.0
        except (TypeError, ValueError):
            exp_f = -1.0
        pw_cookies.append(
            {
                "name": str(c.get("name") or ""),
                "value": str(c.get("value") or ""),
                "domain": str(c.get("domain") or ".1688.com"),
                "path": str(c.get("path") or "/"),
                "expires": exp_f if exp_f > 0 else -1,
                "httpOnly": bool(c.get("httpOnly")),
                "secure": bool(c.get("secure")),
                "sameSite": _normalize_samesite(c.get("sameSite")),
            }
        )
    state = {"cookies": pw_cookies, "origins": []}
    STORAGE_JSON.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _write_storage_state_from_cookie(cookie_header: str) -> None:
    """兼容旧路径：仅有 Cookie header 时写入（domain 默认 .1688.com）。"""
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    cookies = []
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        cookies.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".1688.com",
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": True,
            "sameSite": "Lax",
        })
    state = {"cookies": cookies, "origins": []}
    STORAGE_JSON.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def fetch_html_via_cdp(
    url: str,
    *,
    wait_sec: float = 3.5,
    reuse_existing: bool = True,
    force_navigate: bool | None = None,
    close_if_created: bool = False,
    preferred_tab_id: str | None = None,
) -> dict[str, Any]:
    """通过 CDP 读取页面 outerHTML。

    preferred_tab_id：优先绑定该标签（浏览器采集场景，即使 URL 变成验证码页也能复用）。
    reuse_existing=True 时其次按 URL/offerId 匹配。
    close_if_created=True 时，若本次新建了标签，读完后关闭（预览场景减负）。
    """
    if not is_cdp_port_open():
        raise RuntimeError(f"CDP 端口 {CDP_PORT} 未开放")

    created = False
    tab: dict[str, Any] | None = None
    if preferred_tab_id:
        tab = get_tab_by_id(preferred_tab_id)
        if tab:
            log_line(
                f"CDP prefer tab id={preferred_tab_id} url={str(tab.get('url') or '')[:100]}"
            )
        else:
            log_line(f"CDP preferred tab missing id={preferred_tab_id}, fallback match")

    if not tab and reuse_existing:
        tab = find_existing_tab_for_url(url)
        if tab:
            log_line(
                f"CDP reuse tab id={tab.get('id')} url={str(tab.get('url') or '')[:100]}"
            )

    if not tab:
        tab = open_tab_via_cdp(url)
        created = True

    ws_url = str(tab.get("webSocketDebuggerUrl") or "")
    if not ws_url:
        tid = tab.get("id")
        offer_id = _offer_id_from_url(url)
        for t in list_cdp_tabs():
            if not t.get("webSocketDebuggerUrl"):
                continue
            if tid and t.get("id") == tid:
                ws_url = str(t["webSocketDebuggerUrl"])
                tab = t
                break
            if offer_id and f"offer/{offer_id}" in str(t.get("url") or ""):
                ws_url = str(t["webSocketDebuggerUrl"])
                tab = t
                break
    if not ws_url:
        raise RuntimeError("无法取得页面 webSocketDebuggerUrl")

    if force_navigate is True:
        should_nav = True
    elif force_navigate is False:
        should_nav = False
    else:
        # 默认：新建标签才导航；复用/绑定已有标签不导航（保留已过验证码的页面）
        should_nav = created

    ws = _cdp_ws_connect(ws_url, timeout=30)
    msg_id = 1
    try:
        def call(method: str, params: dict | None = None) -> dict:
            nonlocal msg_id
            mid = msg_id
            msg_id += 1
            return _cdp_call(ws, method, params, msg_id=mid)

        call("Page.enable")
        call("Runtime.enable")
        if should_nav:
            try:
                call("Page.navigate", {"url": url})
            except Exception as exc:
                log_line(f"Page.navigate note: {exc}")

            deadline = time.time() + max(wait_sec, 1.0) + 15.0
            loaded = False
            while time.time() < deadline:
                try:
                    raw = ws.recv()
                except Exception:
                    break
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                method = ev.get("method")
                if method in ("Page.loadEventFired", "Page.frameStoppedLoading"):
                    loaded = True
                    break
            if not loaded:
                time.sleep(wait_sec)
            else:
                time.sleep(min(wait_sec, 2.0))
        else:
            time.sleep(0.4)

        html = ""
        final_url = url
        title = ""
        for _ in range(8):
            result = call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "({html: document.documentElement ? document.documentElement.outerHTML : '',"
                        " url: location.href, title: document.title || '',"
                        " ready: document.readyState,"
                        " len: document.body ? document.body.innerText.length : 0})"
                    ),
                    "returnByValue": True,
                    "awaitPromise": False,
                },
            )
            value = (result.get("result") or {}).get("result", {}).get("value") or {}
            html = str(value.get("html") or "")
            final_url = str(value.get("url") or final_url)
            title = str(value.get("title") or "")
            body_len = int(value.get("len") or 0)
            if len(html) > 8000 and body_len > 500:
                break
            time.sleep(0.8)

        captcha = (
            is_captcha_redirect(final_url)
            or "验证码" in title
            or "_____tmd_____" in html[:8000]
            or '"action":"captcha"' in html[:20000]
        )
        return {
            "html": html,
            "final_url": final_url,
            "title": title,
            "is_captcha": captcha,
            "needs_login": (not captcha) and is_login_redirect(final_url),
            "fetch_method": "cdp",
            "reused_tab": not created,
            "tab_id": tab.get("id"),
        }
    finally:
        try:
            ws.close()
        except Exception:
            pass
        if close_if_created and created:
            close_tab_via_cdp(str(tab.get("id") or ""))


def sync_session_from_profile(*, probe_url: str = "", verify_probe: bool = True) -> dict:
    """Read cookies from running Chrome via CDP, then save to cookie store + storage state."""
    raw_cookies = _cdp_cookies_raw()
    cookie_header = _cookie_header_from_cdp_cookies(raw_cookies)
    if not cookie_header:
        raise RuntimeError("未采集到 1688 Cookie，请确认已在 Chrome 中登录")

    log_line(
        f"sync via CDP: header_chars={len(cookie_header)} raw_cookies={len(raw_cookies)} "
        f"domains={sorted({str(c.get('domain') or '') for c in raw_cookies})}"
    )

    from cookie_store import upsert_session
    stored = upsert_session(cookie_header, source="chrome_cdp", set_active=True)

    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    COOKIE_TXT.write_text(cookie_header, encoding="utf-8")
    _write_storage_state_from_cdp_cookies(raw_cookies)

    if verify_probe and probe_url:
        log_line(f"verify_probe via CDP: {probe_url}")
        page = fetch_html_via_cdp(
            probe_url,
            reuse_existing=True,
            force_navigate=None,  # 复用已有页不导航；新建则导航
            close_if_created=True,
        )
        if page.get("is_captcha"):
            raise RuntimeError("探测页仍是验证码，请先在 Chrome 完成滑块后再点确认")
        if page.get("needs_login") or is_login_redirect(str(page.get("final_url") or "")):
            raise RuntimeError("探测页仍需登录，请确认已在 Chrome 登录 1688")
        html = page.get("html") or ""
        if len(html) < 3000:
            raise RuntimeError("探测页内容过短，登录态可能无效，请刷新商品页后再试")
        markers = ("offerDetail", "skuMap", "application/ld+json", "offerId", "og:title")
        if "/offer/" in str(page.get("final_url") or "").lower() and not any(k in html for k in markers):
            # 不硬失败：SPA 可能晚渲染；有 offer URL 且非登录/验证码即过
            log_line("verify_probe: offer url ok but product markers weak")

    return {
        "ok": True,
        "cookie_header": cookie_header,
        "cookie_count": stored["cookie_count"],
        "cookie_txt": str(COOKIE_TXT),
        "saved_at": stored["saved_at"],
        "session_id": stored["id"],
        "session_label": stored["label"],
        "domains": sorted({str(c.get("domain") or "") for c in raw_cookies}),
    }


def _apply_stealth(context) -> None:
    try:
        context.add_init_script(STEALTH_INIT)
    except Exception:
        pass


def request_login_confirm() -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIRM_FILE.write_text(_now_iso(), encoding="utf-8")


def consume_login_confirm() -> bool:
    if not CONFIRM_FILE.is_file():
        return False
    try:
        CONFIRM_FILE.unlink()
    except OSError:
        pass
    return True


def reset_login_confirm() -> None:
    if CONFIRM_FILE.is_file():
        try:
            CONFIRM_FILE.unlink()
        except OSError:
            pass


def request_login_cancel() -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    CANCEL_FILE.write_text(_now_iso(), encoding="utf-8")


def consume_login_cancel() -> bool:
    if not CANCEL_FILE.is_file():
        return False
    try:
        CANCEL_FILE.unlink()
    except OSError:
        pass
    return True


def cookies_to_header(cookies: list[dict]) -> str:
    """Playwright context.cookies → header；按 (name, domain) 去重，同名优先 1688。"""
    relevant = [
        c
        for c in cookies
        if _is_relevant_cookie_domain(str(c.get("domain") or ""))
        or any(marker in str(c.get("domain") or "") for marker in DETAIL_DOMAINS)
    ]
    return _cookie_header_from_cdp_cookies(relevant)


def is_login_redirect(url: str) -> bool:
    """仅判断 URL / 短文本是否为登录跳转，禁止拿整页 HTML 调用。

    商品页 DOM 常内嵌 login.taobao.com 链接，用 HTML 扫描会误判「会话失效」。
    """
    u = (url or "").lower()
    if len(u) > 2048:
        # 超长串多半是整页 HTML，只看开头一段是否像跳转 URL
        u = u[:2048]
    return any(m in u for m in LOGIN_URL_MARKERS)


def html_looks_like_login_page(html: str) -> bool:
    """严格识别真实登录页；有商品字段则一律不算登录页。"""
    if not html:
        return False
    if any(
        k in html
        for k in ("offerDetail", "skuMap", "application/ld+json", "og:title", "__INIT_DATA")
    ):
        return False
    head = html[:16000]
    strong = (
        'name="loginId"' in head
        or 'id="login-form"' in head.lower()
        or ("密码登录" in head and ("扫码登录" in head or "手机扫码" in head))
        or ("login.1688.com/member/signin" in head.lower() and len(html) < 50_000)
    )
    return bool(strong)


def page_has_offer_content(page) -> bool:
    """Relaxed: offer URL + non-login final URL + enough HTML (no login string in body)."""
    final_url = page.url or ""
    title = page.title() or ""
    if is_login_redirect(final_url):
        log_line(f"probe reject: login redirect url={final_url[:100]}")
        return False
    if is_captcha_redirect(final_url):
        log_line(f"probe reject: captcha url={final_url[:100]}")
        return False
    if "验证码" in title:
        log_line(f"probe reject: captcha title={title[:40]!r}")
        return False
    if "/offer/" not in final_url.lower():
        log_line(f"probe reject: not offer url={final_url[:100]}")
        return False

    content = page.content()
    log_line(
        f"probe check url={final_url[:80]} title={title[:40]!r} len={len(content)}"
    )

    if len(content) < 8000:
        log_line("probe reject: page too short")
        return False

    markers = ("offerDetail", "skuMap", "application/ld+json", "detail-title", "offerId")
    if any(k in content for k in markers):
        return True

    # 已登录但页面是 SPA：仍在 offer 详情 URL 且标题不是平台默认页
    if "采购批发平台" in title and len(title) < 20:
        log_line("probe reject: generic platform title")
        return False

    return True


def probe_offer_access(context, probe_url: str, *, timeout_ms: int = 35_000) -> bool:
    """Open probe_url in a separate tab; never touch the login tab."""
    probe = context.new_page()
    try:
        log_line(f"probe goto {probe_url}")
        probe.goto(probe_url, wait_until="domcontentloaded", timeout=timeout_ms)
        probe.wait_for_timeout(2000)
        ok = page_has_offer_content(probe)
        log_line(f"probe result={ok}")
        return ok
    except Exception as exc:
        log_line(f"probe failed: {exc}")
        return False
    finally:
        try:
            probe.close()
        except Exception:
            pass


def has_login_cookies(cookies: list[dict]) -> bool:
    names = {
        str(c.get("name") or "")
        for c in cookies
        if "1688" in str(c.get("domain") or "") or "taobao" in str(c.get("domain") or "")
    }
    return bool(names & LOGIN_COOKIE_MARKERS)


def session_looks_logged_in(context, login_page) -> bool:
    """Fallback when offer probe fails but the login tab is clearly authenticated."""
    url = (login_page.url or "").lower()
    if is_login_redirect(url):
        return False
    if "1688.com" not in url:
        return False
    ok = has_login_cookies(context.cookies())
    if ok:
        log_line(f"session cookies ok url={url[:100]}")
    return ok


def save_cookies(context, *, probe_url: str) -> dict:
    from cookie_store import upsert_session

    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    cookies = context.cookies()
    header = cookies_to_header(cookies)
    if not header:
        raise RuntimeError("未采集到 1688 Cookie，请确认已登录")

    context.storage_state(path=str(STORAGE_JSON))
    COOKIE_TXT.write_text(header, encoding="utf-8")
    stored = upsert_session(header, source="browser_login", set_active=True)

    return {
        "ok": True,
        "cookie_header": header,
        "cookie_count": stored["cookie_count"],
        "cookie_txt": str(COOKIE_TXT),
        "storage_json": str(STORAGE_JSON),
        "saved_at": stored["saved_at"],
        "session_id": stored["id"],
        "session_label": stored["label"],
    }


def load_cookie_header() -> str:
    from cookie_store import get_active_cookie_header

    return get_active_cookie_header()


def has_saved_session() -> bool:
    """是否有可用的已导出登录态（cookie store / storage state）。

    注意：不能把 Chrome Cookies DB 文件存在当成有效登录态——App-Bound 加密，本进程读不了。
    """
    from cookie_store import get_active_cookie_header

    if get_active_cookie_header():
        return True
    if STORAGE_JSON.is_file():
        try:
            data = json.loads(STORAGE_JSON.read_text(encoding="utf-8"))
            cookies = data.get("cookies") if isinstance(data, dict) else None
            if isinstance(cookies, list) and len(cookies) > 0:
                return True
        except (OSError, json.JSONDecodeError):
            pass
    return False


def _prepare_login_page(context, login_url: str):
    """Keep a single stable tab on the login page."""
    for extra in context.pages[1:]:
        try:
            extra.close()
        except Exception:
            pass
    page = context.pages[0] if context.pages else context.new_page()
    if is_login_redirect(page.url) or page.url in ("about:blank", ""):
        page.goto(login_url, wait_until="domcontentloaded", timeout=120_000)
    else:
        page.goto(login_url, wait_until="domcontentloaded", timeout=120_000)
    try:
        page.bring_to_front()
    except Exception:
        pass
    return page


def launch_1688_context(playwright, *, headless: bool = True):
    """Launch Playwright context from storage state only.

    We never use launch_persistent_context with the real Chrome User Data
    directory because that Chrome is already running (for login/CDP) and
    two processes sharing the same profile lock will crash.
    Storage state (JSON) is written by save_cookies() after CDP sync.
    """
    last_err: Exception | None = None

    if STORAGE_JSON.is_file():
        for channel in _browser_channels():
            kwargs = {"headless": headless}
            if channel:
                kwargs["channel"] = channel
            try:
                browser = playwright.chromium.launch(**kwargs)
                context = browser.new_context(
                    storage_state=str(STORAGE_JSON),
                    locale="zh-CN",
                    viewport={"width": 1320, "height": 900},
                )
                _apply_stealth(context)
                log_line(f"browser launched (storage) channel={channel or 'chromium'}")
                return context, browser
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                log_line(f"browser storage launch failed channel={channel}: {exc}")

    if last_err:
        raise last_err
    raise FileNotFoundError(
        "未找到 1688 登录态。请先运行 alibaba_1688_login.py 或在 Web UI 登录。"
    )


def fetch_html_with_session(url: str, *, headless: bool = True, wait_ms: int = 2500) -> dict:
    """Fetch page via Playwright; returns html/final_url/needs_login."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context, browser = launch_1688_context(playwright, headless=headless)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            if wait_ms:
                page.wait_for_timeout(wait_ms)
            try:
                page.wait_for_function(
                    "() => document.body && document.body.innerText.length > 3000",
                    timeout=20_000,
                )
            except Exception:
                pass
            final_url = page.url
            html = page.content()
            title = page.title() or ""
            captcha = is_captcha_redirect(final_url) or "验证码" in title
            return {
                "html": html,
                "final_url": final_url,
                "title": title,
                "is_captcha": captcha,
                # 禁止用整页 HTML 扫 login.taobao.com（商品页误报会话失效）
                "needs_login": not captcha
                and (
                    is_login_redirect(final_url) or html_looks_like_login_page(html)
                ),
            }
        finally:
            context.close()
            if browser:
                browser.close()


def login_headed(
    *,
    timeout_sec: float = 300,
    probe_url: str = PROBE_URL_DEFAULT,
    login_url: str = LOGIN_URL,
    session_id: str | None = None,
) -> dict:
    session_id = resolve_session_id(session_id)
    probe_url = (probe_url or "").strip() or PROBE_URL_DEFAULT

    def st(state: str, message: str = "", **extra: Any) -> None:
        write_status(state, message, session_id=session_id, **extra)

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    reset_login_confirm()
    consume_login_cancel()
    st("starting", "正在打开本机 Chrome…")
    log_line(f"login_headed start session={session_id} probe={probe_url[:80]}")

    try:
        open_system_browser(login_url)
    except Exception as exc:
        st("error", f"打开浏览器失败: {exc}")
        log_line(f"open system browser failed: {exc}")
        return {"ok": False, "status": "error", "error": str(exc), "session_id": session_id}

    # ensure_chrome_with_cdp 已在启动路径校验 CDP；此处再确认一次
    if not is_cdp_port_open(timeout_sec=1.0):
        msg = (
            f"当前 Chrome 未暴露调试端口 {CDP_PORT}，无法保存登录 Cookie。"
            "请先彻底关闭所有 Chrome 窗口与后台进程，再通过本工具重新打开一次"
            "（仅首次需要；之后同一调试会话内可直接点「我已完成登录」，不必关浏览器）。"
        )
        st("error", msg)
        log_line("login abort: CDP port not ready")
        return {"ok": False, "status": "cdp_not_ready", "error": msg, "session_id": session_id}

    st(
        "waiting",
        "① 在本机 Chrome 完成登录  ② 回本页点「我已完成登录」（调试口已就绪时可保持 Chrome 打开）",
    )
    log_line("system browser opened for login")

    deadline = time.time() + timeout_sec
    logged_in = False
    saved: dict = {}

    while time.time() < deadline:
        if consume_login_cancel():
            st("idle", "已取消上一轮登录")
            log_line("login cancelled")
            return {"ok": False, "status": "cancelled", "session_id": session_id}

        if consume_login_confirm():
            st("saving", "正在验证登录态…")
            try:
                saved = sync_session_from_profile(probe_url=probe_url, verify_probe=True)
                logged_in = True
                break
            except Exception as exc:
                st(
                    "waiting",
                    f"验证未通过：{exc}。请确认 Chrome 仍在运行且已登录，再点「我已完成登录」。",
                )
                log_line(f"login verify failed: {exc}")
        time.sleep(1.0)

    if not logged_in:
        st("timeout", f"等待登录超时（{int(timeout_sec)}s）")
        log_line("login timeout")
        return {"ok": False, "status": "timeout", "error": "登录超时", "session_id": session_id}

    st(
        "done",
        "Cookie 已保存",
        cookie_count=saved["cookie_count"],
        cookie_txt=str(COOKIE_TXT),
        saved_at=saved["saved_at"],
        cookie_session_id=saved.get("session_id"),
        session_label=saved.get("session_label"),
    )
    log_line(f"login done, cookies={saved['cookie_count']}")
    saved["session_id"] = session_id
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description="有头浏览器登录 1688 并保存 Cookie")
    parser.add_argument("--timeout", type=float, default=600, help="等待登录秒数")
    parser.add_argument("--probe-url", default=PROBE_URL_DEFAULT, help="登录后探测页（建议商品详情）")
    parser.add_argument("--login-url", default=LOGIN_URL)
    parser.add_argument("--print-cookie", action="store_true", help="仅打印已保存 Cookie")
    parser.add_argument("--session-id", default=None, help="Web UI 登录会话 ID")
    args = parser.parse_args()

    if args.print_cookie:
        header = load_cookie_header()
        if not header:
            print("尚无已保存 Cookie", file=sys.stderr)
            return 1
        print(header)
        return 0

    result = login_headed(
        timeout_sec=args.timeout,
        probe_url=args.probe_url,
        login_url=args.login_url,
        session_id=args.session_id,
    )
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
