"""What logic.handle gets (provided by the harness; the builder does not edit it).

    async def handle(d: Delivery, ctx: Context) -> dict      # {"status": ..., "summary": ...}

ctx.world.call(tool, args, idempotency_key=...)   live services; changing calls need a key
ctx.key(*parts)                                    a stable idempotency key from business ids (never request_id)
ctx.policy / ctx.policy_at(when)                   the policy in force (policy/vN.json, by virtual time)
ctx.state.get/put/claim(ns, key, ...)              durable state shared by every version of this product
ctx.virtual_now / ctx.now()                        the scenario's clock (never the machine's)
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Delivery:
    request_id: str
    kind: str              # e.g. "ticket.created", "schedule.daily_summary", "approval.decided"
    virtual_now: str       # ISO time on the scenario's clock
    payload: dict = field(default_factory=dict)


def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class Policies:
    """APP_POLICY_SCHEDULE: [{"from": null | ISO time, "file": "policy/v1.json"}, ...] in order.
    The policy in force at a time is the last entry whose "from" is at or before it."""

    def __init__(self, schedule: list[dict]):
        self.schedule = schedule or [{"from": None, "file": "policy/v1.json"}]
        self._cache: dict[str, dict] = {}

    def _load(self, rel: str) -> dict:
        if rel not in self._cache:
            p = ROOT / rel
            self._cache[rel] = json.loads(p.read_text()) if p.exists() else {}
        return self._cache[rel]

    def at(self, when: str | None) -> dict:
        t = parse_time(when)
        chosen = self.schedule[0]
        for e in self.schedule:
            f = parse_time(e.get("from"))
            if f is None or (t is not None and f <= t):
                chosen = e
        return {**self._load(chosen["file"]), "_policy_file": chosen["file"]}


class State:
    """A small durable key-value store (SQLite), shared by every version of the product."""

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS kv (ns TEXT, k TEXT, v TEXT, PRIMARY KEY (ns, k))")
        self._lock = threading.Lock()

    def get(self, ns: str, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT v FROM kv WHERE ns=? AND k=?", (ns, str(key))).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, ns: str, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO kv (ns, k, v) VALUES (?, ?, ?)",
                             (ns, str(key), json.dumps(value, default=str)))

    def claim(self, ns: str, key: str, value: Any = True) -> bool:
        """Store value only if key is new. True for the first caller, False for every later one."""
        with self._lock:
            cur = self._db.execute("INSERT OR IGNORE INTO kv (ns, k, v) VALUES (?, ?, ?)",
                                   (ns, str(key), json.dumps(value, default=str)))
            return cur.rowcount == 1

    def items(self, ns: str) -> list[tuple[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT k, v FROM kv WHERE ns=? ORDER BY k", (ns,)).fetchall()
        return [(k, json.loads(v)) for k, v in rows]


@dataclass
class Context:
    world: Any
    state: State
    policies: Policies
    product_id: str
    version: str
    virtual_now: str

    @property
    def policy(self) -> dict:
        return self.policies.at(self.virtual_now)

    def policy_at(self, when: str | None) -> dict:
        return self.policies.at(when or self.virtual_now)

    def now(self) -> datetime | None:
        return parse_time(self.virtual_now)

    def key(self, *parts: Any) -> str:
        raw = "|".join([self.product_id, *(str(p) for p in parts)])
        return "k-" + hashlib.sha256(raw.encode()).hexdigest()[:32]
