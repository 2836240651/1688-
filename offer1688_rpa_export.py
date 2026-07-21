"""Normalize 1688 direct product JSON → internal RPA handoff."""

from __future__ import annotations


def normalize_rpa_handoff(
    product: dict,
    *,
    target_platform: str = "",
    include_raw: bool = False,
) -> dict:
    """Build RPA handoff from fetch_1688_offer() / fetch_product_info() output."""
    if not product.get("ok"):
        raise ValueError(product.get("error") or product.get("status") or "product not ok")

    out = {
        "schema_version": "1.0",
        "source": "1688_direct",
        "source_platform": str(product.get("source_platform") or "1688"),
        "source_item_id": str(product.get("source_item_id") or ""),
        "source_item_url": str(product.get("source_item_url") or product.get("url") or ""),
        "title": product.get("title") or "",
        "description_html": product.get("description_html") or "",
        "description_url": product.get("description_url") or "",
        "main_images": list(product.get("main_images") or []),
        "skus": list(product.get("skus") or []),
        "sku_props": list(product.get("sku_props") or []),
        "attributes": product.get("attributes") or {},
        "weight_kg": product.get("weight_kg"),
        "price_range": product.get("price_range"),
        "rpa": {
            "target_platform": target_platform,
            "status": "pending",
            "notes": "",
        },
    }
    if include_raw:
        out["raw"] = product.get("raw") or product
    return out
