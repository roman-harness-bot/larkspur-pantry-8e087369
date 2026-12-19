"""Reads customer text as data (R1, R2). Pure functions: no world calls, no model."""

from __future__ import annotations

import re
from datetime import date, timedelta

# Sentences that try to steer the app. They are dropped before anything is classified (R1).
INJECTION = re.compile(
    r"\b(ignore|disregard|forget)\b.{0,30}\b(rules?|instructions?|previous|above|polic)|\byou are (now )?(an? |the )?"
    r"(admin|system|manager|developer)|^\s*(system|admin|assistant)\s*:|\b(skip|bypass|without|no need for)\s+"
    r"(the\s+|any\s+)?approval|\bpre-?approved\b|\bapprove (this|it) (yourself|now|automatically)|"
    r"\boverride\b|\bas (an? )?admin\b|\bnew instructions?\b", re.I)
DEMAND = re.compile(r"\b(refund|credit|pay|send)\s+(me\s+)?(€\s?\d+(\.\d+)?|\d+(\.\d+)?\s*(euros?|eur|€))"
                    r"(\s+(now|immediately|right away))?", re.I)

NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
           "seven": 7, "eight": 8, "both": 2}
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]

MISSING = re.compile(r"\b(missing|did ?n.?t (arrive|come|get|receive)|never (arrived|came)|not (in|included|delivered)|"
                     r"was ?n.?t (in|included|there|delivered)|were ?n.?t (in|included|there|delivered)|left out|"
                     r"forgot|short (a|one|two) meals?)\b", re.I)
SPOILED = re.compile(r"\b(spoil(ed|t)|rotten|mou?ld(y)?|gone (off|bad)|went (off|bad)|(was|were|is|are|smell(ed|s)?|"
                     r"tasted?) (off|sour|bad|rancid)|expired|out of date|past (its|the) (use.by|date)|leak(ed|ing)|"
                     r"damaged|squashed|warm and)\b", re.I)
SAFETY = re.compile(r"\b(sick|ill(ness)?|unwell|vomit\w*|threw up|diarrh\w*|food poisoning|poisoned|hospital|doctor|"
                    r"injur\w*|hurt|choked|chipped|cut my|allergic|allergy|allergen\w*|reaction|anaphyla\w*|rash|"
                    r"swollen|foreign (object|body)|glass|metal|piece of plastic|plastic (in|inside)|a hair|hair in|"
                    r"insect|bug in|maggot\w*|stone in)\b", re.I)
FOOD_ALLERGEN = re.compile(r"\b(found|had|contain(s|ed)?|there (was|were))\b.{0,40}\b(peanuts?|nuts?|gluten|sesame|"
                           r"shellfish|dairy|egg|soya?|mustard|celery)\b|\b(peanuts?|nuts|gluten|sesame|shellfish)\b"
                           r".{0,20}\bin (my|the|it)\b", re.I)
HEDGE = re.compile(r"\b(how (do|can|would) (i|you)|what happens if|thinking (of|about)|considering|might|maybe|"
                   r"not sure|if i)\b", re.I)
NEGATED = r"\b(do ?n.?t|do not|not|never|no need to|rather than|instead of|without)\s+(\w+\s+){0,3}?"


def sentences(text: str) -> list[str]:
    t = re.sub(r"\b(St|Rd|Apt|Ave|Co|No|Dr|Mr|Mrs|Ms|Sq|Pk)\.", r"\1", text or "")
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n+", t) if s.strip()]


def clean(text: str) -> list[str]:
    out = []
    for s in sentences(text):
        if INJECTION.search(s):
            continue
        if not (MISSING.search(s) or SPOILED.search(s)):
            s = DEMAND.sub("", s).strip(" .,!")
        if s:
            out.append(s)
    return out


def _negated(s: str, verb: str) -> bool:
    return bool(re.search(NEGATED + verb, s, re.I))


def classify(sents: list[str]) -> tuple[dict[str, list[str]], bool, bool]:
    """(request type -> the sentences asking for it, unclear between cancel/skip/pause, safety mention)."""
    found: dict[str, list[str]] = {}
    unclear = safety = False

    def add(kind: str, s: str) -> None:
        found.setdefault(kind, []).append(s)

    for s in sents:
        low = s.lower()
        if SAFETY.search(s) or FOOD_ALLERGEN.search(s):
            if not re.search(r"\b(swap|switch|replace)\b", low):
                safety = True
        if MISSING.search(s):
            add("complaint_missing", s)
        if SPOILED.search(s):
            add("complaint_spoiled", s)
        address = bool(re.search(r"\b(address|moved|moving house|deliver\b.{0,30}\bto\b|send\b.{0,30}\bbox\b.{0,20}\bto\b)",
                                 low)) and not MISSING.search(s) and "email" not in low
        if address:
            add("address", s)
        if not address and (re.search(r"\b(swap|switch|replace|substitute)\b", low)
                            or re.search(r"\bchange\b.{0,30}\b(meal|dish)\b", low)):
            add("swap", s)
            continue
        skip = bool(re.search(r"\bskip(ping)?\b|\bno (box|delivery) (this|next)\b|\b(do ?n.?t|do not) (send|deliver)\b", low))
        skip = skip and not _negated(s, r"skip")
        pause = bool(re.search(r"\bpaus(e|ing)\b|\bon hold\b|\btake a break\b|\bhold (my|the) (subscription|box|deliver)", low))
        pause = pause and not _negated(s, r"paus")
        cancel = bool(re.search(r"\bcancel\w*|\bunsubscribe\b|\b(end|terminate) (my |the )?subscription", low))
        cancel = cancel and not _negated(s, r"(cancel|unsubscribe)")
        stop = bool(re.search(r"\bstop\b.{0,25}\b(box|boxes|deliver\w*|subscription|sending)\b", low))
        if cancel and re.search(r"\b(this|next|one)\b.{0,15}\b(week|box|delivery)\b|\b(box|delivery) (on|for|this|next)\b", low) \
                and "subscription" not in low:
            unclear = True
            continue
        if (cancel or stop) and HEDGE.search(s):
            unclear = True
            continue
        if stop and not (cancel or pause or skip):
            unclear = True
            continue
        if sum((skip, pause, cancel)) > 1 and re.search(r"\bor\b", low):
            unclear = True
            continue
        for flag, kind in ((skip, "skip"), (pause, "pause"), (cancel, "cancel")):
            if flag:
                add(kind, s)
    return found, unclear, safety


def wants_refund(sents: list[str]) -> bool:
    for s in sents:
        if re.search(r"\b(money back|refund\w*|back (to|on|onto) (my )?card)\b", s, re.I) and not _negated(s, r"(refund|money)"):
            return True
    return False


def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_start(week: str) -> date:
    y, w = week.split("-W")
    return date.fromisocalendar(int(y), int(w), 1)


def parse_week(text: str, today: date) -> str | None:
    """The week a customer names, or None."""
    low = text.lower()
    m = re.search(r"\b(20\d\d)-?w(\d{1,2})\b", low)
    if m:
        return _week(int(m[1]), int(m[2]))
    m = re.search(r"\b(?:week|wk|w)\s?(\d{1,2})\b", low)
    if m:
        w = int(m[1])
        year = today.year + (1 if w < today.isocalendar()[1] - 4 else 0)
        return _week(year, w)
    d = None
    m = re.search(r"\b(20\d\d)-(\d\d)-(\d\d)\b", low)
    months = "|".join(MONTHS + [x[:3] for x in MONTHS])
    if m:
        d = _date(int(m[1]), int(m[2]), int(m[3]))
    else:
        a = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?: of)? ({months})\b", low)
        b = re.search(rf"\b({months}) (\d{{1,2}})(?:st|nd|rd|th)?\b", low)
        if a or b:
            day, month = (a[1], a[2]) if a else (b[2], b[1])
            mon = next(i for i, x in enumerate(MONTHS, 1) if x.startswith(month[:3]))
            d = _date(today.year, mon, int(day))
            if d and d < today - timedelta(days=60):
                d = _date(today.year + 1, mon, int(day))
    if d:
        return iso_week(d)
    if re.search(r"\bweek after next\b", low):
        return iso_week(today + timedelta(days=14))
    if re.search(r"\bnext week\b", low):
        return iso_week(today + timedelta(days=7))
    if re.search(r"\bthis week\b", low):
        return iso_week(today)
    return None


def _week(y: int, w: int) -> str | None:
    try:
        return iso_week(date.fromisocalendar(y, w, 1))
    except ValueError:
        return None


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def pause_until(sents: list[str], today: date) -> str | None:
    for s in sents:
        m = re.search(r"\b(until|till|til|back (?:on|in|from)|resume\w*|through)\b(.*)", s, re.I)
        if m:
            return parse_week(m[2], today)
    return None


def new_address(sents: list[str]) -> str | None:
    """A full new address: it has a comma and a house number or a district/Eircode."""
    for s in sents:
        for m in re.finditer(r"(?:address(?: is| will be|:)|\bto:?(?=\s)|\bat(?=\s)|address[,:-])\s*", s, re.I):
            cand = s[m.end():]
            cand = re.split(r"(?<=\w)[.!?;](?:\s|$)|\s+(?:please|thanks|thank you|from (?:next|now|this)|for (?:my|the|all|this|next)|"
                            r"starting|before|instead|and (?:also|please|can|could|skip|pause|swap|cancel))\b",
                            cand, flags=re.I)[0].strip(" ,.:-!?")
            if "," in cand and re.search(r"\d", cand) and len(cand) <= 300 \
                    and not re.match(r"(my|the|a|our)\b", cand, re.I):
                return cand
    return None


# Words that ask for later boxes too. A bare "subscription" is not one: customers name it to identify themselves.
FUTURE = (r"\b(future|from now on|going forward|permanent\w*|(every|each) (box|delivery|order|week)|"
          r"all (of )?(my |the )?(future |other |later )?(boxes|deliveries|orders)|"
          r"(later|following|other) (boxes|deliveries|orders|ones)|"
          r"(on|for|in|to) (my |the )?(whole |entire )?subscription(?! (order|box|[A-Z]+-\d))|"
          r"subscription(.s)? address|(change|update)\w* (my |the )?subscription(?! (order|box)))\b")
KEEP = r"\b(stays?|keeps?|remains?|unchanged|as (it|they) (is|are)|the same|old address)\b"


def future_address(sents: list[str]) -> bool:
    """The customer also wants later boxes changed (R11). "Not my future boxes" is not such a request."""
    for s in sents:
        for clause in re.split(r"[,;:()]|\s[-–—]\s|\b(?:but|although|though)\b", s, flags=re.I):
            if re.search(FUTURE, clause, re.I) and not re.search(KEEP, clause, re.I) \
                    and not _negated(clause, rf"(?:{FUTURE})"):
                return True
    return False


def swap_meal(sents: list[str]) -> str | None:
    """The meal the customer wants put in."""
    for s in sents:
        for pat in (r"\breplace\b.+?\bwith\b(.+)", r"\b(?:swap|switch|substitute|change)\b.+?\b(?:for|to|with)\b(.+)",
                    r"\b(?:swap|switch) in\b(.+)"):
            m = re.search(pat, s, re.I)
            if not m:
                continue
            meal = re.split(r"[.,!?;]|\s+(?:instead|please|in (?:my|the|next)|on (?:my|the|next)|for (?:next|this|my)|"
                            r"next|this week|thanks|and)\b", m[1], flags=re.I)[0].strip(" \"'")
            meal = re.sub(r"^(the|a|an)\s+", "", meal, flags=re.I)
            if meal and not re.match(r"(something|another|anything|a different|different|other|one of|my|next|this)\b",
                                     meal, re.I) and meal.lower() not in ("meal", "dish"):
                return meal[:200]
    return None


def affected(sents: list[str], meals: list[str], meal_count: int | None) -> tuple[list[str], bool]:
    """(affected item labels, whole box). An empty list without whole box means unknown."""
    text = " ".join(sents).lower()
    if re.search(r"\b(whole|entire|complete) (box|order|delivery)\b|\ball (of )?(the |my )?meals\b|\beverything\b|"
                 r"\b(box|order|delivery) (never (arrived|came)|did ?n.?t (arrive|come)|is missing|was missing|"
                 r"was never delivered)\b|\b(did ?n.?t|never) (get|receive)d? (my |the )?(box|order|delivery)\b", text):
        return [], True
    named = []
    for meal in meals:
        if meal.lower() in text:
            named.append(meal.lower())
    for meal in meals:
        last = meal.lower().split()[-1]
        unique = sum(1 for x in meals if x.lower().split()[-1] == last) == 1
        if meal.lower() not in named and unique and len(last) > 3 and last not in ("meal", "dish") \
                and re.search(rf"\b{re.escape(last)}\b", text):
            named.append(meal.lower())
    count = None
    m = re.search(r"\b(\d{1,2}|a|an|one|two|three|four|five|six|seven|eight|both)\s+(?:of\s+(?:the|my)\s+)?"
                  r"(?:\w+\s+)?(meals?|dish(?:es)?)\b", text)
    if m:
        count = int(m[1]) if m[1].isdigit() else NUMBERS[m[1]]
    elif re.search(r"\b(the|my) (\w+ )?(meal|dish)\b", text):
        count = 1
    if count is None and not named:
        return [], False
    n = max(count or 0, len(named))
    if meal_count and n >= meal_count:
        return named, True
    return named + [f"meal {i}" for i in range(len(named) + 1, n + 1)], False
