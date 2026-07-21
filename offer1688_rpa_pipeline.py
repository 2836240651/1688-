#!/usr/bin/env python3
"""1688 链接 → RPA 队列 JSON（Cookie 直连）。

路径：
  浏览器登录 1688 → ALIBABA_1688_COOKIE → 直连抓取 → pending.json

用法：
  set ALIBABA_1688_COOKIE=...
  python offer1688_rpa_pipeline.py "https://detail.1688.com/offer/xxx.html"
  python offer1688_rpa_pipeline.py --url-file urls.txt --platform tiktok
  python offer1688_rpa_pipeline.py URL --out exports/rpa_queue/pending.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from offer1688_product_info import fetch_product_info
from offer1688_rpa_export import normalize_rpa_handoff


def _read_urls(args: argparse.Namespace) -> list[str]:
    urls: list[str] = []
    if args.url:
        urls.extend(args.url)
    if args.url_file:
        for line in Path(args.url_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    if not urls:
        raise SystemExit("请提供 URL 参数或 --url-file")
    return urls


def _dedupe_key(item: dict) -> str:
    sid = str(item.get("source_item_id") or "").strip()
    if sid:
        return f"1688:{sid}"
    return str(item.get("source_item_url") or item.get("title") or id(item))


def _load_queue(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "items" in data:
        return list(data["items"])
    if isinstance(data, list):
        return data
    raise SystemExit(f"无法解析队列文件: {path}")


def _save_queue(path: Path, items: list[dict], *, meta: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "schema_version": "1.0",
        "queue": "offer1688_rpa_pipeline",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(items),
        "items": items,
    }
    if meta:
        payload["meta"] = meta
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _merge_items(existing: list[dict], new_items: list[dict], *, replace: bool) -> list[dict]:
    index = {_dedupe_key(x): i for i, x in enumerate(existing)}
    for item in new_items:
        key = _dedupe_key(item)
        if key in index and replace:
            existing[index[key]] = item
        elif key not in index:
            index[key] = len(existing)
            existing.append(item)
    return existing


def run_pipeline(
    urls: list[str],
    *,
    source: str = "direct1688",
    platform: str = "",
    timeout: float = 120.0,
    interval: float = 3.0,
    include_raw: bool = False,
) -> tuple[list[dict], list[dict]]:
    """Return (rpa_items, failures)."""
    rpa_items: list[dict] = []
    failures: list[dict] = []

    for url in urls:
        product = fetch_product_info(
            url,
            source=source,
            timeout=timeout,
            interval=interval,
            include_raw=include_raw,
        )
        if not product.get("ok"):
            failures.append(
                {
                    "url": url,
                    "status": product.get("status"),
                    "error": product.get("error"),
                }
            )
            continue
        try:
            rpa_items.append(
                normalize_rpa_handoff(
                    product, target_platform=platform, include_raw=include_raw
                )
            )
        except ValueError as exc:
            failures.append({"url": url, "status": "normalize_fail", "error": str(exc)})

    return rpa_items, failures


def main() -> None:
    default_out = "exports/rpa_queue/pending.json"
    parser = argparse.ArgumentParser(
        description="1688 链接 → 产品信息 → RPA 队列（直连）"
    )
    parser.add_argument("url", nargs="*", help="1688 货源链接，可多个")
    parser.add_argument("--url-file", help="每行一个链接")
    parser.add_argument(
        "--source",
        choices=["direct1688"],
        default="direct1688",
        help="仅支持 1688 Cookie 直连",
    )
    parser.add_argument(
        "--platform",
        choices=["tiktok", "shopee", "temu", "pddkj", "lazada", ""],
        default="",
        help="RPA 目标平台路由",
    )
    parser.add_argument("--out", default=default_out, help=f"队列文件，默认 {default_out}")
    parser.add_argument("--replace", action="store_true", help="同 source_item_id 已存在则覆盖")
    parser.add_argument("--stdout-only", action="store_true", help="只打印本次结果，不写队列文件")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--include-raw", action="store_true")
    args = parser.parse_args()

    urls = _read_urls(args)
    rpa_items, failures = run_pipeline(
        urls,
        source=args.source,
        platform=args.platform or "",
        timeout=args.timeout,
        interval=args.interval,
        include_raw=args.include_raw,
    )

    if args.stdout_only:
        print(json.dumps(rpa_items, ensure_ascii=False, indent=2))
    else:
        out_path = Path(args.out)
        existing = _load_queue(out_path) if out_path.is_file() else []
        merged = _merge_items(existing, rpa_items, replace=args.replace)
        _save_queue(
            out_path,
            merged,
            meta={
                "last_run": {
                    "urls": len(urls),
                    "added_or_updated": len(rpa_items),
                    "failed": len(failures),
                    "source": args.source,
                    "platform": args.platform or "",
                }
            },
        )
        print(
            f"队列: {len(merged)} 条 → {out_path} "
            f"(本次成功 {len(rpa_items)}, 失败 {len(failures)})",
            file=sys.stderr,
        )

    if failures:
        print(json.dumps(failures, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
