"""Start with: sunstrike dev examples.api:app --workers 2"""

import asyncio
import os
from pathlib import Path

from fastapi import FastAPI

from sunstrike import Sunstrike

app = FastAPI(title="Sunstrike demo")
sun = Sunstrike(app, profile="hackathon", namespace="demo:v1")
sun.static("/static", directory=Path(__file__).parent / "static")


@app.get("/api/products")
@app.get("/products")
@sun.cache(ttl="30s", stale="1m", tag="products")
async def products(category: str = "all") -> dict:
    await asyncio.sleep(0.2)  # Stand-in for an expensive catalog query.
    return {"category": category, "items": ["poster", "sticker"], "origin_pid": os.getpid()}


@app.get("/health")
async def health() -> dict:
    return {"worker_pid": os.getpid()}
