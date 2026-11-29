"""Regression tests ensuring gallery background removal fails closed without trust_remote_code."""
from __future__ import annotations

import asyncio
import base64
import io
import sys
import types
from pathlib import Path

from fastapi import FastAPI
import httpx
from PIL import Image

from routes.gallery_routes import setup_gallery_routes


def test_gallery_routes_forbids_trust_remote_code_and_rmbg():
    """Static guard: gallery_routes.py must not load unpinned briaai/RMBG-1.4 or trust_remote_code."""
    source = Path("routes/gallery_routes.py").read_text(encoding="utf-8")
    assert "trust_remote_code" not in source
    assert "briaai/RMBG-1.4" not in source


def test_remove_background_fails_closed_without_rembg_or_transformers_fallback(monkeypatch):
    """When rembg is not installed, /api/image/remove-bg fails closed without touching transformers."""
    # Block rembg import
    monkeypatch.setitem(sys.modules, "rembg", None)

    # Poison transformers so any attempt to import/call its pipeline is detected even if caught
    fake_transformers = types.ModuleType("transformers")
    pipeline_called = {"hit": False}

    def _forbidden_pipeline(*args, **kwargs):
        pipeline_called["hit"] = True
        raise RuntimeError("transformers.pipeline fallback must not be invoked")

    fake_transformers.pipeline = _forbidden_pipeline
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)

    # Bypass auth privilege check for isolated endpoint test
    monkeypatch.setattr("routes.gallery_routes.require_privilege", lambda request, priv: None)

    app = FastAPI()
    app.include_router(setup_gallery_routes())

    img = Image.new("RGBA", (8, 8), (255, 0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode()

    async def _post():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/api/image/remove-bg", json={"image": img_b64})

    resp = asyncio.run(_post())
    assert resp.status_code == 200
    assert pipeline_called["hit"] is False
    assert resp.json() == {
        "error": "No background removal model available. Install rembg: pip install rembg"
    }
