"""Run exactly one of two disjoint applications per Space, with one ASGI worker."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

from packages.usage.store import Store, load
from repo2rlenv.usage.schema import MAX_BYTES, valid


def today():
    return datetime.now(UTC).date()


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def collector(root: Path):
    store = Store(root)
    minute, received = 0, 0

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def persist():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 30)
                except TimeoutError:
                    pass
                try:
                    await run_in_threadpool(store.flush, today())
                except OSError:
                    # Retain pending counters and retry on the next tick.
                    print("Counter storage unavailable", flush=True)

        worker = asyncio.create_task(persist())
        try:
            yield
        finally:
            stop.set()
            await worker

    async def accept(request: Request):
        nonlocal minute, received
        if request.url.query or request.headers.get("content-type") != "application/json":
            return Response(status_code=400)
        if not request.headers.get("content-length", "").isdecimal():
            return Response(status_code=411)
        length = request.headers["content-length"]
        if len(length) > 3 or int(length) > MAX_BYTES:
            return Response(status_code=413)
        # Bound work globally without using IPs, cookies or client identifiers.
        now = int(monotonic() // 60)
        if now != minute:
            minute, received = now, 0
        if received >= 600:
            return Response(status_code=429)
        received += 1
        try:
            data = bytearray()
            async with asyncio.timeout(3):
                async for chunk in request.stream():
                    if len(data) + len(chunk) > MAX_BYTES:
                        return Response(status_code=413)
                    data.extend(chunk)
            event = json.loads(data.decode("ascii"), object_pairs_hook=unique)
        except (ValueError, TimeoutError):
            return Response(status_code=400)
        if len(data) != int(length) or not valid(event):
            return Response(status_code=400)
        await run_in_threadpool(store.count, today(), event)
        return Response(status_code=202)

    async def health(request):
        return Response("Repo2RLEnv usage collector", media_type="text/plain")

    return Starlette(
        routes=[Route("/", health), Route("/v1/count", accept, methods=["POST"])], lifespan=lifespan
    )


def dashboard(root: Path):
    from packages.usage.view import render

    def home(request):
        span = request.query_params.get("days", "30")
        if span not in ("7", "30", "90"):
            return Response(status_code=400)
        _, days = load(root)
        return HTMLResponse(
            render(days, today(), int(span)),
            headers={
                "Cache-Control": "private, no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "Referrer-Policy": "no-referrer",
            },
        )

    return Starlette(routes=[Route("/", home)])


def create():
    root = Path("/data/usage")
    if not root.is_dir():
        raise RuntimeError("Missing counter volume")
    if os.environ["SPACE_ID"] == "FineEnvs/repo2rlenv-usage":
        return collector(root)
    if os.environ["SPACE_ID"] == "FineEnvs/repo2rlenv-usage-dashboard":
        return dashboard(root)
    raise RuntimeError("Unknown Space")
