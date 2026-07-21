"""Local JSON store for 1688 cookie sessions (multi-account, pick on startup)."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
COOKIE_DIR = ROOT / "exports" / "cookies"
STORE_JSON = COOKIE_DIR / "1688.cookie.store.json"
LEGACY_COOKIE_TXT = COOKIE_DIR / "1688.cookie.txt"
MAX_SESSIONS = 20


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_local_time(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        local = dt.astimezone()
        return local.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16] if iso else ""


def _cookie_preview(header: str, *, max_len: int = 48) -> str:
    header = (header or "").strip()
    if len(header) <= max_len:
        return header
    return header[:max_len] + "…"


def _guess_label(cookie_header: str) -> str:
    for key in ("_nk_", "lid", "unb"):
        m = re.search(rf"(?:^|;\s*){re.escape(key)}=([^;]+)", cookie_header)
        if m:
            val = m.group(1).strip()
            if val:
                return f"1688 · {key}={val[:24]}"
    count = len([p for p in cookie_header.split(";") if p.strip()])
    return f"1688 账号 ({count} 条 Cookie)"


def _account_identity(cookie_header: str) -> str | None:
    """用 _nk_ / unb / lid 识别同一账号，避免 upsert 重复插入。"""
    for key in ("_nk_", "unb", "lid"):
        m = re.search(rf"(?:^|;\s*){re.escape(key)}=([^;]+)", cookie_header or "")
        if m:
            val = m.group(1).strip()
            if val:
                return f"{key}={val}"
    return None


def _load_store() -> dict[str, Any]:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    if STORE_JSON.is_file():
        try:
            data = json.loads(STORE_JSON.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), list):
                return data
        except json.JSONDecodeError:
            pass
    return {"active_id": None, "sessions": []}


def _save_store(data: dict[str, Any]) -> None:
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    STORE_JSON.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _sync_legacy_txt(cookie_header: str) -> None:
    if cookie_header:
        LEGACY_COOKIE_TXT.write_text(cookie_header, encoding="utf-8")


def migrate_legacy_cookie() -> dict[str, Any] | None:
    """Import legacy single-file cookie into store if needed."""
    store = _load_store()
    if store.get("sessions"):
        return None
    if not LEGACY_COOKIE_TXT.is_file():
        return None
    header = LEGACY_COOKIE_TXT.read_text(encoding="utf-8").strip()
    if not header:
        return None
    session = upsert_session(header, source="legacy_import", label="历史 Cookie（自动导入）")
    return session


def list_sessions() -> list[dict[str, Any]]:
    migrate_legacy_cookie()
    store = _load_store()
    active_id = store.get("active_id")
    out: list[dict[str, Any]] = []
    for item in store.get("sessions") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "")
        header = str(item.get("cookie_header") or "")
        out.append(
            {
                "id": sid,
                "label": item.get("label") or _guess_label(header),
                "saved_at": item.get("saved_at") or "",
                "saved_at_local": _format_local_time(str(item.get("saved_at") or "")),
                "cookie_count": item.get("cookie_count")
                or len([p for p in header.split(";") if p.strip()]),
                "source": item.get("source") or "unknown",
                "preview": _cookie_preview(header),
                "is_active": sid == active_id,
            }
        )
    out.sort(key=lambda x: x.get("saved_at") or "", reverse=True)
    return out


def get_session(session_id: str) -> dict[str, Any] | None:
    store = _load_store()
    for item in store.get("sessions") or []:
        if isinstance(item, dict) and str(item.get("id")) == session_id:
            return item
    return None


def get_active_session() -> dict[str, Any] | None:
    migrate_legacy_cookie()
    store = _load_store()
    active_id = store.get("active_id")
    if not active_id:
        sessions = store.get("sessions") or []
        if sessions:
            active_id = sessions[0].get("id")
        else:
            return None
    return get_session(str(active_id))


def get_active_cookie_header() -> str:
    session = get_active_session()
    if session:
        return str(session.get("cookie_header") or "").strip()
    if LEGACY_COOKIE_TXT.is_file():
        return LEGACY_COOKIE_TXT.read_text(encoding="utf-8").strip()
    return ""


def activate_session(session_id: str) -> dict[str, Any]:
    store = _load_store()
    session = get_session(session_id)
    if not session:
        raise KeyError(f"未找到 Cookie 记录: {session_id}")
    store["active_id"] = session_id
    _save_store(store)
    header = str(session.get("cookie_header") or "").strip()
    _sync_legacy_txt(header)
    _sync_playwright_storage(header)
    return {
        "id": session_id,
        "label": session.get("label") or _guess_label(header),
        "cookie_header": header,
        "cookie_count": session.get("cookie_count"),
        "saved_at": session.get("saved_at"),
        "is_active": True,
    }


def _sync_playwright_storage(cookie_header: str) -> None:
    """切换/保存账号时同步 Playwright storage_state，避免 fallback 用旧态。"""
    if not cookie_header:
        return
    try:
        from alibaba_1688_login import _write_storage_state_from_cookie

        _write_storage_state_from_cookie(cookie_header)
    except Exception:
        pass


def upsert_session(
    cookie_header: str,
    *,
    label: str | None = None,
    source: str = "browser_login",
    session_id: str | None = None,
    set_active: bool = True,
) -> dict[str, Any]:
    cookie_header = (cookie_header or "").strip()
    if not cookie_header:
        raise ValueError("Cookie 为空")

    store = _load_store()
    sessions: list[dict[str, Any]] = list(store.get("sessions") or [])
    saved_at = _now_iso()
    cookie_count = len([p for p in cookie_header.split(";") if p.strip()])
    label = label or _guess_label(cookie_header)

    if session_id:
        updated = False
        for item in sessions:
            if str(item.get("id")) == session_id:
                item.update(
                    {
                        "cookie_header": cookie_header,
                        "label": label,
                        "saved_at": saved_at,
                        "cookie_count": cookie_count,
                        "source": source,
                    }
                )
                updated = True
                break
        if not updated:
            session_id = None

    # 按账号标识去重：同一 _nk_/unb/lid 覆盖旧记录，避免重复多条
    if not session_id:
        identity = _account_identity(cookie_header)
        if identity:
            for item in sessions:
                if not isinstance(item, dict):
                    continue
                existing = _account_identity(str(item.get("cookie_header") or ""))
                if existing and existing == identity:
                    session_id = str(item.get("id") or "")
                    item.update(
                        {
                            "cookie_header": cookie_header,
                            "label": label,
                            "saved_at": saved_at,
                            "cookie_count": cookie_count,
                            "source": source,
                        }
                    )
                    break

    if not session_id:
        session_id = str(uuid.uuid4())
        sessions.insert(
            0,
            {
                "id": session_id,
                "label": label,
                "cookie_header": cookie_header,
                "saved_at": saved_at,
                "cookie_count": cookie_count,
                "source": source,
            },
        )

    sessions = sessions[:MAX_SESSIONS]
    store["sessions"] = sessions
    if set_active:
        store["active_id"] = session_id
    _save_store(store)
    _sync_legacy_txt(cookie_header)
    if set_active:
        _sync_playwright_storage(cookie_header)

    return {
        "id": session_id,
        "label": label,
        "cookie_header": cookie_header,
        "cookie_count": cookie_count,
        "saved_at": saved_at,
        "source": source,
        "is_active": store.get("active_id") == session_id,
    }


def delete_session(session_id: str) -> bool:
    store = _load_store()
    sessions = [s for s in store.get("sessions") or [] if str(s.get("id")) != session_id]
    if len(sessions) == len(store.get("sessions") or []):
        return False
    store["sessions"] = sessions
    if store.get("active_id") == session_id:
        store["active_id"] = sessions[0]["id"] if sessions else None
        if sessions:
            _sync_legacy_txt(str(sessions[0].get("cookie_header") or ""))
        elif LEGACY_COOKIE_TXT.is_file():
            LEGACY_COOKIE_TXT.unlink()
    _save_store(store)
    return True
