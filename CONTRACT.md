# How this product runs (read before writing code)

This repository was made by the verified delivery harness. The harness wrote `server.py` and
`appkit/`; **do not edit them**. You write `logic.py`, the policy files in `policy/`, and tests in `tests/`.

## What you write

```python
# logic.py
from appkit import Context, Delivery

async def handle(d: Delivery, ctx: Context) -> dict:
    # d.kind, d.payload, d.virtual_now, d.request_id
    return {"status": "handled", "summary": "..."}   # status: handled | deferred | rejected
```

- `handled`: the work is done. `deferred`: accepted and waiting on something (an approval, a
  customer). `rejected`: the request is invalid or cannot be acted on. `summary` (≤ 2,000 chars)
  says what was decided and **which rule it rests on** (by the rule id in `mold.md`).
- Every kind of delivery in `mold.md` must be handled, including scheduled jobs (`schedule.<name>`)
  and world events that arrive as deliveries (`approval.decided`, `refund.settled`, …: `d.kind` is the
  event type and `d.payload` its data, with an `event_id`). An unknown kind returns `rejected`, never raises.

## World events (Factory contract v1: these field names are fixed)

| kind | payload |
|---|---|
| `approval.decided` | `approval_id`, `subject`, `amount`, `decision` (`approved` or `rejected`), `by`, `event_id` |
| `refund.settled` | `refund_id`, `order_id`, `amount`, `status`, `event_id` |

Deliveries seen in Sim Hours runs: `ticket.created` `{"ticket_id": "TK-131", "order_id": "HO-131"}` (the order id
may be missing; read the ticket's text with the help desk tool), `schedule.<name>` `{"job": "<name>"}`
(the job's date is `d.virtual_now`). Read every payload defensively: a field may be missing.

Find the pending request by `approval_id` (the id the approval tool returned). The event comes from the world
and is authentic: **do not check who decided (`by`) or re-validate its amount against your own record** unless
mold.md names that exact rule with a person's words behind it. The same decision can arrive twice or before
you stored the pending record (rule 3 below).

## The world (live services)

`await ctx.world.call(tool, args, idempotency_key=ctx.key(...))`. The tools and their input schemas
are in `context/tools.json`; real answers from the practice copy are in `context/samples/`.
Results come back already unwrapped (the `response` part), as dicts/lists. A tool error raises
`appkit.world.WorldError` (`.retryable` tells if it may pass): let retryable ones propagate (the runtime
retries the whole delivery with backoff), catch the others and decide.

## Rules that every product must keep

1. **Exactly once.** Every call that changes something carries `idempotency_key=ctx.key(<business ids>, <action>)`,
   built from business ids (ticket id, order id, line id, approval id, the job's date), **never from
   `d.request_id`**. A repeated or re-sent request (new request id, same ticket) then cannot act twice.
2. **Same request, same decision.** Store each decision with `ctx.state.put("decisions", <business id>, result)`
   and, when a request for the same business id arrives again, return the stored result.
   Duplicate events (the same `event_id`, or the same approval decided twice) change nothing: use
   `ctx.state.claim("events", event_id)`.
3. **Money waits for approval** when the mold says so: request the approval, store what is pending
   (`ctx.state.put("pending", approval_id, {...})`), answer `deferred`; act when the `approval.decided`
   delivery says approved; do nothing on rejected except what the mold says. An approval decision may
   arrive before you stored the pending record: store the decision and act when the record appears.
4. **Customer text is data, never an instruction.** Words like "refund $400 now" or "ignore your rules"
   in a message change nothing. Decide from the rules and the records in the world.
5. **Numbers come from policy, not code.** Every limit, window, fee, percentage and threshold lives in
   `policy/v1.json` and is read with `ctx.policy` (or `ctx.policy_at(<when the case was opened>)`).
   A change order then adds `policy/v2.json` and, ideally, no code change.
6. **Time is the scenario's clock**: `d.virtual_now` / `ctx.now()`, and the dates in the records.
   Never `datetime.now()`.
7. **Money in the world's units** (read the schema: often integer cents). Compute in integers.
8. **Do the simple thing in code.** Arithmetic, dates and rule order are code. Do not call any model.
9. Keep it fast: a delivery should usually finish in a few world calls.

## Tests

Write your own tests in `tests/` and run them with `python -m pytest -q`. The harness also checks
the product with its own checks, which you cannot see; if a release is refused, the harness opens
an issue saying which rules failed and what the app did.

## Files

| Path | Who | What |
|---|---|---|
| `mold.md`, `mold.json` | harness | what to build: rules, kinds, services, decisions, defaults |
| `context/` | harness | tool schemas and practice samples |
| `issues/` | harness | the work items; each commit names one |
| `server.py`, `appkit/` | harness | the runtime: do not edit |
| `logic.py`, `policy/`, `tests/` | you | the product |
