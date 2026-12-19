# Copied from the harness (harness/world.py) when this repository was made. Do not edit.
"""Client for the world's MCP tools (Sim Hours' side of the run).

One client per token:
  - factory token: view, ask_person, mark_build_complete, report_change_live, practice services
  - app token:     view, live services (used by the deployed app only)

What it guarantees:
  - Every tool that changes something must carry an idempotency_key, or the call is refused
    locally before it leaves the process. Retries reuse the same key, so a retry cannot act twice.
  - Transient failures (connection errors, HTTP 429/5xx, tool errors that say 503/unavailable)
    are retried with exponential backoff and jitter, within a total time budget.
  - ask_person is never retried once the request may have reached the server: a retried
    question could count twice against the 60-question budget.

Wire format: MCP Streamable HTTP. Answers may come as application/json or as an SSE stream;
both are handled. A session id from initialize is sent on later calls and renewed on 404.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any

import httpx


from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, default=str) + "\n")

log = logging.getLogger("harness.world")

PROTOCOL_VERSION = "2025-06-18"

# Tools that only read. Everything else that is not in CONTROL_TOOLS must carry an idempotency_key.
READ_TOOLS = frozenset({
    "view",
    "helpdesk_get_ticket", "helpdesk_customer_returns", "helpdesk_search",
    "payments_get_order", "payments_find_orders", "payments_get",
    "orders_get", "orders_search", "orders_get_subscription",
    "teamchat_get_approval", "policy_list", "policy_read", "kitchen_get_cutoffs",
})
# Run-control tools. Not money-moving and not keyed by the contract.
CONTROL_TOOLS = frozenset({"ask_person", "mark_build_complete", "report_change_live", "practice_reset"})
# Retried only when the request certainly did not reach the server (connection refused).
NO_RETRY_AFTER_SEND = frozenset({"ask_person"})

RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}
RETRYABLE_TEXT = re.compile(r"\b(503|502|504|429)\b|unavailable|temporar|timed? ?out|try again|overloaded", re.I)


class WorldError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, tool: str | None = None,
                 not_processed: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.tool = tool
        # True only when the server certainly did not act on the request (never reached it,
        # or refused the session before running the tool). Then even ask_person may be retried.
        self.not_processed = not_processed


class WorldToolError(WorldError):
    """The tool ran and answered with an error (isError, or a JSON-RPC error)."""


def idem_key(*parts: Any) -> str:
    """A stable idempotency key from business identity, e.g. idem_key("refund", ticket_id, line_id).

    Build it from what makes the action unique (ticket, line, action), never from request_id:
    Sim Hours re-sends old requests under new ids, and those must not act twice.
    """
    raw = "|".join(str(p) for p in parts)
    return "hk-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


class WorldClient:
    def __init__(self, mcp_url: str, token: str, *, label: str, call_log: Path | None = None,
                 timeout_s: float = 30.0, retry_budget_s: float = 45.0, max_attempts: int = 6,
                 http: httpx.AsyncClient | None = None, require_keys: bool = True,
                 read_tools: list[str] | tuple[str, ...] | set[str] = ()):
        if not mcp_url or not token:
            raise ValueError("WorldClient needs mcp_url and token")
        self.url = mcp_url
        self.token = token
        self.label = label                    # "factory" or "app": written to the call log
        self.require_keys = require_keys      # False only for the relay, whose tools are not world services
        # A client's own read-only tools (from their schemas: no idempotency_key), on top of READ_TOOLS
        self.read_tools = frozenset(READ_TOOLS | set(read_tools))
        self.call_log = call_log              # data/world_calls/<run>.jsonl (git-ignored)
        self.retry_budget_s = retry_budget_s
        self.max_attempts = max_attempts
        # Long keep-alive: a reused warm connection answers in ~0.3 s; a new one costs 1-2.5 s.
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10.0),
                                               limits=httpx.Limits(keepalive_expiry=120.0))
        self._owns_http = http is None
        self._session_id: str | None = None
        self._protocol: str = PROTOCOL_VERSION
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._ids = itertools.count(1)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # ---- public API -----------------------------------------------------------------------
    async def call(self, tool: str, args: dict[str, Any] | None = None, *,
                   idempotency_key: str | None = None) -> Any:
        args = dict(args or {})
        if idempotency_key:
            args["idempotency_key"] = idempotency_key
        if (self.require_keys and tool not in self.read_tools and tool not in CONTROL_TOOLS
                and not args.get("idempotency_key")):
            raise ValueError(f"{tool} changes the world and needs an idempotency_key")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.retry_budget_s
        attempt = 0
        while True:
            attempt += 1
            t0 = time.monotonic()
            try:
                await self._ensure_initialized()
                result = await self._rpc("tools/call", {"name": tool, "arguments": args})
                value = _tool_value(tool, result)
                self._log(tool, attempt, "ok", t0)
                return value
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                err: WorldError = WorldError(f"{tool}: cannot connect: {e}", retryable=True, tool=tool,
                                             not_processed=True)
            except httpx.TimeoutException as e:
                err = WorldError(f"{tool}: timed out: {e}", retryable=True, tool=tool)
            except httpx.TransportError as e:
                err = WorldError(f"{tool}: transport error: {e}", retryable=True, tool=tool)
            except WorldError as e:
                err = e

            retry = err.retryable and attempt < self.max_attempts
            if tool in NO_RETRY_AFTER_SEND and not err.not_processed:
                retry = False
            delay = min(8.0, 0.5 * 2 ** (attempt - 1)) * (0.5 + random.random())
            if retry and loop.time() + delay > deadline:
                retry = False
            self._log(tool, attempt, "retry" if retry else "error", t0, error=str(err))
            if not retry:
                raise err
            await asyncio.sleep(delay)

    async def list_tools(self) -> list[dict[str, Any]]:
        """Every tool the world offers with its input schema (follows pagination)."""
        await self._ensure_initialized()
        tools, cursor = [], None
        while True:
            result = await self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools", []))
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    async def warm(self) -> None:
        """Open the connection and the MCP session now, so the next call is fast."""
        await self._ensure_initialized()

    async def ping(self) -> None:
        """A cheap request that keeps the connection warm (MCP ping; tools/list if ping is not served)."""
        await self._ensure_initialized()
        try:
            await self._rpc("ping", {})
        except WorldToolError:
            await self._rpc("tools/list", {})

    # convenience wrappers for the run-control tools
    async def view(self) -> Any:
        return await self.call("view")

    async def mark_build_complete(self, order_id: str, release: dict[str, Any]) -> Any:
        return await self.call("mark_build_complete", {"order_id": order_id, "release": release})

    async def report_change_live(self, order_id: str, version: str, commit_sha: str = "") -> Any:
        args = {"order_id": order_id, "version": version}
        if commit_sha:
            args["commit_sha"] = commit_sha
        return await self.call("report_change_live", args)

    async def practice_reset(self) -> Any:
        return await self.call("practice_reset")

    async def ask_person(self, persona_id: str, question: str, *, conversations_dir: Path,
                         product_id: str, order_id: str, run_id: str, purpose: str = "") -> str:
        """Ask one person one question and log the exchange to conversations/<product_id>.jsonl."""
        if len(question) > 500:
            raise ValueError("ask_person questions are limited to 500 characters")
        asked_at = now_iso()
        try:
            answer = await self.call("ask_person", {"persona_id": persona_id, "question": question})
            text = answer if isinstance(answer, str) else json.dumps(answer)
            error = None
        except WorldError as e:
            text, error = "", str(e)
        append_jsonl(conversations_dir / f"{product_id}.jsonl", {
            "product_id": product_id, "order_id": order_id, "run_id": run_id, "persona_id": persona_id,
            "question": question, "answer": text, "error": error, "purpose": purpose,
            "asked_at": asked_at, "answered_at": now_iso(),
        })
        if error:
            raise WorldError(error, tool="ask_person")
        return text

    # ---- protocol -------------------------------------------------------------------------
    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            self._session_id = None
            result = await self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "verified-delivery-harness", "version": "0.1.0"},
            }, initializing=True)
            self._protocol = result.get("protocolVersion", PROTOCOL_VERSION)
            await self._notify("notifications/initialized")
            self._initialized = True

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self._protocol,
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    async def _notify(self, method: str) -> None:
        r = await self._http.post(self.url, headers=self._headers(),
                                  content=json.dumps({"jsonrpc": "2.0", "method": method}))
        if r.status_code >= 400:
            raise WorldError(f"{method}: HTTP {r.status_code}", retryable=r.status_code in RETRYABLE_HTTP)

    async def _rpc(self, method: str, params: dict, *, initializing: bool = False) -> dict:
        req_id = next(self._ids)
        body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        async with self._http.stream("POST", self.url, headers=self._headers(), content=body) as r:
            if r.status_code == 404 and self._session_id and not initializing:
                # Session expired on the server: start a new one on the next attempt.
                self._initialized = False
                raise WorldError(f"{method}: session expired", retryable=True, not_processed=True)
            if r.status_code in (401, 403):
                await r.aread()
                raise WorldError(f"{method}: HTTP {r.status_code} (token rejected or expired)", retryable=False)
            if r.status_code >= 400:
                await r.aread()
                raise WorldError(f"{method}: HTTP {r.status_code}: {r.text[:300]}",
                                 retryable=r.status_code in RETRYABLE_HTTP)
            if initializing and r.headers.get("mcp-session-id"):
                self._session_id = r.headers["mcp-session-id"]
            ctype = r.headers.get("content-type", "")
            if ctype.startswith("text/event-stream"):
                msg = await _read_sse_response(r, req_id)
            else:
                msg = json.loads(await r.aread())
        if "error" in msg:
            e = msg["error"]
            text = f"{method}: JSON-RPC {e.get('code')}: {e.get('message')}"
            raise WorldToolError(text, retryable=bool(RETRYABLE_TEXT.search(str(e.get("message", "")))))
        return msg.get("result", {})

    def _log(self, tool: str, attempt: int, outcome: str, t0: float, error: str | None = None) -> None:
        if self.call_log is None:
            return
        append_jsonl(self.call_log, {
            "at": now_iso(), "token": self.label, "tool": tool, "attempt": attempt, "outcome": outcome,
            "latency_ms": round((time.monotonic() - t0) * 1000), "error": error,
        })


async def _read_sse_response(r: httpx.Response, req_id: int) -> dict:
    """Read SSE events until the JSON-RPC response with our id arrives."""
    data_lines: list[str] = []
    async for line in r.aiter_lines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line == "" and data_lines:
            try:
                msg = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                msg = None
            data_lines = []
            if isinstance(msg, dict) and msg.get("id") == req_id and ("result" in msg or "error" in msg):
                return msg
    if data_lines:
        msg = json.loads("\n".join(data_lines))
        if msg.get("id") == req_id:
            return msg
    raise WorldError("SSE stream ended without a response", retryable=True)


def read_only_tools(tools: list[dict[str, Any]]) -> list[str]:
    """Tools that change nothing: the contract says every changing call takes an idempotency_key,
    so a tool whose input schema has no idempotency_key only reads. Run-control tools excluded."""
    out = []
    for t in tools:
        props = (t.get("inputSchema") or t.get("input_schema") or {}).get("properties") or {}
        if t.get("name") and "idempotency_key" not in props and t["name"] not in CONTROL_TOOLS:
            out.append(t["name"])
    return sorted(out)


def _tool_value(tool: str, result: dict) -> Any:
    """Unwrap a CallToolResult: structuredContent if given, else the text content (JSON if it parses)."""
    texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    text = "\n".join(texts)
    if result.get("isError"):
        raise WorldToolError(f"{tool}: {text[:500]}", retryable=bool(RETRYABLE_TEXT.search(text)), tool=tool)
    sc = result.get("structuredContent")
    if sc is not None:
        # Servers that wrap a non-object return as {"result": ...}
        value = sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    else:
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text
    return _unwrap_envelope(tool, value)


_ENVELOPE_KEYS = {"ok", "data", "error", "grade"}


def _unwrap_envelope(tool: str, value: Any) -> Any:
    """Sim Hours world tools answer {"ok", "data", "error", "grade"}; a service call's data is
    {"status": "ok"|"error", "replayed", "response", "tool"}. Return the response (or, for view and
    other plain tools, the data), and turn an error status into WorldToolError."""
    if not (isinstance(value, dict) and "ok" in value and "data" in value and set(value) <= _ENVELOPE_KEYS):
        return value
    if value.get("ok") is False or (value.get("error") and value.get("data") is None):
        msg = json.dumps(value.get("error"), default=str)
        raise WorldToolError(f"{tool}: {msg[:500]}", retryable=bool(RETRYABLE_TEXT.search(msg)), tool=tool)
    data = value["data"]
    if isinstance(data, dict) and "response" in data and "status" in data:
        resp = data["response"]
        if str(data["status"]).lower() not in ("ok", "success", "done"):
            msg = json.dumps(resp, default=str)
            raise WorldToolError(f"{tool}: {data['status']}: {msg[:500]}",
                                 retryable=bool(RETRYABLE_TEXT.search(msg)), tool=tool)
        return resp
    return data
