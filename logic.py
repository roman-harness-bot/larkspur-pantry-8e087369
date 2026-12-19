"""Larkspur Box Desk. Rule ids (R1..R24) refer to mold.md; numbers come from policy/vN.json."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import textparse as tp
from appkit import Context, Delivery
from appkit.world import WorldError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SUCCESS = {"succeeded", "success", "successful", "settled", "completed", "complete", "ok", "paid"}
ID = re.compile(r"\b[A-Z]{1,6}-\d+\b")
_locks: dict[tuple, asyncio.Lock] = {}


def lock(*key) -> asyncio.Lock:
    return _locks.setdefault((asyncio.get_running_loop(), *key), asyncio.Lock())


class Failed(Exception):
    """A changing call was refused, or still failed after the retries (R21)."""

    def __init__(self, tool: str, error: str):
        super().__init__(f"{tool}: {error}")
        self.tool = tool


def out(status: str, summary: str) -> dict:
    return {"status": status, "summary": summary[:2000]}


def record(res, *names) -> dict:
    if isinstance(res, dict):
        for n in names:
            if isinstance(res.get(n), dict):
                return res[n]
        return res
    return {}


def ids_in(res, *names) -> list[str]:
    if isinstance(res, dict):
        res = next((res[n] for n in names if isinstance(res.get(n), list)), [])
    found = []
    for x in res if isinstance(res, list) else []:
        if isinstance(x, dict):
            x = next((x[k] for k in ("id", "ticket_id", "order_id") if x.get(k)), None)
        if x:
            found.append(str(x))
    return found


def euro(minor: int) -> str:
    return f"€{minor // 100}.{minor % 100:02d}"


async def read(ctx: Context, tool: str, args: dict, *names) -> dict | None:
    try:
        return record(await ctx.world.call(tool, args), *names)
    except WorldError as e:
        if e.retryable:
            raise
        return None


async def write(ctx: Context, tool: str, args: dict, *key) -> dict:
    """A keyed change; retried with the same key up to max_retries (R6, R21)."""
    idem = ctx.key(*key)
    for attempt in range(int(ctx.policy.get("max_retries", 0)) + 1):
        try:
            res = await ctx.world.call(tool, args, idempotency_key=idem)
            return res if isinstance(res, dict) else {"result": res}
        except WorldError as e:
            merged = "ticket_merged" in str(e)
            if merged or not e.retryable or attempt >= int(ctx.policy.get("max_retries", 0)):
                raise Failed(tool, str(e)) from e
            await asyncio.sleep(0.2 * (attempt + 1))
    raise Failed(tool, "no attempt made")


async def get_ticket(ctx: Context, tid: str) -> dict | None:
    return await read(ctx, "helpdesk_get_ticket", {"ticket_id": tid}, "ticket")


def merged_into(t: dict) -> str | None:
    return t.get("merged_into") or t.get("merged_into_ticket_id")


async def reply(ctx: Context, tid: str, text: str, *key) -> None:
    try:
        await write(ctx, "helpdesk_reply", {"ticket_id": tid, "text": text[:2000]}, *key)
    except Failed as e:
        if "ticket_merged" not in str(e):
            raise
        target = merged_into(await get_ticket(ctx, tid) or {})
        if not target:
            raise
        await write(ctx, "helpdesk_reply", {"ticket_id": target, "text": text[:2000]}, *key, "merged", target)


async def set_status(ctx: Context, tid: str, status: str, *key) -> None:
    await write(ctx, "helpdesk_set_status", {"ticket_id": tid, "status": status}, tid, "status", status, *key)


async def post(ctx: Context, text: str, *key) -> None:
    await write(ctx, "teamchat_post", {"channel": ctx.policy["team_channel"], "text": text[:2000]}, *key)


def flags(ctx: Context, tid: str) -> dict:
    return ctx.state.get("tickets", tid) or {"handoff": False, "waiting": []}


async def hand(ctx: Context, tid: str, order_id, code: str, reason: str, urgent: bool = False) -> None:
    """One team message per ticket and reason (R18)."""
    f = flags(ctx, tid)
    f["handoff"] = True
    ctx.state.put("tickets", tid, f)
    head = "URGENT: " if urgent else ""
    await post(ctx, f"{head}Please take over ticket {tid} (order {order_id or 'unknown'}): {reason}",
               tid, "handoff", code)


ACK = "A colleague will follow up with you."


async def failure(ctx: Context, tid: str, order_id, e: Failed) -> None:
    """R21: claim nothing, tell the team, leave the ticket open."""
    await hand(ctx, tid, order_id, f"failed-{e.tool}", f"R21 a call failed and was not confirmed ({e})")
    try:
        await set_status(ctx, tid, "open", "failure")
    except Failed:
        pass


# ---------------------------------------------------------------- cutoffs (R7)

async def cutoffs(ctx: Context, p: dict) -> tuple[dict, ZoneInfo]:
    """p is the policy of the case: the one in force when its ticket was received."""
    live = await read(ctx, "kitchen_get_cutoffs", {}) or {}
    table = {d: p.get(f"cutoff_{d}_box") for d in ("tue", "thu", "sat")}
    table.update(live.get("cutoffs") or {})
    tz = ZoneInfo(live.get("tz") or p["timezone"])
    if p.get("cutoff_thu_box_earliest_wins") and p.get("cutoff_thu_box"):
        thursday = date(2026, 1, 1)  # any Thursday, to compare the two "day hh:mm" values
        table["thu"] = min(table.get("thu") or p["cutoff_thu_box"], p["cutoff_thu_box"],
                           key=lambda spec: cutoff_of(thursday, {"thu": spec}, tz))
    return table, tz


def cutoff_of(box, table: dict, tz: ZoneInfo) -> datetime | None:
    spec = table.get(DAYS[box.weekday()])
    if not spec:
        return None
    day, hm = spec.lower().split()
    h, m = hm.split(":")
    back = (box.weekday() - DAYS.index(day[:3])) % 7 or 7
    return datetime.combine(box - timedelta(days=back), time(int(h), int(m)), tz)


class Boxes:
    def __init__(self, ctx: Context, day: str, table: dict, tz: ZoneInfo):
        self.now = ctx.now().astimezone(tz)
        self.today = self.now.date()
        self.day, self.table, self.tz = DAYS.index(day), table, tz

    def date_in(self, week: str):
        return tp.week_start(week) + timedelta(days=self.day)

    def next(self):
        return self.today + timedelta(days=(self.day - self.today.weekday()) % 7)

    def in_time(self, box) -> bool:
        c = cutoff_of(box, self.table, self.tz)
        return c is not None and self.now < c

    def first_open(self):
        box = self.next()
        while not self.in_time(box):
            box += timedelta(days=7)
        return box


def day_of(rec: dict) -> str | None:
    v = str(rec.get("delivery_day") or rec.get("day") or "").lower()[:3]
    return v if v in DAYS else None


def show(box) -> str:
    return f"{box:%A} {box.day} {box:%B} ({tp.iso_week(box)})"


# ---------------------------------------------------------------- photos (R24)

IMAGE_FILE = re.compile(r"\.(jpe?g|png|heic|heif|webp|gif|bmp|tiff?)(\?|$)", re.I)


def is_photo(a) -> bool | None:
    """Whether one attachment is a photo; None if its record does not say."""
    if isinstance(a, str):
        a = {"name": a}
    if not isinstance(a, dict):
        return None
    kind = str(a.get("content_type") or a.get("mime_type") or a.get("type") or a.get("kind") or "").lower()
    if kind.startswith("image") or kind in ("photo", "picture"):
        return True
    if any(IMAGE_FILE.search(str(a.get(k) or "")) for k in ("filename", "name", "url")):
        return True
    named = any("." in str(a.get(k) or "") for k in ("filename", "name"))
    return False if kind or named else None


def has_photo(ticket: dict, needed: int) -> bool | None:
    """At least `needed` photos attached to the ticket; None if the app cannot tell. Text never counts."""
    if isinstance(ticket.get("has_photo"), bool):
        return ticket["has_photo"]
    if isinstance(ticket.get("photo_count"), int):
        return ticket["photo_count"] >= needed
    for key in ("attachments", "photos"):
        files = ticket.get(key)
        if isinstance(files, list):
            seen = [True if key == "photos" else is_photo(a) for a in files]
            if seen.count(True) >= needed:
                return True
            return None if seen.count(True) + seen.count(None) >= needed else False
    count = ticket.get("attachment_count")
    if isinstance(count, int) and count < needed:
        return False
    return None


# ---------------------------------------------------------------- ticket.created

class Case:
    def __init__(self, ctx: Context, tid: str, ticket: dict, payload: dict):
        self.ctx, self.tid, self.ticket = ctx, tid, ticket
        # A case keeps the policy in force when its ticket was first received.
        ctx.state.claim("opened", tid, ctx.virtual_now)
        self.policy = ctx.policy_at(ctx.state.get("opened", tid))
        self.customer = ticket.get("customer") or ticket.get("customer_id")
        raw = "\n".join(str(ticket[k]) for k in ("subject", "text", "body") if ticket.get(k))
        self.sents = tp.clean(raw)
        self.found, self.unclear, self.safety = tp.classify(self.sents)
        self.order_id = payload.get("order_id") or ticket.get("order_id")
        mentioned = [i for i in ID.findall(" ".join(self.sents)) if i != tid and not i.startswith("TK-")]
        self.sub_id = ticket.get("subscription_id") or ticket.get("subscription")
        self.mentioned = mentioned
        self.order: dict | None = None
        self.sub: dict | None = None
        self.mismatch = False
        self.replies: list[str] = []
        self.notes: list[str] = []
        self.pending = False

    def owns(self, rec: dict) -> bool:
        return bool(self.customer) and (rec.get("customer") or rec.get("customer_id")) == self.customer

    async def load_order(self, oid: str) -> dict | None:
        rec = await read(self.ctx, "orders_get", {"order_id": oid}, "order")
        if rec is not None and not self.owns(rec):
            self.mismatch = True
            return None
        return rec

    async def load_sub(self, sid: str) -> dict | None:
        rec = await read(self.ctx, "orders_get_subscription", {"subscription_id": sid}, "subscription")
        if rec is not None and not self.owns(rec):
            self.mismatch = True
            return None
        return rec

    async def identify(self) -> None:
        """R3, R4: the order and subscription, checked against the ticket's customer."""
        kinds = set(self.found)
        order_mentions = [i for i in self.mentioned if re.match(r"[A-Z]*O-", i)]
        if not self.order_id and len(set(order_mentions)) == 1:
            self.order_id = order_mentions[0]
        if self.order_id:
            self.order = await self.load_order(self.order_id)
        for other in dict.fromkeys(self.mentioned):
            if other == self.order_id or self.mismatch:
                continue
            if other in order_mentions:
                await self.load_order(other)
            else:
                rec = await self.load_sub(other)
                if rec is not None:
                    self.sub_id, self.sub = other, rec
        if self.mismatch:
            return
        if not self.order and not self.order_id and self.customer:
            res = await read(self.ctx, "orders_search", {"customer": self.customer})
            orders = {}
            for oid in ids_in(res or {}, "order_ids", "orders", "ids"):
                rec = await self.load_order(oid)
                if rec is not None:
                    orders[oid] = rec
            fits = list(orders)
            if kinds & {"complaint_missing", "complaint_spoiled"}:
                fits = [o for o in fits if orders[o].get("delivered_at")]
            elif "address" in kinds:
                fits = [o for o in fits if not orders[o].get("delivered_at")]
            if len(fits) == int(self.ctx.policy["order_candidates_required"]):
                self.order_id, self.order = fits[0], orders[fits[0]]
            subs = {r.get("subscription_id") or r.get("subscription") for r in orders.values()} - {None}
            if not self.sub_id and len(subs) == 1:
                self.sub_id = subs.pop()
        if not self.sub_id and self.order:
            self.sub_id = self.order.get("subscription_id") or self.order.get("subscription")
        if self.sub is None and self.sub_id:
            self.sub = await self.load_sub(self.sub_id)

    def target(self, kind: str, sents: list[str], today) -> str:
        if kind == "skip":
            return tp.parse_week(" ".join(sents), today) or "next"
        if kind == "pause":
            return tp.pause_until(sents, today) or "open"
        if kind == "address":
            return (tp.new_address(sents) or "").lower()
        if kind == "swap":
            return (tp.swap_meal(sents) or "").lower()
        if kind.startswith("complaint"):
            meals = meal_list(self.sub or {})
            items, whole = tp.affected(sents, meals, meal_count(self.sub or {}))
            return "box" if whole else ",".join(sorted(items))
        return ""

    async def duplicates(self) -> dict[str, str]:
        """R5: request type -> an older open or pending ticket already asking the same."""
        ids: list[str] = []
        for q in (self.order_id, self.customer):
            if q:
                res = await read(self.ctx, "helpdesk_search", {"query": q})
                ids += ids_in(res or {}, "ticket_ids", "tickets", "ids")
        today = self.ctx.now().date()
        dups: dict[str, str] = {}
        self.history: dict[str, set] = {}
        for other in sorted(set(ids) - {self.tid}, key=number):
            t = await get_ticket(self.ctx, other)
            if not t or merged_into(t) or (t.get("customer") or t.get("customer_id")) != self.customer:
                continue
            if t.get("order_id") and self.order_id and t["order_id"] != self.order_id:
                continue
            sents = tp.clean(str(t.get("text") or t.get("body") or ""))
            found = tp.classify(sents)[0]
            status = str(t.get("status", "")).lower()
            for kind, mine in self.found.items():
                if kind not in found or self.target(kind, mine, today) != self.target(kind, found[kind], today):
                    continue
                if status in ("open", "pending") and number(other) < number(self.tid):
                    dups.setdefault(kind, other)
                if kind.startswith("complaint"):
                    self.history.setdefault(kind, set()).add(other)
        return dups


def number(tid: str) -> tuple[int, str]:
    digits = re.findall(r"\d+", tid)
    return (int(digits[-1]) if digits else 0, tid)


def meal_list(sub: dict) -> list[str]:
    meals = sub.get("meals")
    if not isinstance(meals, list):
        return []
    return [str(m.get("name") if isinstance(m, dict) else m) for m in meals]


def meal_count(sub: dict) -> int | None:
    for k in ("meals_per_box", "meal_count", "meals"):
        v = sub.get(k)
        if isinstance(v, list) and v:
            return len(v)
        if isinstance(v, int) and v > 0:
            return v
    return None


def log_change(ctx: Context, key: str, kind: str, target: str, count: int = 1) -> None:
    ctx.state.claim("changes", key, {"kind": kind, "target": target, "count": count})


async def changed(case: Case, kind: str, target: str, said: str) -> None:
    """R20: only after the service confirmed."""
    log_change(case.ctx, f"{case.tid}:{kind}", kind, target)
    case.replies.append(said)
    await post(case.ctx, f"Review: ticket {case.tid} (order {case.order_id or 'unknown'}): {said}",
               case.tid, "review", kind, target)


async def ask(case: Case, code: str, question: str) -> None:
    """One question per ticket; after that a person takes it (R18)."""
    case.replies.append(question)
    case.pending = True


async def to_person(case: Case, code: str, reason: str) -> None:
    await hand(case.ctx, case.tid, case.order_id, code, reason, case.safety)


async def do_subscription(case: Case, kind: str, sents: list[str]) -> None:
    ctx, sid, sub = case.ctx, case.sub_id, case.sub
    if kind != "cancel" and str(sub.get("status", "")).lower() == "cancelled":
        return await to_person(case, f"{kind}-cancelled", f"{kind} asked on a cancelled subscription {sid} (R18)")
    day = day_of(sub) or day_of(case.order or {})
    boxes = None
    if day:
        boxes = Boxes(ctx, day, *await cutoffs(ctx, case.policy))
    today = boxes.today if boxes else ctx.now().date()

    if kind == "cancel":
        await write(ctx, "subscription_cancel", {"subscription_id": sid}, case.tid, "cancel", sid)
        said = f"Your subscription {sid} is cancelled."
        if boxes and not boxes.in_time(boxes.next()):
            said += f" The box for {show(boxes.next())} is already packed and will still arrive."
        return await changed(case, "cancel", sid, said)

    if kind == "pause":
        until = tp.pause_until(sents, today)
        if not until:
            return await ask(case, "pause-week", "Which week would you like your pause to run until?")
        if tp.week_start(until) + timedelta(days=6) < today:
            return await ask(case, "pause-week", "That week has passed. Which week should your pause run until?")
        await write(ctx, "subscription_pause", {"subscription_id": sid, "until_week": until},
                    case.tid, "pause", sid)
        said = f"Your subscription {sid} is paused until week {until}."
        if boxes:
            said += f" The pause starts with the box for {show(boxes.first_open())}."
            if not boxes.in_time(boxes.next()):
                said += f" The box for {show(boxes.next())} is already packed and will arrive."
        return await changed(case, "pause", sid, said)

    if not boxes:
        return await to_person(case, f"{kind}-day", f"no delivery day known for subscription {sid} (R7)")

    if kind == "skip":
        week = tp.parse_week(" ".join(sents), today)
        box = boxes.date_in(week) if week else boxes.next()
        if not boxes.in_time(box):
            following = box + timedelta(days=7)
            case.replies.append(f"The box for {show(box)} is already being packed, so nothing was changed. "
                                f"Would you like us to skip the following box, {show(following)}?")
            case.pending = True
            return
        week = tp.iso_week(box)
        await write(ctx, "subscription_skip", {"subscription_id": sid, "week": week}, case.tid, "skip", sid)
        return await changed(case, "skip", sid, f"We skipped your box for {show(box)}.")

    # swap (R12): next box only
    meal = tp.swap_meal(sents)
    if not meal:
        return await ask(case, "swap-meal", "Which meal would you like to have instead?")
    box = boxes.next()
    week = tp.parse_week(" ".join(sents), today)
    if not boxes.in_time(box):
        case.replies.append(f"The box for {show(box)} is already being packed, so no meal was swapped.")
        return
    allergens = sub.get("allergens") or []
    if isinstance(allergens, str):
        allergens = [a for a in allergens.split(",") if a.strip().lower() not in ("", "none")]
    if len(allergens) > int(ctx.policy["allergen_free_threshold"]):
        return await to_person(case, "swap-allergen",
                               f"R12 confirm the meal '{meal}' is safe before swapping on subscription {sid}")
    if week and week != tp.iso_week(box):
        return await to_person(case, "swap-week", f"R12 swap asked for week {week}; only the next box can be changed")
    await write(ctx, "subscription_swap", {"subscription_id": sid, "meal": meal}, case.tid, "swap", sid)
    await changed(case, "swap", sid, f"We swapped {meal} into your box for {show(box)}.")


async def do_address(case: Case, sents: list[str]) -> None:
    ctx = case.ctx
    address = tp.new_address(sents)
    if not address:
        return await ask(case, "address", "Please send us the full new address, including the house number and town.")
    oid, order = case.order_id, case.order
    if order.get("delivered_at"):
        case.replies.append(f"Order {oid} has already been delivered, so its address was not changed.")
        return await to_person(case, "address-delivered", "R11 address change asked after delivery")
    day = day_of(order) or day_of(case.sub or {})
    if not day:
        return await to_person(case, "address-day", "R11 no delivery day known, address not changed")
    boxes = Boxes(ctx, day, *await cutoffs(ctx, case.policy))
    box = boxes.next()
    for k in ("delivery_date", "deliver_on", "week"):
        v = str(order.get(k) or "")
        if re.match(r"\d{4}-\d\d-\d\d", v):
            box = datetime.fromisoformat(v[:10]).date()
        elif re.match(r"\d{4}-W\d\d$", v):
            box = boxes.date_in(v)
    if not boxes.in_time(box):
        case.replies.append(f"The box for {show(box)} is already being packed, so the address was not changed.")
        return await to_person(case, "address-late", "R11 address change arrived after the cutoff")
    await write(ctx, "orders_update_address", {"order_id": oid, "address": address}, case.tid, "address", oid)
    await changed(case, "address", oid,
                  f"The delivery address of order {oid} (box for {show(box)}) is now: {address}.")
    # A follow-up sentence ("Use it from now on.") counts; one asking for something else does not.
    others = {s for k, v in case.found.items() if k != "address" for s in v}
    if tp.future_address([s for s in case.sents if s in sents or s not in others]):
        await to_person(case, "address-future", "R11 the customer also wants future boxes changed")


async def do_complaint(case: Case, kind: str) -> None:
    """R14 to R16, R23, R24."""
    ctx, oid, order, p = case.ctx, case.order_id, case.order, case.policy
    ref = f"direct:{case.tid}:{kind}"
    if (rec := ctx.state.get("direct", ref)) is not None:
        return await pay_direct(case, ref, rec)  # a retried delivery: same payment, same key
    sents = case.found[kind]
    meals, count = meal_list(case.sub or {}), meal_count(case.sub or {})
    items, whole = tp.affected(sents, meals, count)
    if not items and not whole and len({"complaint_missing", "complaint_spoiled"} & set(case.found)) == 1:
        items, whole = tp.affected(case.sents, meals, count)
    what = "missing" if kind == "complaint_missing" else "spoiled"
    log_change(ctx, f"{case.tid}:{kind}", kind, oid, (count or 1) if whole else max(len(items), 1))
    if not order.get("delivered_at"):
        return await to_person(case, f"{kind}-undelivered", f"R14 {what} items claimed but order not delivered")
    if not items and not whole:
        return await ask(case, "items", f"Which meals were {what}, and how many?")
    if not whole and not count:
        return await to_person(case, f"{kind}-mealcount", f"R14 meal count unknown, cannot value the {what} items")

    # Keyed by ticket and kind, so a re-run of this delivery does not see itself as a repeat.
    claimed = ctx.state.get("money_items", oid) or {}
    mine = f"{case.tid}:{kind}"
    previous = [x for k, v in claimed.items() if k != mine for x in v]
    labels = ["box"] if whole else items
    named = {x for x in labels if not x.startswith("meal ")}
    repeated = "box" in previous or (whole and previous) or named & set(previous)
    pay = await read(ctx, "payments_get", {"order_id": oid}, "payment", "payments") or {}
    paid_back = int(pay.get("refunded") or 0) + int(pay.get("credited") or 0)
    if repeated or (paid_back > 0 and case.history.get(kind)):
        return await to_person(case, f"{kind}-repeat", "R5 item already credited or refunded; no second money")

    total = int(order.get("total") or 0)
    amount = total * int(p["whole_box_percent"]) // 100 if whole else (total // count) * len(items)
    asked = sum(a for k, a in (ctx.state.get("asked", case.tid) or {}).items() if k != kind)
    remaining = pay.get("remaining")
    if remaining is None:
        return await to_person(case, f"{kind}-payment", "R14 remaining amount unknown")
    amount = min(amount, int(remaining) - asked)
    if amount <= int(p["min_money_minor"]):
        return await to_person(case, f"{kind}-nomoney", "R14 nothing can be paid for this order")

    remedy = p["default_remedy"]
    if not order.get("gift_card"):
        if tp.wants_refund(case.sents):
            remedy = "refund"
        elif kind == "complaint_spoiled" and p.get("spoiled_photo_remedy"):
            photo = has_photo(case.ticket, int(p["spoiled_photo_min_attachments"]))
            if photo is None:
                return await to_person(case, "photo-unknown",
                                       "R24 cannot tell whether a photo is attached; no money sent")
            if photo:
                remedy = p["spoiled_photo_remedy"]
                case.notes.append("R24")
    if remedy == "card_refund":
        remedy = "refund"
    described = "whole box" if whole else ", ".join(items)
    reason = (f"Ticket {case.tid}: {what} {described}; remedy {remedy}; "
              f"delivered {order.get('delivered_at')}")
    pending = {"ticket_id": case.tid, "order_id": oid, "amount": amount, "remedy": remedy,
               "reason": reason[:2000], "safety": case.safety}
    ctx.state.put("money_items", oid, {**claimed, mine: labels})

    channel, threshold = p["approval_channel"], int(p["approval_threshold_minor"])
    own_limit = p.get("approval_threshold_missing_refund_minor")
    if kind == "complaint_missing" and remedy == "refund" and own_limit is not None:
        channel, threshold = p["approval_channel_missing_refund"], int(own_limit)
        if amount > threshold:
            pending["approver"] = p["approver_missing_refund"]
            reason = f"{reason}; needs approval by {pending['approver']}"
            pending["reason"] = reason[:2000]
        else:
            case.notes.append("R23")
    if amount <= threshold:
        ctx.state.put("direct", ref, pending)
        return await pay_direct(case, ref, pending)

    res = await write(ctx, "teamchat_request_approval",
                      {"channel": channel,"subject": oid, "amount": amount, "reason": reason[:2000]},
                      case.tid, "approval", oid, kind)
    res = record(res, "approval")
    aid = str(res.get("approval_id") or res.get("id") or res.get("result"))
    ctx.state.put("pending", aid, pending)
    ctx.state.put("asked", case.tid, {**(ctx.state.get("asked", case.tid) or {}), kind: amount})
    f = flags(ctx, case.tid)
    f["waiting"] = sorted(set(f["waiting"]) | {aid})
    ctx.state.put("tickets", case.tid, f)
    case.replies.append(f"Your report about the {what} items is being reviewed.")
    case.pending = True
    case.approvals = getattr(case, "approvals", []) + [aid]


async def pay_direct(case: Case, ref: str, rec: dict) -> None:
    """R23: a payment that needs no approval."""
    case.replies.append(await pay_out(case.ctx, ref, rec))
    case.pending = case.pending or rec["remedy"] == "refund"


async def ticket_created(d: Delivery, ctx: Context) -> dict:
    tid = d.payload.get("ticket_id")
    if not tid:
        return out("rejected", "R2 no ticket_id in the delivery")
    tid = str(tid)
    async with lock("ticket", tid):
        if (first := ctx.state.get("decisions", tid)) is not None:
            return first
        ticket = await get_ticket(ctx, tid)
        if not ticket:
            return out("rejected", f"R2 ticket {tid} cannot be read")
        if str(ticket.get("status", "")).lower() in ("solved", "closed", "merged") or merged_into(ticket):
            return out("handled", f"R2 ticket {tid} is already solved, closed or merged; nothing done")
        async with lock("customer", ticket.get("customer")):
            case = Case(ctx, tid, ticket, d.payload)
            try:
                result = await work(case)
            except Failed as e:
                await failure(ctx, tid, case.order_id, e)
                result = out("handled", f"R21 {e}; nothing claimed, team told, ticket left open")
            ctx.state.put("decisions", tid, result)
    for aid in getattr(case, "approvals", []):
        if (early := ctx.state.get("early", aid)) is not None:
            await decide(ctx, aid, early)
    return result


async def work(case: Case) -> dict:
    ctx, tid = case.ctx, case.tid
    case.history = {}
    await case.identify()
    if case.mismatch:
        await hand(ctx, tid, None, "ownership", "R3 the referenced record is not this customer's", case.safety)
        await reply(ctx, tid, f"Thank you for your message. {ACK}", tid, "reply", "ack")
        await set_status(ctx, tid, "open")
        return out("handled", "R3/R18 ownership mismatch: no change, handed to a person")

    dups = await case.duplicates() if case.found else {}
    if dups and set(dups) == set(case.found) and not case.safety and not case.unclear:
        older = min(dups.values(), key=number)
        await write(ctx, "helpdesk_merge", {"ticket_id": tid, "into_ticket_id": older}, tid, "merge", older)
        return out("handled", f"R5 duplicate of {older}: merged, no other action")

    if case.safety:
        await hand(ctx, tid, case.order_id, "safety", "R13 possible food safety issue, needs a person now", True)

    complaint = any(k.startswith("complaint") for k in case.found)
    ask_money = tp.wants_refund(case.sents) and not complaint
    if ask_money or (not case.found and not case.unclear and not case.safety):
        await to_person(case, "other", "R18 request type other" + (" (money asked)" if ask_money else ""))
    if case.unclear:
        await ask(case, "unclear", "Do you want to cancel your subscription, pause it, or skip one box?")

    asked_id = False
    for kind in [k for k in ctx.policy["request_types"] if k in case.found and k not in dups]:
        need_order = kind == "address" or kind.startswith("complaint")
        items_need_sub = kind.startswith("complaint") and case.sub is None and not tp.affected(
            case.found[kind], [], None)[1]
        if (need_order and case.order is None) or (kind in ("skip", "pause", "cancel", "swap") and case.sub is None) \
                or items_need_sub:
            if not asked_id:
                asked_id = True
                await ask(case, "identify", "Please tell us your order number or subscription number so we can help.")
            continue
        try:
            if kind == "address":
                await do_address(case, case.found[kind])
            elif kind.startswith("complaint"):
                await do_complaint(case, kind)
            else:
                await do_subscription(case, kind, case.found[kind])
        except Failed as e:
            await failure(ctx, tid, case.order_id, e)

    person = flags(ctx, tid)["handoff"]
    parts = list(dict.fromkeys(case.replies))
    if person:
        parts.append(ACK)
    if parts:
        await reply(ctx, tid, " ".join(parts), tid, "reply", "outcome")
    status = "open" if person else "pending" if case.pending else "solved"
    await set_status(ctx, tid, status)
    rules = {"skip": "R8", "pause": "R9", "cancel": "R10", "address": "R11", "swap": "R12",
             "complaint_missing": "R14/R16", "complaint_spoiled": "R14/R16"}
    done = ", ".join(f"{k} ({rules[k]})" for k in case.found if k in rules) or "no recognised request (R2)"
    summary = f"{tid}: {done}; ticket {status}" + (", handed to a person (R18)" if person else "") \
        + (", URGENT (R13)" if case.safety else "") + "".join(f", {r}" for r in dict.fromkeys(case.notes))
    return out("deferred" if case.pending else "handled", summary)


# ---------------------------------------------------------------- money (R17, R19)

async def pay_out(ctx: Context, ref: str, rec: dict) -> str:
    """One money call for a decided request. Returns what to tell the customer."""
    oid, amount, remedy = rec["order_id"], int(rec["amount"]), rec["remedy"]
    if not ctx.state.get("paying", ref):
        pay = await read(ctx, "payments_get", {"order_id": oid}, "payment", "payments") or {}
        if pay.get("remaining") is None or amount > int(pay["remaining"]):
            raise Failed("payments_get", "R17 amount exceeds the remaining amount")
        ctx.state.put("paying", ref, True)
    tool = "payments_refund" if remedy == "refund" else "payments_issue_credit"
    res = await write(ctx, tool, {"order_id": oid, "amount": amount, "reason": rec["reason"]}, ref, "pay", oid)
    if remedy == "refund":
        res = record(res, "refund")
        rid = res.get("refund_id") or res.get("id")
        if rid:
            ctx.state.put("refunds", rid, {"ticket_id": rec["ticket_id"], "order_id": oid, "amount": amount})
        ctx.state.put("refund_orders", oid, {"ticket_id": rec["ticket_id"], "amount": amount})
        return f"A refund of {euro(amount)} to your card has been started."
    return f"We added {euro(amount)} of store credit for order {oid}."


async def decide(ctx: Context, aid: str, event: dict) -> dict:
    async with lock("approval", aid):
        if (first := ctx.state.get("decisions", aid)) is not None:
            return first
        rec = ctx.state.get("pending", aid)
        if rec is None:
            ctx.state.put("early", aid, event)
            return out("deferred", f"R17 approval {aid} has no pending request yet; decision kept")
        live = await read(ctx, "teamchat_get_approval", {"approval_id": aid}, "approval") or {}
        status = str(live.get("status") or "").lower()
        decision = str(event.get("decision") or "").lower()
        if status == "rejected":
            decision = "rejected"
        elif decision == "approved" and status != "approved":
            return out("deferred", f"R17 approval {aid} is not confirmed (status {status or 'unknown'}); no money moved")
        if decision not in ("approved", "rejected"):
            return out("rejected", f"R17 approval {aid}: no usable decision")
        tid, oid = rec["ticket_id"], rec["order_id"]
        f = flags(ctx, tid)
        f["waiting"] = [a for a in f["waiting"] if a != aid]
        ctx.state.put("tickets", tid, f)
        # R17: some requests count as approved only when the named person decided.
        approver = rec.get("approver")
        wrong = bool(approver) and decision == "approved" \
            and approver.lower() not in re.split(r"[^a-z]+", str(event.get("by") or "").lower())
        try:
            if wrong:
                await hand(ctx, tid, oid, f"approver-{aid}",
                           f"R17 {rec['remedy']} of {euro(int(rec['amount']))} needs {approver}'s approval; "
                           f"approval {aid} was not decided by {approver}, so nothing was paid",
                           rec.get("safety", False))
                await reply(ctx, tid, f"Thank you for waiting. {ACK}", aid, "reply", "approver")
                await set_status(ctx, tid, "open", aid)
                result = out("handled", f"R17 {aid} not decided by {approver}: no money moved, handed to a person")
            elif decision == "rejected":
                await hand(ctx, tid, oid, f"rejected-{aid}",
                           f"R17 {rec['remedy']} of {euro(int(rec['amount']))} was rejected (approval {aid})",
                           rec.get("safety", False))
                await reply(ctx, tid, f"Thank you for waiting. {ACK}", aid, "reply", "rejected")
                await set_status(ctx, tid, "open", aid)
                result = out("handled", f"R17 {aid} rejected: no money moved, handed to a person")
            else:
                said = await pay_out(ctx, aid, rec)
                await reply(ctx, tid, said, aid, "reply", "paid")
                f = flags(ctx, tid)
                status = "open" if f["handoff"] else "pending" if f["waiting"] or rec["remedy"] == "refund" \
                    else "solved"
                await set_status(ctx, tid, status, aid)
                result = out("handled", f"R17 {aid} approved: {said} Ticket {status}")
        except Failed as e:
            if e.tool == "payments_get":
                await hand(ctx, tid, oid, f"remaining-{aid}", "R17 approved amount exceeds what remains; nothing paid")
                await set_status(ctx, tid, "open", aid)
            else:
                await failure(ctx, tid, oid, e)
            result = out("handled", f"R17/R21 {aid}: {e}; no success claimed, handed to a person")
        ctx.state.put("decisions", aid, result)
        return result


async def approval_decided(d: Delivery, ctx: Context) -> dict:
    aid, event = d.payload.get("approval_id"), d.payload.get("event_id")
    if not aid:
        return out("rejected", "R17 no approval_id in the delivery")
    if event and (seen := ctx.state.get("events", event)) is not None:
        return seen
    result = await decide(ctx, str(aid), d.payload)
    if event and result["status"] == "handled":
        ctx.state.put("events", event, result)
    return result


async def refund_settled(d: Delivery, ctx: Context) -> dict:
    p = d.payload
    rid, oid, event = p.get("refund_id"), p.get("order_id"), p.get("event_id")
    ref = str(rid or oid or event or "")
    if not ref:
        return out("rejected", "R19 no refund_id or order_id in the delivery")
    async with lock("refund", ref):
        if (first := ctx.state.get("decisions", f"refund:{ref}")) is not None:
            return first
        rec = (ctx.state.get("refunds", rid) if rid else None) or (ctx.state.get("refund_orders", oid) if oid else None)
        status = str(p.get("status") or "").lower()
        if not rec:
            await post(ctx, f"Refund {rid} on order {oid} reported '{status}' but no ticket is known.",
                       ref, "handoff", "refund-unknown")
            result = out("handled", "R19 unknown refund: told the team")
        else:
            tid, oid = rec["ticket_id"], oid or rec.get("order_id")
            try:
                if status in SUCCESS:
                    amount = int(p.get("amount") or rec["amount"])
                    await reply(ctx, tid, f"Your refund of {euro(amount)} is complete.", ref, "reply", "settled")
                    f = flags(ctx, tid)
                    target = merged_into(await get_ticket(ctx, tid) or {}) or tid
                    new = "open" if f["handoff"] else "pending" if f["waiting"] else "solved"
                    await set_status(ctx, target, new, ref)
                    result = out("handled", f"R19 refund {ref} settled: customer told, ticket {new}")
                else:
                    await hand(ctx, tid, oid, f"refund-{ref}", f"R19 refund {ref} has status '{status}'")
                    await set_status(ctx, tid, "open", ref)
                    result = out("handled", f"R19 refund {ref} did not succeed: handed to a person")
            except Failed as e:
                await failure(ctx, tid, oid, e)
                result = out("handled", f"R21 {e}")
        ctx.state.put("decisions", f"refund:{ref}", result)
        return result


# ---------------------------------------------------------------- R22

async def packing_report(d: Delivery, ctx: Context) -> dict:
    now = ctx.now()
    if now is None:
        return out("rejected", "R22 no date for the report")
    week = tp.iso_week(now.astimezone(ZoneInfo(ctx.policy["timezone"])).date())
    async with lock("report"):
        if (first := ctx.state.get("decisions", f"report:{week}")) is not None:
            return first
        # The content is frozen before filing, so a retry sends the same report.
        draft = ctx.state.get("drafts", week)
        if draft is None:
            done = {k for _, keys in ctx.state.items("reported") for k in keys}
            new = [(k, v) for k, v in ctx.state.items("changes") if k not in done]
            lines = []
            for kind, label in (("skip", "skips"), ("pause", "pauses"), ("cancel", "cancellations"),
                                ("swap", "swaps"), ("address", "address changes"),
                                ("complaint_missing", "missing items"), ("complaint_spoiled", "spoiled items")):
                rows = [v for _, v in new if v["kind"] == kind]
                ids = ", ".join(sorted({str(v["target"]) for v in rows}))
                lines.append(f"{label}: {sum(v['count'] for v in rows)}" + (f" ({ids})" if ids else ""))
            draft = {"summary": (f"Week {week}. " + "; ".join(lines))[:2000], "keys": [k for k, _ in new]}
            ctx.state.put("drafts", week, draft)
        try:
            await write(ctx, "kitchen_file_packing_report", {"week": week, "summary": draft["summary"]},
                        "packing_report", week, "file")
        except Failed as e:
            await post(ctx, f"The packing report for {week} could not be filed ({e}).", week, "report-failed")
            return out("handled", f"R21 packing report {week} not filed; team told")
        ctx.state.put("reported", week, draft["keys"])
        result = out("handled", f"R22 filed {draft['summary']}")
        ctx.state.put("decisions", f"report:{week}", result)
        return result


HANDLERS = {"ticket.created": ticket_created, "approval.decided": approval_decided,
            "refund.settled": refund_settled, "schedule.packing_report": packing_report}


async def handle(d: Delivery, ctx: Context) -> dict:
    handler = HANDLERS.get(d.kind)
    if handler is None:
        return out("rejected", f"unknown delivery kind: {d.kind}")
    return await handler(d, ctx)
