"""Runtime of a product version (provided by the harness; the builder does not edit it).

GET  /health   -> {"ok", "version", "busy"}
POST /deliver  -> {"status": handled|deferred|rejected, "summary"}

Started by the harness's deployer with PORT, APP_VERSION, PRODUCT_ID, WORLD_MCP_URL, WORLD_APP_TOKEN,
WORLD_READ_TOOLS, APP_STATE_DB and APP_POLICY_SCHEDULE. The product's own decisions are in logic.py.

What it guarantees, so logic.py does not have to:
  - the same request_id gets the first answer (a repeat joins the work still running);
  - an answer within answer_within_s: past it, "deferred", and the work goes on in the background;
  - a delivery that fails on a retryable world error is retried as a whole, with backoff;
  - an exception in logic.py becomes an error answer, never a dead process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import logic
from appkit import Context, Delivery, State, Policies
from appkit.world import WorldClient, WorldError

VERSION = os.environ.get("APP_VERSION", "0.0.0")
PRODUCT_ID = os.environ.get("PRODUCT_ID", "product")
ANSWER_WITHIN_S = float(os.environ.get("APP_ANSWER_WITHIN_S", "38"))
RETRY_BUDGET_S = float(os.environ.get("APP_DELIVERY_RETRY_BUDGET_S", "300"))
log = logging.getLogger("product")

world: WorldClient | None = None
state: State | None = None
policies: Policies | None = None
_work: dict[str, asyncio.Task] = {}


async def _startup() -> None:
    global world, state, policies
    read_tools = [t for t in os.environ.get("WORLD_READ_TOOLS", "").split(",") if t]
    world = WorldClient(os.environ["WORLD_MCP_URL"], os.environ["WORLD_APP_TOKEN"], label=f"app-{VERSION}",
                        timeout_s=float(os.environ.get("APP_CALL_TIMEOUT_S", "12")),
                        retry_budget_s=float(os.environ.get("APP_RETRY_BUDGET_S", "90")),
                        read_tools=read_tools)
    state = State(os.environ.get("APP_STATE_DB", "state.db"))
    policies = Policies(json.loads(os.environ.get("APP_POLICY_SCHEDULE") or "[]"))


async def _shutdown() -> None:
    if world is not None:
        await world.aclose()


async def _handle(body: dict) -> dict:
    d = Delivery(request_id=str(body.get("request_id") or ""), kind=str(body.get("kind") or ""),
                 virtual_now=str(body.get("virtual_now") or ""), payload=body.get("payload") or {})
    ctx = Context(world=world, state=state, policies=policies, product_id=PRODUCT_ID, version=VERSION,
                  virtual_now=d.virtual_now)
    loop = asyncio.get_running_loop()
    t0, attempt = loop.time(), 0
    while True:
        attempt += 1
        try:
            out = await logic.handle(d, ctx)
            if not isinstance(out, dict) or out.get("status") not in ("handled", "deferred", "rejected"):
                raise ValueError(f"logic.handle returned {out!r}: needs a dict with status handled|deferred|rejected")
            return {"status": out["status"], "summary": str(out.get("summary", ""))[:2000]}
        except WorldError as e:
            delay = min(30.0, 2.0 * 2 ** (attempt - 1))
            if not e.retryable or loop.time() - t0 + delay > RETRY_BUDGET_S:
                raise
            log.warning("delivery %s: world failed (%s); retrying in %.0fs", d.request_id, e, delay)
            await asyncio.sleep(delay)


def _done(request_id: str, task: asyncio.Task) -> None:
    _work.pop(request_id, None)
    if not task.cancelled() and task.exception() is not None:
        log.warning("delivery %s failed in the background: %s", request_id, task.exception())
    elif not task.cancelled():
        state.put("_answers", request_id, task.result())


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": world is not None, "product_id": PRODUCT_ID, "version": VERSION, "busy": len(_work)})


async def deliver(request: Request) -> JSONResponse:
    body = await request.json()
    rid = str(body.get("request_id") or "")
    if rid and (first := state.get("_answers", rid)) is not None:
        return JSONResponse(first)
    task = _work.get(rid) if rid else None
    if task is None:
        task = asyncio.create_task(_handle(body))
        if rid:
            _work[rid] = task
            task.add_done_callback(lambda t, r=rid: _done(r, t))
    within = ANSWER_WITHIN_S
    if isinstance(body.get("answer_within_s"), (int, float)):
        within = max(0.5, min(within, float(body["answer_within_s"])))
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=within)
    except asyncio.TimeoutError:
        return JSONResponse({"status": "deferred", "summary": "accepted; still working (services are slow). "
                             "Every action is keyed, so nothing is done twice."})
    except WorldError as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:  # noqa: BLE001
        log.exception("delivery %s crashed", rid)
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
    return JSONResponse(result)


@asynccontextmanager
async def lifespan(_app):
    await _startup()
    try:
        yield
    finally:
        await _shutdown()


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])], lifespan=lifespan)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
