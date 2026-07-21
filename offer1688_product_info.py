#!/usr/bin/env python3
"""1688 货源链接 → 结构化产品信息（Cookie 直连，无第三方 ERP）。

用法：
  set ALIBABA_1688_COOKIE=...
  python offer1688_product_info.py "https://detail.1688.com/offer/xxx.html"
  python offer1688_product_info.py --url-file urls.txt --out products.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from fetch_1688_offer import fetch_1688_offer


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


def fetch_product_info(
    url: str,
    *,
    source: str = "direct1688",
    include_raw: bool = False,
    interactive: bool = False,
    **_ignored: object,
) -> dict:
    """Single URL: return product info dict with ok/status fields."""
    url = url.strip()
    # 仅保留 1688 直连；兼容旧参数 source=auto/direct
    _ = source
    cookie = os.environ.get("ALIBABA_1688_COOKIE", "").strip()
    product = fetch_1688_offer(url, cookie=cookie, interactive=interactive)
    if product.get("ok") and not include_raw:
        product.pop("raw", None)
    return product


def main() -> None:
    parser = argparse.ArgumentParser(description="1688 货源链接 → 结构化产品信息（直连）")
    parser.add_argument("url", nargs="*", help="1688 货源链接，可多个")
    parser.add_argument("--url-file", help="每行一个链接")
    parser.add_argument("--include-raw", action="store_true", help="保留原始解析辅助字段")
    parser.add_argument("--out", help="写入 JSON 文件（数组）")
    args = parser.parse_args()

    urls = _read_urls(args)
    items: list[dict] = []
    for url in urls:
        items.append(fetch_product_info(url, include_raw=args.include_raw))

    text = json.dumps(items if len(items) != 1 else items[0], ensure_ascii=False, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        ok = sum(1 for x in items if x.get("ok"))
        print(f"已写入 {ok}/{len(items)} 成功 → {out}", file=sys.stderr)
    else:
        print(text)

    if not all(x.get("ok") for x in items):
        sys.exit(1)


if __name__ == "__main__":
    main()
