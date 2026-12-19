"""The product's decisions. The builder writes this file from the mold (mold.md) and CONTRACT.md."""

from __future__ import annotations

from appkit import Context, Delivery


async def handle(d: Delivery, ctx: Context) -> dict:
    return {"status": "rejected", "summary": f"not built yet: no handling for {d.kind}"}
