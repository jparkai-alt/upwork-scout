#!/usr/bin/env python3
"""
Reusable: deterministic go/skip + score for Upwork job rows.
============================================================
The Upwork Scout (plans/upwork_scout.md) uses this so every run judges jobs the same
way, in the cloud or locally. The language model finds jobs and writes drafts; this file
decides which jobs are worth Jason's Connects.

Input  : a JSON list of job rows exactly as the Upwork MCP returns them
         (find_jobs search / smart_search). A row may also carry `client_record`,
         `connects_cost` and `job_activity` copied from find_jobs action=get.
Output : the same rows with a `scout` block {decision, score, reasons, lane},
         sorted best first.

Usage:
    python tools/upwork_scout_rules.py window                       # print this run's window
    python tools/upwork_scout_rules.py jobs.json                    # pretty table
    python tools/upwork_scout_rules.py jobs.json --json             # machine output
    python tools/upwork_scout_rules.py jobs.json --since 2026-12-01T19:00:00Z
                                    # judge only jobs published at/after --since

Dedupe without stored state: the Scout runs at fixed slots (RUN_SLOTS, Mexico City
time). Each run only reports jobs published since the PREVIOUS slot, so a job is
reported once. `window` prints that start time (UTC) plus whether this is the daily
7:00 run (which also reports invitations and, on Mondays, weekly stats).

Where the rules came from (memory: upwork-skip-signals, ghl-boundary-and-team,
retell-voice-proof-points, Nov 2026):
- Payment unverified, 50+ proposals, already hired/offered -> skip.
- The same templated title reposted by several clients in a batch -> Connects farming.
- Work Jason doesn't do (cold calling, testers, data labelling, Shopify, Meta Ads,
  French...) -> skip, however well paid.
Tune weights here, never in the prompt, so one change fixes every run.
"""

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------------ lanes (fit)
# Each lane: words matched in title + skills (lower-case, whole-word-ish), and its weight.
LANES = {
    "GoHighLevel": (["gohighlevel", "highlevel", "ghl", "go high level"], 4.0),
    "Voice agent": (["voice agent", "voice ai", "retell", "ai receptionist", "vapi", "ai phone", "ai calling agent"], 4.0),
    "WhatsApp bot": (["whatsapp"], 4.0),
    "AI chatbot": (["chatbot", "ai agent", "ai assistant", "conversational ai", "manychat", "llm agent"], 3.5),
    "Automation": (["n8n", "make.com", "zapier", "automation", "workflow"], 3.0),
    "Prompt / eval": (["prompt engineer", "llm evaluation", "ai trainer", "rlhf", "benchmark"], 2.5),
}

# Hard skips on title/skills: work outside Jason's lane or his honesty boundaries.
EXCLUDE = [
    "cold call", "telemarketing", "appointment setter", "virtual assistant", "data entry",
    "tester", "testing app", "field test", "data annotation", "data collection",
    "voice recording", "voice actor", "voice acting", "transcription", "translator",
    "shopify", "meta ads", "facebook ads", "media buyer", "saas mode",
    "french", "german", "portuguese", "recruit", "find local businesses",
    "wordpress developer", "seo specialist", "graphic design", "video editor",
    "marketer", "social media", "animator", "character design", "share a link",
]

SPANISH_HINTS = ["spanish", "español", "bilingual", "mexico", "méxico", "latam", "latin america"]
# Words that show the posting itself is written in Spanish (checked in the description).
SPANISH_TEXT = [" busco ", " buscamos ", " para ", " necesitamos ", " con experiencia ", " citas "]

MIN_HOURLY = 15.0   # skip hourly jobs whose posted max is below this
MIN_FIXED = 150.0   # skip fixed-price jobs below this budget
GO_SCORE = 7.0      # decision threshold for "go"
DRAFT_SCORE = 8.0   # the agent drafts a full proposal at or above this


# ------------------------------------------------------------------ run window
RUN_SLOTS = [7, 13, 16, 21]                  # local hours the routine fires
MX_TZ = timezone(timedelta(hours=-6))        # Mexico City: UTC-6 all year (no DST since 2022)
SLOT_GRACE_MIN = 45                          # cron fires can start a few minutes late


def run_window(now=None) -> dict:
    """Return {since_utc, slot, daily_run, weekly_run} for the run happening `now`.

    The current slot is the latest slot at or before now (+grace). `since` is the slot
    before it, so consecutive runs cover back-to-back windows with no gaps or overlap.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(MX_TZ)
    probe = now + timedelta(minutes=SLOT_GRACE_MIN)
    slots = []
    for day_back in (0, 1):
        d = (probe - timedelta(days=day_back)).date()
        slots += [datetime(d.year, d.month, d.day, h, tzinfo=MX_TZ) for h in RUN_SLOTS]
    slots = sorted(s for s in slots if s <= probe)
    current, previous = slots[-1], slots[-2]
    return {
        "since_utc": previous.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "slot_local": current.strftime("%Y-%m-%d %H:%M"),
        "daily_run": current.hour == RUN_SLOTS[0],
        "weekly_run": current.hour == RUN_SLOTS[0] and current.weekday() == 0,
    }


def published_since(row: dict, since_utc: str) -> bool:
    """True when the job was published at/after since_utc (rows with no date are kept)."""
    stamp = row.get("published_date") or row.get("created_date")
    if not stamp:
        return True
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= \
        datetime.fromisoformat(since_utc.replace("Z", "+00:00"))


# ------------------------------------------------------------------ helpers
def _money(text) -> list:
    """All amounts in '$6.00–$25.00/hr' or '6.00–25.00/hr' -> [6.0, 25.0].
    Title searches return budgets WITHOUT the $ sign, smart_search WITH it."""
    return [float(x.replace(",", "")) for x in re.findall(r"\$?(\d[\d,]*(?:\.\d+)?)", str(text or ""))]


def _has(haystack: str, needle: str) -> bool:
    return re.search(r"(?<![a-z])" + re.escape(needle) + r"(?![a-z])", haystack) is not None


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (title or "").lower()).strip()


def _hours_old(row: dict) -> float:
    stamp = row.get("published_date") or row.get("created_date")
    if not stamp:
        return 99.0
    then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - then).total_seconds() / 3600


# ------------------------------------------------------------------ core
def judge(row: dict, repost_titles: set) -> dict:
    """Return {decision, score, reasons, lane, draft} for one job row."""
    title = row.get("title", "")
    text = (title + " " + " ".join(row.get("skills") or [])).lower()
    client = row.get("client") or {}
    record = row.get("client_record") or {}
    activity = row.get("job_activity") or {}
    reasons, skip = [], []

    # ---- hard skips
    if client.get("verification_status") != "VERIFIED":
        skip.append("payment not verified")
    if row.get("applied"):
        skip.append("already applied")
    if row.get("proposals_tier") == "50+":
        skip.append("50+ proposals")
    if activity.get("total_hired") or activity.get("total_offered"):
        skip.append("client already hired/offered")
    if _norm_title(title) in repost_titles:
        skip.append("templated repost by several clients")
    for word in EXCLUDE:
        if _has(text, word):
            skip.append(f"outside lane ({word})")
            break

    amounts = _money(row.get("budget"))
    if row.get("job_type") == "hourly" and amounts and max(amounts) < MIN_HOURLY:
        skip.append(f"rate too low (max ${max(amounts):.0f}/hr)")
    if row.get("job_type") == "fixed" and amounts and max(amounts) < MIN_FIXED:
        skip.append(f"budget too low (${max(amounts):.0f})")

    # ---- fit (0-4)
    lane, fit = None, 0.0
    for name, (words, weight) in LANES.items():
        if any(_has(text, w) for w in words) and weight > fit:
            lane, fit = name, weight
    if not lane:
        skip.append("no matching lane")
    reasons.append(f"lane: {lane or 'none'}")

    # ---- client quality (-2..+2.5)
    spent = _money(client.get("total_spent"))
    spent = spent[0] if spent else 0.0
    quality = 0.0
    if spent >= 10000:
        quality += 2.0
    elif spent >= 1000:
        quality += 1.0
    elif spent == 0:
        quality -= 1.0
        reasons.append("client has $0 spent")
    rating = client.get("rating")
    if rating is not None and client.get("total_reviews", 0) >= 3 and rating < 4.2:
        quality -= 1.5
        reasons.append(f"freelancers rate client {rating}")
    if record.get("jobs_posted", 0) >= 5 and record.get("hire_rate_percent", 100) < 20:
        quality -= 1.0
        reasons.append(f"hire rate {record.get('hire_rate_percent')}%")
    if record.get("feedback_score", 0) >= 4.8 and record.get("feedback_count", 0) >= 3:
        quality += 0.5

    # ---- competition (-1.5..+2)
    tier = row.get("proposals_tier", "")
    competition = {"Fewer than 5": 2.0, "5 to 10": 1.0, "10 to 15": 0.0,
                   "15 to 20": -0.5, "20 to 50": -1.5}.get(tier, 0.0)
    if activity.get("invited_to_interview"):
        competition -= 0.5
    reasons.append(f"proposals: {tier or 'unknown'}")

    # ---- freshness (+0..1) and Spanish edge (+1)
    age = _hours_old(row)
    fresh = 1.0 if age < 6 else 0.5 if age < 24 else 0.0
    desc = " " + str(row.get("description_snippet") or "").lower() + " "
    spanish = 1.0 if lane and (any(h in text for h in SPANISH_HINTS)
                               or sum(w in desc for w in SPANISH_TEXT) >= 2) else 0.0
    if spanish:
        reasons.append("Spanish/Mexico edge")

    score = max(0.0, min(10.0, fit + quality + competition + fresh + spanish))
    if skip:
        return {"decision": "skip", "score": round(score, 1), "reasons": skip + reasons,
                "lane": lane, "draft": False}
    decision = "go" if score >= GO_SCORE else "maybe"
    return {"decision": decision, "score": round(score, 1), "reasons": reasons,
            "lane": lane, "draft": score >= DRAFT_SCORE}


def find_reposts(rows: list) -> set:
    """Titles posted by 3+ different client countries in one batch = likely farming."""
    seen = defaultdict(set)
    for r in rows:
        seen[_norm_title(r.get("title"))].add((r.get("client") or {}).get("country"))
    return {t for t, countries in seen.items() if t and len(countries) >= 3}


def rank(rows: list) -> list:
    """Judge every row, dedupe by job id, and sort: go > maybe > skip, then score."""
    unique = {str(r.get("id")): r for r in rows}.values()
    reposts = find_reposts(list(unique))
    out = []
    for r in unique:
        r = dict(r)
        r["scout"] = judge(r, reposts)
        out.append(r)
    order = {"go": 0, "maybe": 1, "skip": 2}
    return sorted(out, key=lambda r: (order[r["scout"]["decision"]], -r["scout"]["score"]))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    if sys.argv[1] == "window":
        print(json.dumps(run_window()))
        sys.exit(0)
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    rows = data.get("jobs", data) if isinstance(data, dict) else data
    if "--since" in sys.argv:
        since = sys.argv[sys.argv.index("--since") + 1]
        rows = [r for r in rows if published_since(r, since)]
    ranked = rank(rows)
    if "--json" in sys.argv:
        print(json.dumps(ranked, ensure_ascii=False, indent=2))
    else:
        for r in ranked:
            s = r["scout"]
            print(f"{s['decision']:5} {s['score']:4}  {r.get('title','')[:70]}")
            print(f"            {'; '.join(s['reasons'])}")
