#!/usr/bin/env python3
"""1688 货源采集台 — 本地简易 Web 界面（仅 127.0.0.1）。

启动：
  python offer1688_web_server.py
  浏览器打开 http://127.0.0.1:8765

Cookie 保存在本地 exports/.../cookies/（JSON 库，可多账号切换）。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "offer1688_web"
DEFAULT_QUEUE = Path(__file__).resolve().parent / "exports" / "rpa_queue" / "pending.json"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from offer1688_product_info import fetch_product_info  # noqa: E402
from offer1688_rpa_pipeline import (  # noqa: E402
    _load_queue,
    _merge_items,
    _save_queue,
    run_pipeline,
)
from cookie_store import (  # noqa: E402
    activate_session,
    get_active_session,
    list_sessions,
    migrate_legacy_cookie,
    upsert_session,
)
from alibaba_1688_login import (  # noqa: E402
    COOKIE_TXT,
    LOGIN_LOG,
    load_cookie_header,
    read_fetch_status,
    read_status,
    request_captcha_confirm,
    request_fetch_cancel,
    request_login_cancel,
    request_login_confirm,
    reset_fetch_cancel,
    set_fetch_generation,
    write_fetch_status,
    write_status,
)
from fetch_1688_offer import fetch_1688_offer_interactive  # noqa: E402

_login_thread: threading.Thread | None = None
_login_lock = threading.Lock()
_login_running = False
_fetch_thread: threading.Thread | None = None
_fetch_lock = threading.Lock()
_fetch_generation = 0


def _json_response(handler: BaseHTTPRequestHandler, code: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_body(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length", 0))
    raw = handler.rfile.read(length) if length else b"{}"
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return {}


def _parse_urls(text: str) -> list[str]:
    urls: list[str] = []
    for line in text.replace(",", "\n").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def _apply_cookies(data: dict) -> None:
    cookie_1688 = (data.get("cookie_1688") or "").strip()
    if not cookie_1688:
        cookie_1688 = load_cookie_header()
    if cookie_1688:
        os.environ["ALIBABA_1688_COOKIE"] = cookie_1688


def _run_login_job(probe_url: str, session_id: str) -> None:
    global _login_running
    try:
        from alibaba_1688_login import login_headed

        login_headed(probe_url=probe_url, session_id=session_id)
    except Exception as exc:  # noqa: BLE001
        write_status("error", str(exc), session_id=session_id)
        with LOGIN_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"login thread error: {exc}\n")
    finally:
        _login_running = False


def _run_interactive_fetch(url: str, generation: int) -> None:
    try:
        _apply_cookies({})
        fetch_1688_offer_interactive(url, fetch_generation=generation)
    except Exception as exc:  # noqa: BLE001
        write_fetch_status("error", str(exc), url=url)


def _start_interactive_fetch(url: str) -> dict:
    global _fetch_thread, _fetch_generation
    with _fetch_lock:
        # 先取消旧任务并等待退出，再分配 generation，避免启动失败时空增 gen
        request_fetch_cancel()
        if _fetch_thread and _fetch_thread.is_alive():
            _fetch_thread.join(timeout=5.0)
        if _fetch_thread and _fetch_thread.is_alive():
            return {"ok": False, "error": "上一轮采集正在退出，请1-2秒后重试"}
        _fetch_generation += 1
        generation = _fetch_generation
        set_fetch_generation(generation)
        reset_fetch_cancel()
        write_fetch_status("starting", "正在打开浏览器…", url=url, expected_generation=generation)
        _fetch_thread = threading.Thread(
            target=_run_interactive_fetch,
            args=(url, generation),
            daemon=True,
            name="alibaba-1688-interactive-fetch",
        )
        _fetch_thread.start()
        return {"ok": True, "message": "浏览器正在打开", "generation": generation}


def _start_login(probe_url: str = "") -> dict:
    global _login_thread, _login_running
    with _login_lock:
        # 每次点击都取消上一轮，避免关浏览器后线程仍占用 profile
        request_login_cancel()
        if _login_thread and _login_thread.is_alive():
            _login_thread.join(timeout=12.0)

        _login_running = False
        session_id = str(uuid.uuid4())
        write_status("starting", "正在打开浏览器…", session_id=session_id)
        _login_running = True
        _login_thread = threading.Thread(
            target=_run_login_job,
            args=(probe_url or "", session_id),
            daemon=True,
            name="alibaba-1688-login",
        )
        _login_thread.start()
        return {
            "ok": True,
            "session_id": session_id,
            "restarted": True,
            "message": "浏览器正在打开，请在弹出窗口完成登录",
            "log_file": str(LOGIN_LOG),
        }


class Offer1688Handler(BaseHTTPRequestHandler):
    server_version = "Offer1688Web/0.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._serve_file(WEB_DIR / "index.html", "text/html; charset=utf-8")
        if path == "/app.js":
            return self._serve_file(WEB_DIR / "app.js", "application/javascript; charset=utf-8")
        if path == "/style.css":
            return self._serve_file(WEB_DIR / "style.css", "text/css; charset=utf-8")
        if path == "/api/health":
            migrate_legacy_cookie()
            saved_cookie = load_cookie_header()
            active = get_active_session()
            sessions = list_sessions()
            return _json_response(
                self,
                200,
                {
                    "ok": True,
                    "queue_path": str(DEFAULT_QUEUE),
                    "has_1688_cookie_env": bool(os.environ.get("ALIBABA_1688_COOKIE")),
                    "has_1688_cookie_file": bool(saved_cookie),
                    "cookie_file": str(COOKIE_TXT),
                    "cookie_session_count": len(sessions),
                    "active_cookie_session": {
                        "id": active.get("id") if active else None,
                        "label": active.get("label") if active else None,
                        "saved_at": active.get("saved_at") if active else None,
                    }
                    if active
                    else None,
                    "login_status": read_status(),
                },
            )
        if path == "/api/login1688/status":
            st = read_status()
            header = load_cookie_header()
            preview = ""
            if header:
                preview = header[:80] + ("…" if len(header) > 80 else "")
            return _json_response(
                self,
                200,
                {
                    "ok": True,
                    "status": st,
                    "has_cookie_file": bool(header),
                    "cookie_preview": preview,
                    "cookie_file": str(COOKIE_TXT),
                },
            )
        if path == "/api/fetch/interactive/status":
            st = read_fetch_status()
            return _json_response(self, 200, {"ok": True, "status": st})
        if path == "/api/cookie1688/sessions":
            migrate_legacy_cookie()
            sessions = list_sessions()
            active = get_active_session()
            return _json_response(
                self,
                200,
                {
                    "ok": True,
                    "count": len(sessions),
                    "sessions": sessions,
                    "active_id": active.get("id") if active else None,
                },
            )
        if path == "/api/cookie1688":
            migrate_legacy_cookie()
            header = load_cookie_header()
            active = get_active_session()
            if not header:
                return _json_response(self, 404, {"ok": False, "error": "尚无已保存 Cookie"})
            return _json_response(
                self,
                200,
                {
                    "ok": True,
                    "cookie_header": header,
                    "cookie_file": str(COOKIE_TXT),
                    "session": {
                        "id": active.get("id") if active else None,
                        "label": active.get("label") if active else None,
                        "saved_at": active.get("saved_at") if active else None,
                        "cookie_count": active.get("cookie_count") if active else None,
                    }
                    if active
                    else None,
                },
            )
        if path == "/api/queue":
            try:
                items = _load_queue(DEFAULT_QUEUE) if DEFAULT_QUEUE.is_file() else []
                return _json_response(
                    self,
                    200,
                    {"ok": True, "path": str(DEFAULT_QUEUE), "count": len(items), "items": items},
                )
            except SystemExit as exc:
                return _json_response(self, 500, {"ok": False, "error": str(exc)})
        self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        data = _read_body(self)

        if path == "/api/fetch":
            return self._api_fetch(data)
        if path == "/api/pipeline":
            return self._api_pipeline(data)
        if path == "/api/login1688/start":
            return self._api_login_start(data)
        if path == "/api/login1688/confirm":
            return self._api_login_confirm()
        if path == "/api/cookie1688/activate":
            return self._api_cookie_activate(data)
        if path == "/api/cookie1688/save":
            return self._api_cookie_save(data)
        if path == "/api/fetch/interactive/start":
            return self._api_fetch_interactive_start(data)
        if path == "/api/fetch/interactive/confirm":
            return self._api_fetch_interactive_confirm()
        self.send_error(404)

    def _api_login_confirm(self) -> None:
        try:
            request_login_confirm()
            return _json_response(self, 200, {"ok": True, "message": "已通知登录进程验证"})
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_cookie_activate(self, data: dict) -> None:
        session_id = (data.get("id") or data.get("session_id") or "").strip()
        if not session_id:
            return _json_response(self, 400, {"ok": False, "error": "请提供 session id"})
        try:
            session = activate_session(session_id)
            os.environ["ALIBABA_1688_COOKIE"] = session["cookie_header"]
            # 同步 Playwright storage，避免无 CDP 时 fallback 用到旧账号态
            try:
                from alibaba_1688_login import _write_storage_state_from_cookie

                _write_storage_state_from_cookie(session["cookie_header"])
            except Exception:
                pass
            return _json_response(self, 200, {"ok": True, "session": session})
        except KeyError as exc:
            return _json_response(self, 404, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_cookie_save(self, data: dict) -> None:
        header = (data.get("cookie_header") or data.get("cookie_1688") or "").strip()
        label = (data.get("label") or "").strip() or None
        if not header:
            return _json_response(self, 400, {"ok": False, "error": "Cookie 为空"})
        try:
            session = upsert_session(header, label=label, source="manual", set_active=True)
            os.environ["ALIBABA_1688_COOKIE"] = session["cookie_header"]
            try:
                from alibaba_1688_login import _write_storage_state_from_cookie

                _write_storage_state_from_cookie(session["cookie_header"])
            except Exception:
                pass
            return _json_response(self, 200, {"ok": True, "session": session})
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_login_start(self, data: dict) -> None:
        probe_url = (data.get("probe_url") or "").strip()
        urls = _parse_urls(data.get("urls") or "")
        if not probe_url and urls:
            probe_url = urls[0]
        try:
            payload = _start_login(probe_url=probe_url)
            return _json_response(self, 200, payload)
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_fetch_interactive_start(self, data: dict) -> None:
        urls = _parse_urls(data.get("urls") or data.get("url") or "")
        if not urls:
            return _json_response(self, 400, {"ok": False, "error": "请提供至少一个链接"})
        _apply_cookies(data)
        try:
            payload = _start_interactive_fetch(urls[0])
            code = 200 if payload.get("ok") else 409
            return _json_response(self, code, payload)
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_fetch_interactive_confirm(self) -> None:
        try:
            request_captcha_confirm()
            return _json_response(self, 200, {"ok": True, "message": "已通知浏览器刷新验证"})
        except Exception as exc:  # noqa: BLE001
            return _json_response(self, 500, {"ok": False, "error": str(exc)})

    def _api_fetch(self, data: dict) -> None:
        urls = _parse_urls(data.get("urls") or data.get("url") or "")
        if not urls:
            return _json_response(self, 400, {"ok": False, "error": "请提供至少一个链接"})
        interactive = bool(data.get("interactive") or data.get("headed"))
        if interactive:
            return self._api_fetch_interactive_start(data)
        _apply_cookies(data)
        source = data.get("source") or "direct1688"
        results = []
        for url in urls:
            results.append(
                fetch_product_info(
                    url,
                    source=source,
                    include_raw=bool(data.get("include_raw")),
                )
            )
        ok = all(r.get("ok") for r in results)
        return _json_response(
            self,
            200 if ok else 422,
            {"ok": ok, "results": results, "count": len(results)},
        )

    def _api_pipeline(self, data: dict) -> None:
        urls = _parse_urls(data.get("urls") or "")
        if not urls:
            return _json_response(self, 400, {"ok": False, "error": "请提供至少一个链接"})
        _apply_cookies(data)
        source = data.get("source") or "direct1688"
        platform = data.get("platform") or ""
        replace = bool(data.get("replace"))

        rpa_items, failures = run_pipeline(
            urls, source=source, platform=platform, include_raw=bool(data.get("include_raw"))
        )

        existing = _load_queue(DEFAULT_QUEUE) if DEFAULT_QUEUE.is_file() else []
        merged = _merge_items(existing, rpa_items, replace=replace)
        _save_queue(
            DEFAULT_QUEUE,
            merged,
            meta={
                "last_run": {
                    "urls": len(urls),
                    "added_or_updated": len(rpa_items),
                    "failed": len(failures),
                    "source": source,
                    "platform": platform,
                }
            },
        )
        ok = not failures
        return _json_response(
            self,
            200 if ok else 422,
            {
                "ok": ok,
                "queue_path": str(DEFAULT_QUEUE),
                "queue_count": len(merged),
                "added": len(rpa_items),
                "items": rpa_items,
                "failures": failures,
            },
        )

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    host = os.environ.get("OFFER1688_WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("OFFER1688_WEB_PORT", "8765"))
    if not WEB_DIR.is_dir():
        raise SystemExit(f"缺少前端目录: {WEB_DIR}")

    migrate_legacy_cookie()
    header = load_cookie_header()
    if header:
        os.environ["ALIBABA_1688_COOKIE"] = header
    # 避免服务重启后残留“waiting”状态导致前端误判仍在采集中
    st = read_fetch_status()
    if st.get("state") in {"starting", "waiting", "saving"}:
        write_fetch_status("idle", "服务已重启，请重新发起浏览器采集")

    httpd = ThreadingHTTPServer((host, port), Offer1688Handler)
    print(f"1688 货源采集台: http://{host}:{port}")
    print(f"RPA 队列文件: {DEFAULT_QUEUE}")
    print("Ctrl+C 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
