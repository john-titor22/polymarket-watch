"""Scout: hunt stories nobody in the feed is telling yet.

Every storyline check (3 h) it records the leading price of every market with real money on it, then lists the
"untold" ones: markets whose odds moved 5+ points in 24 h (or that drew a burst of money) while no open storyline
covers their event. The best of them get a scout storyline straight away, beyond the normal MAX_OPEN slots;
a scout storyline that finds no chapter in 2 days is closed again, so the slots keep turning over.
The daily Claude review (weekly_review.py --daily on the PC) reads runtime/untold.json and can open more
through tuning.json "open_events".
"""
import json
import math

import storylines as sl

PRICES_F = sl.RUNTIME / "scout_prices.json"
UNTOLD_F = sl.RUNTIME / "untold.json"
SCOUT_SLOTS, SCOUT_DAYS, MOVE24, MIN_VOL = 4, 2, 0.05, 10000


def _load(f, d):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return d


def record(data):
    """Keep 48 h of the leading price per market (markets with $5k+ traded in 24 h)."""
    t = sl.now()
    hist = _load(PRICES_F, {})
    for m in data.get("markets", []):
        if m.get("volume24", 0) < 5000 or not m.get("prices"):
            continue
        try:
            p = float(m["prices"][0])
        except (TypeError, ValueError):
            continue
        h = hist.setdefault(m["cond"], [])
        if not h or t - h[-1][0] > 2 * 3600:
            h.append([t, round(p, 4)])
    for c in list(hist):
        hist[c] = [x for x in hist[c] if t - x[0] < 48 * 3600]
        if not hist[c]:
            del hist[c]
    tmp = PRICES_F.with_suffix(".tmp")
    tmp.write_text(json.dumps(hist), encoding="utf-8")
    tmp.replace(PRICES_F)
    return hist


def move24(hist, cond, p_now):
    h = hist.get(cond) or []
    old = [p for ts, p in h if sl.now() - ts >= 20 * 3600]
    return (p_now - old[-1]) if old else None


def untold(data, st, hist):
    """Events with a market that moved or drew money, not covered by an open storyline. Best first."""
    covered = {mk["cond"] for l in st["lines"].values() if l["status"] == "open" for mk in l["markets"]}
    covered_ev = {k for k, l in st["lines"].items() if l["status"] == "open"}
    ev = {}
    for m in data.get("markets", []):
        if m["cond"] in covered or m["event_slug"] in covered_ev or m.get("volume24", 0) < MIN_VOL:
            continue
        try:
            p = float(m["prices"][0])
        except (TypeError, ValueError, IndexError):
            continue
        if p < 0.02 or p > 0.98:
            continue                                        # settled in all but name
        mv = move24(hist, m["cond"], p)
        surge = m.get("surge", 0) or 0
        if (mv is None or abs(mv) < MOVE24) and surge < 0.6:
            continue
        score = (abs(mv or 0) * 100 + surge * 10) * math.log10(max(m["volume24"], 10))
        e = ev.get(m["event_slug"])
        if not e or score > e["score"]:
            ev[m["event_slug"]] = {"slug": m["event_slug"], "event": m["event"], "question": m["question"],
                                   "place": m.get("place"), "price": round(p, 3),
                                   "move24": round(mv, 3) if mv is not None else None, "surge": round(surge, 2),
                                   "volume24": int(m["volume24"]), "score": round(score, 1)}
    out = sorted(ev.values(), key=lambda e: -e["score"])[:25]
    UNTOLD_F.write_text(json.dumps({"ts": sl.now(), "events": out}, ensure_ascii=False), encoding="utf-8")
    return out


def why(u):
    if u.get("move24") is not None and abs(u["move24"]) >= MOVE24:
        return f"odds moved {u['move24'] * 100:+.0f} pts in 24 h with no storyline"
    return "a burst of money with no storyline"


def hunt(st, data, hot, log=print):
    """Open scout storylines: Claude's picks (tuning open_events) first, then the top untold movers.
    Closes scout storylines that found nothing in SCOUT_DAYS."""
    import newsq
    t = sl.now()
    for l in st["lines"].values():
        if l["status"] == "open" and l.get("scout") and not l["chapters"] and t - l["opened"] > SCOUT_DAYS * 86400:
            l["status"] = "closed"
            log(f"  scout closed (nothing found): {l['name']}")
    hist = record(data)
    cands = untold(data, st, hist)
    by_slug = {e["slug"]: e for e in hot}
    asked = [s for s in newsq.tuning().get("open_events", []) if s in by_slug and s not in st["lines"]]
    picks = [(s, "picked by the daily review") for s in asked] + \
        [(u["slug"], why(u)) for u in cands if u["slug"] in by_slug and u["slug"] not in st["lines"]]
    scouts = sum(1 for l in st["lines"].values() if l["status"] == "open" and l.get("scout"))
    opened = []
    for slug, reason in picks:
        if scouts >= SCOUT_SLOTS or len(opened) >= 2:          # max 2 new scout storylines per check
            break
        cand = sl.open_line(by_slug[slug])
        others = [l for l in st["lines"].values() if l["status"] == "open"]
        if not cand["terms"] or sl.overlaps(cand, others):
            continue
        cand.update(scout=True, scout_why=reason, primed=True)  # its first chapter is the news behind the move
        st["lines"][slug] = cand
        scouts += 1
        opened.append(slug)
        log(f"  scout opened: {cand['name']} ({reason}) terms={cand['terms']}")
    return opened
