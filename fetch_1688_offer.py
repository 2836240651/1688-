"""Fetch 1688 offer info without reseller ERP 1688 reseller auth.

Strategy (mode=auto):
1. CDP 读页面 HTML（已运行 Chrome 调试口可用时优先，绕过 urllib 验证码页）
2. urllib + Cookie header（保留；失败则继续）
3. Playwright + storage state
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
from typing import Any
from urllib.request import Request, urlopen

OFFER_ID_RE = re.compile(r"offer/(\d+)", re.I)
CAPTCHA_MARKERS = ("_____tmd_____", "punish", "x5secdata", '"action":"captcha"')
LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
INIT_DATA_RE = re.compile(
    r'window\.__INIT_DATA\s*=\s*(\{[\s\S]*?\})\s*;\s*</script>',
    re.I,
)
CONTEXT_INVOKE_RE = re.compile(
    r"window\.context\s*=\s*\(function[\s\S]{0,1200}?return\s+d\s*;?\s*\}\)\s*\(\s*[^,]+,\s*(\{)",
    re.I,
)
OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
SUBJECT_RE = re.compile(r'"subject"\s*:\s*"((?:\\.|[^"\\])*)"')


def extract_offer_id(url: str) -> str | None:
    m = OFFER_ID_RE.search(url)
    return m.group(1) if m else None


def _normalize_url(url: str) -> str:
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url.lstrip("/")
    return url


def _fetch_html_urllib(url: str, cookie: str = "") -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://detail.1688.com/",
    }
    if cookie:
        headers["Cookie"] = cookie
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", "replace")


def _fetch_html_playwright(url: str, *, headless: bool = True) -> dict:
    from alibaba_1688_login import fetch_html_with_session

    return fetch_html_with_session(url, headless=headless)


def _is_captcha_page(html: str, *, final_url: str = "") -> bool:
    from alibaba_1688_login import (
        html_looks_like_login_page,
        is_captcha_redirect,
        is_login_redirect,
    )

    # 只看 URL / 真登录页特征；禁止 is_login_redirect(整页 HTML)
    if is_login_redirect(final_url) or html_looks_like_login_page(html):
        return False
    if is_captcha_redirect(final_url):
        return True
    head = html[:20000] if html else ""
    has_marker = (
        "_____tmd_____" in head
        or '"action":"captcha"' in head
        or "x5secdata" in head
    )
    if not has_marker:
        return False
    # 有验证码标记且页面偏短 / 无商品字段 → 判定为拦截页
    if len(html) < 50_000:
        return True
    has_product = any(k in html for k in ("offerDetail", "skuMap", "application/ld+json", "og:title"))
    return not has_product


def _needs_login(html: str, *, final_url: str = "") -> bool:
    from alibaba_1688_login import html_looks_like_login_page, is_login_redirect

    has_product = any(
        k in (html or "")
        for k in ("offerDetail", "skuMap", "application/ld+json", "og:title", "__INIT_DATA")
    )
    # 已能看到商品字段 → 绝不是「会话失效」（DOM 里常有 login.taobao.com 链接）
    if has_product:
        return False
    if is_login_redirect(final_url) or html_looks_like_login_page(html):
        return True
    title_generic = "采购批发平台" in ((html or "")[:5000])
    return title_generic and len(html or "") > 10_000


def _parse_ld_json(html: str) -> dict | None:
    for m in LD_JSON_RE.finditer(html):
        try:
            data = json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") in ("Product", "product"):
            return data
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("@type") in ("Product", "product"):
                    return item
    return None


def _extract_balanced(text: str, start: int) -> str | None:
    """Extract one {...} or [...] literal with string-aware brace matching."""
    if start >= len(text) or text[start] not in "{[":
        return None
    pairs = {"{": "}", "[": "]"}
    stack = [text[start]]
    in_str = False
    esc = False
    for i in range(start + 1, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                return None
            op = stack.pop()
            if pairs.get(op) != ch:
                return None
            if not stack:
                return text[start : i + 1]
    return None


def _js_object_literal_to_json(text: str) -> str:
    """1688 window.context 含未加引号数字 key（skuFeatures），转成可 json.loads 的文本。"""
    out = re.sub(r"([{\[,]\s*)([A-Za-z_][\w]*)\s*:", r'\1"\2":', text)
    out = re.sub(r"([{\[,]\s*)(\d+)\s*:", r'\1"\2":', out)
    out = re.sub(r",\s*}", "}", out)
    out = re.sub(r",\s*]", "]", out)
    return out


def _load_window_context_root(html: str) -> dict | None:
    m = CONTEXT_INVOKE_RE.search(html or "")
    if not m:
        return None
    raw = _extract_balanced(html, m.start(1))
    if not raw:
        return None
    try:
        return json.loads(_js_object_literal_to_json(raw))
    except json.JSONDecodeError:
        return None


def _module_fields(data: dict, name: str) -> dict:
    node = data.get(name)
    if not isinstance(node, dict):
        return {}
    fields = node.get("fields")
    return fields if isinstance(fields, dict) else {}


def _normalize_context_product(root: dict) -> dict:
    """Flatten 1688 PC detail window.context into parser-friendly bag."""
    result = root.get("result") if isinstance(root.get("result"), dict) else root
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    global_model = (
        ((result.get("global") or {}).get("globalData") or {}).get("model")
        if isinstance(result.get("global"), dict)
        else {}
    )
    if not isinstance(global_model, dict):
        global_model = {}

    offer = global_model.get("offerDetail")
    if not isinstance(offer, dict):
        offer = {}

    gallery = _module_fields(data, "gallery")
    title_fields = _module_fields(data, "productTitle")
    price_fields = _module_fields(data, "mainPrice")
    desc_fields = _module_fields(data, "description")
    root_fields = _module_fields(data, "Root")
    data_json = root_fields.get("dataJson") if isinstance(root_fields.get("dataJson"), dict) else {}
    sku_model = data_json.get("skuModel") if isinstance(data_json.get("skuModel"), dict) else {}

    sku_info = sku_model.get("skuInfoMap") or offer.get("skuInfoMap") or offer.get("skuMap") or {}
    if not isinstance(sku_info, dict):
        sku_info = {}

    gallery_imgs = gallery.get("offerImgList") or gallery.get("mainImage") or []
    data_json_imgs = data_json.get("images") if isinstance(data_json.get("images"), list) else []

    subject = (
        offer.get("subject")
        or gallery.get("subject")
        or title_fields.get("title")
        or ""
    )

    return {
        "offerDetail": offer,
        "skuInfoMap": sku_info,
        "skuMap": sku_info,
        "subject": subject,
        "galleryImages": gallery_imgs,
        "dataJsonImages": data_json_imgs,
        "priceModel": price_fields.get("priceModel"),
        "description_url": desc_fields.get("detailUrl") or offer.get("detailUrl") or "",
        "dataJson": data_json,
        "skuProps": sku_model.get("skuProps") or offer.get("skuProps") or [],
    }


def _parse_window_context(html: str) -> dict | None:
    root = _load_window_context_root(html)
    if not root:
        return None
    return _normalize_context_product(root)


def _parse_init_data(html: str) -> dict | None:
    m = INIT_DATA_RE.search(html)
    if not m:
        return None
    raw = m.group(1)
    try:
        root = json.loads(_js_object_literal_to_json(raw))
    except json.JSONDecodeError:
        return None
    if not isinstance(root, dict):
        return None
    # 常见嵌套：data / globalData / offerDetail
    for key in ("data", "globalData", "result"):
        nested = root.get(key)
        if isinstance(nested, dict):
            if nested.get("offerDetail") or nested.get("skuMap") or nested.get("skuInfoMap"):
                return nested
    if root.get("offerDetail") or root.get("skuMap") or root.get("skuInfoMap"):
        return root
    return root


def _parse_fallback_meta(html: str) -> dict:
    title = ""
    m = OG_TITLE_RE.search(html or "")
    if m:
        title = m.group(1).strip()
    if not title:
        m2 = SUBJECT_RE.search(html or "")
        if m2:
            try:
                title = json.loads(f'"{m2.group(1)}"')
            except json.JSONDecodeError:
                title = m2.group(1)
    images: list[str] = []
    for im in OG_IMAGE_RE.finditer(html or ""):
        images.append(_abs_url(im.group(1).strip()))
    return {"title": title, "images": list(dict.fromkeys(images))}


def _abs_url(u: str) -> str:
    if not u:
        return u
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("img/") or u.startswith("img\\"):
        return "https://cbu01.alicdn.com/" + u.replace("\\", "/")
    return u


def _images_from_ld(ld: dict) -> list[str]:
    imgs = ld.get("image") or []
    if isinstance(imgs, str):
        imgs = [imgs]
    return [_abs_url(str(x)) for x in imgs if x]


def _collect_image_urls(raw: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(raw, str) and raw.strip():
        urls.append(_abs_url(raw.strip()))
        return urls
    if not isinstance(raw, list):
        return urls
    for item in raw:
        if isinstance(item, str) and item.strip():
            urls.append(_abs_url(item.strip()))
        elif isinstance(item, dict):
            u = (
                item.get("fullPathImageURI")
                or item.get("url")
                or item.get("imageURI")
                or item.get("src")
            )
            if u:
                urls.append(_abs_url(str(u)))
    return urls


def _skus_from_context(ctx: dict) -> list[dict]:
    skus: list[dict] = []
    offer = ctx.get("offerDetail") or ctx.get("offer") or {}
    sku_map = (
        ctx.get("skuInfoMap")
        or ctx.get("skuMap")
        or offer.get("skuInfoMap")
        or offer.get("skuMap")
        or {}
    )
    if isinstance(sku_map, dict):
        for key, val in sku_map.items():
            if not isinstance(val, dict):
                continue
            sku_key = html_lib.unescape(str(key))
            attrs = html_lib.unescape(str(val.get("specAttrs") or sku_key))
            skus.append(
                {
                    "sku_key": sku_key,
                    "spec_attrs": attrs,
                    "price": val.get("discountPrice") or val.get("price"),
                    "stock": val.get("canBookCount") or val.get("stock"),
                    "images": [],
                    "source_sku_id": val.get("skuId"),
                    "spec_id": val.get("specId"),
                }
            )
    return skus


def _title_from_context(ctx: dict) -> str:
    offer = ctx.get("offerDetail") or {}
    return str(
        ctx.get("subject")
        or offer.get("subject")
        or offer.get("title")
        or ""
    )


def _images_from_context(ctx: dict) -> list[str]:
    urls: list[str] = []
    offer = ctx.get("offerDetail") or {}
    for raw in (
        offer.get("imageList"),
        offer.get("mainImageList"),
        offer.get("images"),
        ctx.get("galleryImages"),
        ctx.get("dataJsonImages"),
        ctx.get("imageList"),
        ctx.get("images"),
    ):
        urls.extend(_collect_image_urls(raw))
    return list(dict.fromkeys(urls))


def _prices_from_context(ctx: dict) -> tuple[float | None, float | None]:
    price_model = ctx.get("priceModel")
    if isinstance(price_model, dict):
        current = price_model.get("currentPrices")
        if isinstance(current, list) and current:
            nums: list[float] = []
            for item in current:
                if isinstance(item, dict) and item.get("price") is not None:
                    try:
                        nums.append(float(item["price"]))
                    except (TypeError, ValueError):
                        pass
            if nums:
                return min(nums), max(nums)
    return None, None


def _fetch_description_html(detail_url: str, *, cookie: str = "", timeout: int = 12) -> str:
    detail_url = (detail_url or "").strip()
    if not detail_url.startswith("http"):
        return ""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://detail.1688.com/",
    }
    if cookie:
        headers["Cookie"] = cookie
    try:
        req = Request(detail_url, headers=headers, method="GET")
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _parse_product_from_html(html: str, *, url: str, offer_id: str, final_url: str = "") -> dict:
    if _needs_login(html, final_url=final_url):
        return {
            "ok": False,
            "status": "need_login",
            "url": url,
            "source_item_id": offer_id,
            "error": "1688 会话失效或未登录，请重新「打开浏览器登录 1688」",
            "final_url": final_url,
        }

    if _is_captcha_page(html, final_url=final_url):
        return {
            "ok": False,
            "status": "captcha_or_blocked",
            "url": url,
            "source_item_id": offer_id,
            "error": "1688 返回验证码/拦截页",
        }

    ld = _parse_ld_json(html)
    ctx = _parse_window_context(html) or _parse_init_data(html)

    title = ""
    main_images: list[str] = []
    description = ""
    description_url = ""
    skus: list[dict] = []
    sku_props: list = []
    price_min = price_max = None

    if ld:
        title = str(ld.get("name") or "")
        main_images = _images_from_ld(ld)
        description = str(ld.get("description") or "")
        offers = ld.get("offers") or {}
        if isinstance(offers, dict) and offers.get("price"):
            try:
                p = float(offers["price"])
                price_min = price_max = p
            except (TypeError, ValueError):
                pass

    if ctx:
        if not title:
            title = _title_from_context(ctx)
        ctx_imgs = _images_from_context(ctx)
        if ctx_imgs:
            main_images = ctx_imgs or main_images
        skus = _skus_from_context(ctx) or skus
        if isinstance(ctx.get("skuProps"), list):
            sku_props = ctx.get("skuProps") or []
        if price_min is None:
            price_min, price_max = _prices_from_context(ctx)
        description_url = str(ctx.get("description_url") or "")
        if not description and description_url:
            # 详情多为独立 CDN HTML；失败则保留 URL，不影响主字段
            description = _fetch_description_html(description_url)[:200_000]

    if not title or not main_images:
        meta = _parse_fallback_meta(html)
        if not title:
            title = meta.get("title") or ""
        if not main_images:
            main_images = meta.get("images") or []

    if not title and not main_images:
        return {
            "ok": False,
            "status": "parse_fail",
            "url": url,
            "source_item_id": offer_id,
            "error": "页面已打开但未能解析商品字段（可能改版或需登录态）",
        }

    if skus:
        prices = [s["price"] for s in skus if s.get("price") is not None]
        try:
            nums = [float(p) for p in prices]
            if nums:
                price_min, price_max = min(nums), max(nums)
        except (TypeError, ValueError):
            pass

    return {
        "ok": True,
        "status": "success",
        "source": "1688_direct",
        "url": url,
        "source_platform": "1688",
        "source_item_id": offer_id,
        "source_item_url": url,
        "title": title,
        "description_html": description,
        "description_url": description_url,
        "main_images": main_images,
        "skus": skus,
        "sku_props": sku_props,
        "price_range": {"min": price_min, "max": price_max},
        "from_cache": False,
    }


def fetch_1688_offer_interactive(
    url: str,
    *,
    timeout_sec: float = 600.0,
    fetch_generation: int | None = None,
) -> dict:
    """Open system Chrome on product page; user solves captcha manually."""
    from alibaba_1688_login import (
        consume_captcha_confirm,
        consume_fetch_cancel,
        find_existing_tab_for_url,
        get_fetch_generation,
        has_saved_session,
        is_cdp_port_open,
        log_line,
        open_system_browser,
        reset_captcha_confirm,
        sync_session_from_profile,
        wait_cdp_ready,
        write_fetch_status,
    )

    url = _normalize_url(url)
    offer_id = extract_offer_id(url)
    my_gen = int(fetch_generation) if fetch_generation is not None else get_fetch_generation()

    def _alive() -> bool:
        return get_fetch_generation() == my_gen

    def _stale_cancel() -> dict:
        write_fetch_status(
            "idle",
            "已取消上一轮浏览器采集（被新任务取代）",
            url=url,
            expected_generation=my_gen,
        )
        log_line(f"interactive fetch superseded gen={my_gen}")
        return {
            "ok": False,
            "status": "cancelled",
            "url": url,
            "source_item_id": offer_id,
            "error": "已取消",
            "fetch_method": "system_chrome",
        }

    if not offer_id:
        return {
            "ok": False,
            "status": "invalid_url",
            "url": url,
            "error": "无法从 URL 解析 offerId",
        }
    if not has_saved_session():
        return {
            "ok": False,
            "status": "need_login",
            "url": url,
            "source_item_id": offer_id,
            "error": "请先选择已保存账号，或新登录 1688",
        }

    reset_captcha_confirm()
    write_fetch_status(
        "waiting",
        "① 在调试 Chrome 完成滑块  ② 点「我已完成验证码」（日常 Chrome 可保持打开；将复用本工具打开的标签）",
        url=url,
        expected_generation=my_gen,
    )

    bound_tab_id: str | None = None
    try:
        _proc, tab = open_system_browser(url)
        if tab and tab.get("id"):
            bound_tab_id = str(tab.get("id"))
    except Exception as exc:
        write_fetch_status(
            "error",
            f"打开浏览器失败: {exc}",
            url=url,
            expected_generation=my_gen,
        )
        return {
            "ok": False,
            "status": "captcha_or_blocked",
            "url": url,
            "source_item_id": offer_id,
            "error": str(exc),
            "fetch_method": "system_chrome",
        }

    log_line(f"interactive fetch opened system browser for {url} gen={my_gen} tab={bound_tab_id}")
    if not is_cdp_port_open(timeout_sec=1.0) and not wait_cdp_ready(timeout_sec=2.0):
        write_fetch_status(
            "error",
            "当前 Chrome 未暴露调试端口，无法回读 Cookie/页面。"
            "请先彻底关闭所有 Chrome，再通过本工具重新点「浏览器采集（过验证码）」。",
            url=url,
            expected_generation=my_gen,
        )
        log_line("interactive fetch abort: CDP port not ready")
        return {
            "ok": False,
            "status": "cdp_not_ready",
            "url": url,
            "source_item_id": offer_id,
            "error": "Chrome 未暴露调试端口；通常是已有未带调试口的 Chrome 在运行，导致启动参数未生效。请关闭所有 Chrome 后用本工具重试。",
            "fetch_method": "system_chrome",
        }

    if not bound_tab_id:
        for _ in range(20):
            t = find_existing_tab_for_url(url)
            if t and t.get("id"):
                bound_tab_id = str(t.get("id"))
                break
            time.sleep(0.25)
        log_line(f"interactive bound tab resolved id={bound_tab_id}")

    write_fetch_status(
        "waiting",
        "① 在本机 Chrome 完成滑块  ② 点「我已完成验证码」（将复用本工具打开的标签）",
        url=url,
        tab_id=bound_tab_id,
        expected_generation=my_gen,
    )

    deadline = time.time() + timeout_sec
    last_hint = 0.0

    while time.time() < deadline:
        if not _alive():
            return _stale_cancel()
        if consume_fetch_cancel():
            write_fetch_status(
                "idle",
                "已取消上一轮浏览器采集",
                url=url,
                expected_generation=my_gen,
            )
            log_line("interactive fetch cancelled")
            return {
                "ok": False,
                "status": "cancelled",
                "url": url,
                "source_item_id": offer_id,
                "error": "已取消",
                "fetch_method": "system_chrome",
            }

        if consume_captcha_confirm():
            if not _alive():
                return _stale_cancel()
            write_fetch_status(
                "saving",
                "正在读取 Cookie…",
                url=url,
                tab_id=bound_tab_id,
                expected_generation=my_gen,
            )
            log_line(f"captcha confirm received tab={bound_tab_id}")
            if not is_cdp_port_open(timeout_sec=0.8):
                write_fetch_status(
                    "waiting",
                    "未检测到 Chrome 调试端口。请先关闭所有 Chrome，再重新发起浏览器采集。",
                    url=url,
                    expected_generation=my_gen,
                )
                log_line("captcha sync blocked: CDP port closed")
                continue
            try:
                result = sync_session_from_profile(probe_url=url, verify_probe=False)
                cookie_header = result.get("cookie_header", "")
            except Exception as exc:
                if not _alive():
                    return _stale_cancel()
                write_fetch_status(
                    "waiting",
                    f"读取 Cookie 失败：{exc}。请确认 Chrome 仍在运行，再点「我已完成验证码」。",
                    url=url,
                    expected_generation=my_gen,
                )
                log_line(f"captcha sync failed: {exc}")
                continue

            if not _alive():
                return _stale_cancel()

            write_fetch_status(
                "saving",
                "正在用 CDP 读取已打开页面…",
                url=url,
                tab_id=bound_tab_id,
                expected_generation=my_gen,
            )
            parsed = fetch_1688_offer(
                url,
                mode="cdp",
                cookie=cookie_header,
                preferred_tab_id=bound_tab_id,
            )
            if not _alive():
                return _stale_cancel()
            if not parsed.get("ok") and parsed.get("status") != "cdp_not_ready":
                write_fetch_status(
                    "saving",
                    "CDP 未解析成功，尝试 urllib…",
                    url=url,
                    expected_generation=my_gen,
                )
                alt = fetch_1688_offer(url, mode="urllib", cookie=cookie_header)
                if not _alive():
                    return _stale_cancel()
                if alt.get("ok"):
                    parsed = alt
            parsed["fetch_method"] = parsed.get("fetch_method") or "system_chrome"
            parsed["bound_tab_id"] = bound_tab_id
            if not _alive():
                return _stale_cancel()
            write_fetch_status(
                "done" if parsed.get("ok") else "error",
                "采集完成" if parsed.get("ok") else (parsed.get("error") or "解析失败"),
                url=url,
                result=parsed,
                tab_id=bound_tab_id,
                expected_generation=my_gen,
            )
            return parsed

        now = time.time()
        if now - last_hint > 8:
            write_fetch_status(
                "waiting",
                "请在本机 Chrome 完成滑块 → 点「我已完成验证码」",
                url=url,
                tab_id=bound_tab_id,
                expected_generation=my_gen,
            )
            last_hint = now
        time.sleep(1.0)

    if not _alive():
        return _stale_cancel()
    write_fetch_status("error", "验证码超时", url=url, expected_generation=my_gen)
    return {
        "ok": False,
        "status": "captcha_or_blocked",
        "url": url,
        "source_item_id": offer_id,
        "error": "验证码超时：请关闭 VPN，在本机 Chrome 完成滑块后点确认",
        "fetch_method": "system_chrome",
    }


def fetch_1688_offer(
    url: str,
    *,
    cookie: str = "",
    mode: str = "auto",
    playwright_headless: bool = True,
    interactive: bool = False,
    preferred_tab_id: str | None = None,
) -> dict:
    """Return product info dict for RPA handoff / Web UI preview."""
    if interactive:
        return fetch_1688_offer_interactive(url)

    url = _normalize_url(url)
    offer_id = extract_offer_id(url)
    if not offer_id:
        return {
            "ok": False,
            "status": "invalid_url",
            "url": url,
            "error": "无法从 URL 解析 offerId",
        }

    if not cookie:
        cookie = os.environ.get("ALIBABA_1688_COOKIE", "").strip()

    html = ""
    fetch_method = ""
    errors: list[str] = []

    def _ensure_cdp_for_auto() -> None:
        """预览/入队：CDP 未开时尝试用本工具拉起带调试口的 Chrome。"""
        from alibaba_1688_login import ensure_chrome_with_cdp, is_cdp_port_open, log_line

        if is_cdp_port_open(timeout_sec=0.5):
            return
        log_line("auto fetch: CDP not open, trying ensure_chrome_with_cdp")
        ensure_chrome_with_cdp("about:blank")

    def _try_cdp(*, close_if_created: bool) -> dict | None:
        nonlocal fetch_method
        from alibaba_1688_login import fetch_html_via_cdp, is_cdp_port_open

        if not is_cdp_port_open(timeout_sec=0.8):
            return None
        page = fetch_html_via_cdp(
            url,
            reuse_existing=True,
            force_navigate=None,
            close_if_created=close_if_created,
            preferred_tab_id=preferred_tab_id,
        )
        fetch_method = "cdp"
        final_url = page.get("final_url", "")
        if page.get("is_captcha"):
            return {
                "ok": False,
                "status": "captcha_or_blocked",
                "url": url,
                "source_item_id": offer_id,
                "error": "CDP 页面仍为验证码/拦截页，请在 Chrome 完成滑块后用「浏览器采集」或重试",
                "final_url": final_url,
                "fetch_method": fetch_method,
                "reused_tab": page.get("reused_tab"),
            }
        if page.get("needs_login"):
            return {
                "ok": False,
                "status": "need_login",
                "url": url,
                "source_item_id": offer_id,
                "error": "1688 会话失效，请重新登录",
                "final_url": final_url,
                "fetch_method": fetch_method,
            }
        parsed = _parse_product_from_html(
            page.get("html") or "", url=url, offer_id=offer_id, final_url=final_url
        )
        parsed["fetch_method"] = fetch_method
        parsed["reused_tab"] = page.get("reused_tab")
        return parsed

    if mode in ("auto", "cdp"):
        if mode == "auto":
            try:
                _ensure_cdp_for_auto()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"ensure_cdp: {exc}")
        try:
            # interactive/CDP 显式模式：不关标签；auto 新建标签可读完关闭
            close_created = mode == "auto"
            cdp_parsed = _try_cdp(close_if_created=close_created)
            if cdp_parsed is not None:
                if cdp_parsed.get("ok") or mode == "cdp":
                    return cdp_parsed
                errors.append(
                    cdp_parsed.get("error") or cdp_parsed.get("status") or "cdp parse fail"
                )
            elif mode == "cdp":
                return {
                    "ok": False,
                    "status": "cdp_not_ready",
                    "url": url,
                    "source_item_id": offer_id,
                    "error": "CDP 端口未开放；请先用本工具启动带调试口的 Chrome",
                    "fetch_method": "cdp",
                }
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cdp: {exc}")
            if mode == "cdp":
                return {
                    "ok": False,
                    "status": "network_error",
                    "url": url,
                    "source_item_id": offer_id,
                    "error": str(exc),
                    "fetch_method": "cdp",
                }

    if mode in ("auto", "urllib"):
        try:
            html = _fetch_html_urllib(url, cookie=cookie)
            fetch_method = "urllib"
            if _is_captcha_page(html):
                errors.append("urllib: captcha_or_blocked")
                if mode == "urllib":
                    parsed = _parse_product_from_html(html, url=url, offer_id=offer_id)
                    parsed["fetch_method"] = fetch_method
                    return parsed
            elif mode == "urllib" or not _needs_login(html):
                parsed = _parse_product_from_html(html, url=url, offer_id=offer_id)
                if parsed.get("ok") or mode == "urllib":
                    parsed["fetch_method"] = fetch_method
                    return parsed
                errors.append(parsed.get("error") or parsed.get("status") or "urllib parse fail")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"urllib: {exc}")
            if mode == "urllib":
                return {
                    "ok": False,
                    "status": "network_error",
                    "url": url,
                    "source_item_id": offer_id,
                    "error": str(exc),
                    "fetch_method": "urllib",
                }

    if mode in ("auto", "playwright"):
        try:
            from alibaba_1688_login import has_saved_session

            if not has_saved_session():
                raise FileNotFoundError("无 Playwright 登录态")

            html = _fetch_html_playwright(url, headless=playwright_headless)
            fetch_method = "playwright"
            final_url = html.get("final_url", "")
            if html.get("is_captcha"):
                return {
                    "ok": False,
                    "status": "captcha_or_blocked",
                    "url": url,
                    "source_item_id": offer_id,
                    "error": "1688 验证码拦截：请用「浏览器采集（过验证码）」在本机 Chrome 完成滑块后重试",
                    "final_url": final_url,
                    "fetch_method": fetch_method,
                    "details": errors,
                }
            if html.get("needs_login"):
                return {
                    "ok": False,
                    "status": "need_login",
                    "url": url,
                    "source_item_id": offer_id,
                    "error": "1688 会话失效，请重新登录",
                    "final_url": final_url,
                    "fetch_method": fetch_method,
                    "details": errors,
                }
            page_html = html.get("html") or ""
            parsed = _parse_product_from_html(
                page_html, url=url, offer_id=offer_id, final_url=final_url
            )
            parsed["fetch_method"] = fetch_method
            if not parsed.get("ok"):
                errors.append(parsed.get("error") or parsed.get("status") or "playwright parse fail")
            return parsed
        except ImportError:
            errors.append("未安装 playwright")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"playwright: {exc}")

    return {
        "ok": False,
        "status": "captcha_or_blocked",
        "url": url,
        "source_item_id": offer_id,
        "error": "1688 抓取失败（CDP / urllib / Playwright 均未成功）",
        "details": errors,
        "hints": [
            "先彻底关闭未带调试口的 Chrome，再用本工具「新账号/重新登录」或「浏览器采集」启动",
            "调试口就绪后，「预览产品信息」会优先用 CDP 读浏览器页面",
            "若仍验证码，用「浏览器采集」在已打开标签完成滑块后确认（会复用该标签，不新开）",
        ],
        "fetch_method": fetch_method or "none",
    }
