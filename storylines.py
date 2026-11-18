"""Storylines: on quiet days, follow the news behind the hottest markets and post only real new chapters.

A storyline = one Polymarket event we watch (its markets, a name, search terms, its chapters so far).
Every CHECK_EVERY (3 h):
  1. open storylines for the hottest events (max MAX_OPEN), retire ones that went quiet for a week or closed
  2. per storyline: fetch fresh headlines, keep those naming the storyline's specific terms (code filter)
  3. the local model picks the ONE headline that moves the story forward from the last chapter, or none
  4. a chapter = that headline + how it connects + how the linked market moved since the last check
Posting: at most MAX_POSTS_DAY chapter posts a day (the ones with a market move first), a morning digest at
DIGEST_HOUR local time. Chapters that aren't posted are still kept, so the thread stays complete.
All facts in messages come from headlines and prices; the model's "connects" sentence is dropped if it adds numbers.

    python storylines.py --tick      # one check now (no posts with --no-send)
    python storylines.py --digest    # send the morning digest now
    python storylines.py --show      # print the storylines
"""
import json
import os
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
RUNTIME = Path(os.environ.get("DATA_DIR", ROOT / "data"))
STATE_F = RUNTIME / "storylines.json"
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("STORY_LOCAL_MODEL", "qwen2.5:7b-instruct")
JUDGE_MODEL = os.environ.get("STORY_JUDGE_MODEL", "qwen3:8b")   # picks the headline: better at saying "none"
MAX_OPEN, CHECK_EVERY, MAX_POSTS_DAY = 8, 3 * 3600, 3
DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", 8))
UTC_OFFSET = float(os.environ.get("LOCAL_UTC_OFFSET", 1))        # Morocco
QUIET_DAYS, MOVE = 7, 0.03
_busy = threading.Lock()
PLACES = {"Iran", "Israel", "United States", "US", "U.S", "France", "Spain", "Russia", "Ukraine", "China", "Venezuela",
          "Iranian", "Israeli", "French", "Spanish", "American"}


def now():
    return int(time.time())


def local(ts=None):
    return datetime.fromtimestamp(ts or now(), timezone.utc) + timedelta(hours=UTC_OFFSET)


def load():
    try:
        return json.loads(STATE_F.read_text(encoding="utf-8"))
    except Exception:
        return {"lines": {}, "posts": [], "digest_day": "", "last_check": 0}


def save(st):
    tmp = STATE_F.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_F)


def norm(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower())[:80]


# ---------------------------------------------------------------- model
def llm(prompt, props, model=None):
    schema = {"type": "object", "properties": props, "required": list(props)}
    model = model or MODEL
    extra = {"think": False} if "qwen3" in model else {}        # Qwen3: answer directly, no hidden reasoning pass
    body = json.dumps({"model": model, "stream": False, "format": schema, **extra,
                       "messages": [{"role": "system", "content": "You are a careful news analyst following one story. "
                                     "You answer in JSON."}, {"role": "user", "content": prompt}],
                       "options": {"temperature": 0.2, "num_ctx": 4096, "num_thread": 3}}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(
        OLLAMA + "/api/chat", data=body, headers={"Content-Type": "application/json"}), timeout=1200))
    return json.loads(r["message"]["content"])


# ---------------------------------------------------------------- opening storylines
def hot_events(data, paper):
    """Events ranked by heat; events with an alert in the last week always qualify."""
    alerted = {p["event_slug"] for p in paper if now() - p["ts"] < 7 * 86400}
    ev = {}
    for m in data.get("markets", []):
        e = ev.setdefault(m["event_slug"], {"slug": m["event_slug"], "title": m["event"], "markets": [], "heat": 0,
                                           "place": m.get("place"), "vol": m.get("event_volume24", 0)})
        e["markets"].append(m)
        e["heat"] = max(e["heat"], m["heat"])
    for e in ev.values():
        e["rank"] = e["heat"] + 3 * (e["vol"] > 50000) + (100 if e["slug"] in alerted else 0)
    return sorted(ev.values(), key=lambda e: -e["rank"])


JUNK = re.compile(r"prediction|market|betting|odds|polymarket|deadline|politics|election\s*\d|\b(19|20)\d\d\b|"
                  r"january|february|march|april|may|june|july|august|september|october|november|december", re.I)
GENERIC = {"island", "party", "election", "elections", "general", "politics", "government", "president", "prime",
           "minister", "regime", "leader", "control", "war", "peace", "talks", "news"}


def clean_terms(terms, places):
    """Keep specific names: no dates, no market jargon, no countries, no lone first names or generic words."""
    places = {p.lower() for p in places if p}
    out = [t for t in terms if not JUNK.search(t) and t.lower() not in places and t.lower() not in GENERIC
           and not any(t.lower().startswith(p) for p in places if len(t) <= len(p) + 3)]
    multi = [t for t in out if " " in t or "-" in t]
    keep = []
    for t in out:
        tn = t.lower().replace("-", " ")
        part_of = [m.lower().replace("-", " ") for m in multi if m != t and tn in m.lower().replace("-", " ")]
        if part_of and not any(m.endswith(tn) for m in part_of):
            continue                                       # 'Jean-Luc' / 'Pedro' alone: drop; 'Mélenchon': keep
        keep.append(t)
    return list(dict.fromkeys(keep))


def overlaps(line, others):
    """Same story = same country and a shared distinctive word (country words and generic words don't count)."""
    skip = {p.lower() for p in PLACES} | GENERIC

    def words(l):
        return {w.lower() for t in l["terms"] for w in t.replace("-", " ").split() if len(w) >= 4 and w.lower() not in skip}
    mine = words(line)
    return any(o.get("place") == line.get("place") and mine & words(o) for o in others)


def open_line(e):
    import story
    top = max(e["markets"], key=lambda m: m["heat"])
    kw = story.keywords(top)
    name, terms = re.sub(r"\s*(by|before|in)\s+[^?]*\?$|\?$", "", e["title"]).strip(), []
    try:
        out = llm(f"A prediction market event: \"{e['title']}\". Main market: \"{top['question']}\".\n"
                  "Give a short name for the news storyline behind it (2-5 words), and 3-6 specific search terms "
                  "(people, organisations, places more specific than the country, key words) that headlines about "
                  "this storyline would contain.",
                  {"name": {"type": "string"}, "terms": {"type": "array", "items": {"type": "string"}}})
        name = (out.get("name") or name).strip()[:60]
        terms = [t.strip() for t in out.get("terms") or [] if isinstance(t, str) and 3 <= len(t.strip()) <= 40][:6]
    except Exception as ex:
        print("storyline naming failed:", ex, flush=True)
    caps = [w for k in kw for w in k.split() if w[:1].isupper()]
    place = e.get("place")
    specific = clean_terms(list(dict.fromkeys(terms + caps)), PLACES | {place})
    return {"id": e["slug"], "name": name, "event": e["title"], "place": place,
            "markets": [{"cond": m["cond"], "question": m["question"], "outcomes": m["outcomes"]} for m in
                        sorted(e["markets"], key=lambda m: -m["heat"])[:3]],
            "queries": list(dict.fromkeys(kw + ([f"{place} {terms[0]}"] if place and terms else []))),
            "terms": specific, "chapters": [], "seen": [], "prices": {}, "opened": now(), "last_chapter": 0,
            "status": "open", "primed": False}


# ---------------------------------------------------------------- one storyline check
def fit(title, line):
    """How many storyline terms the headline names. A headline matching only plain words ('ceasefire') must also
    name one of the event's countries, so a Gaza or Ukraine ceasefire doesn't join an Israel-Iran storyline."""
    t = title.lower()
    hits = [w for w in line["terms"] if w.lower() in t]
    strong = [w for w in hits if w[:1].isupper() or " " in w]
    if hits and not strong:
        sides = [p for p in PLACES if p.lower() in (line.get("event", "") + " " + (line.get("place") or "")).lower()]
        if not any(p.lower() in t for p in sides):
            return 0
    return len(hits)


def prices_now(line, data):
    live = {m["cond"]: m for m in data.get("markets", [])}
    out = {}
    for mk in line["markets"]:
        m = live.get(mk["cond"])
        if m:
            out[mk["cond"]] = m["prices"][0]
    return out


def check_line(line, data, log=print):
    import story
    t_end = now()
    t_start = max(line.get("checked", 0), t_end - (3 if not line["primed"] else 1) * 86400)
    heads = []
    for q in line["queries"][:2]:
        heads += story.gdelt(q, t_start, t_end) + story.google_news(q, t_start, t_end)
    seen = set(line["seen"])
    cands, uniq = [], set()
    for h in sorted(heads, key=lambda h: -h["ts"]):
        k = norm(h["title"])
        if k in seen or k in uniq:
            continue
        uniq.add(k)
        if fit(h["title"], line) >= 1:
            cands.append(h)
    line["seen"] = (line["seen"] + sorted(uniq))[-600:]
    line["checked"] = t_end
    cands = sorted(cands, key=lambda h: (-fit(h["title"], line), -h["ts"]))[:5]
    pnow = prices_now(line, data)
    moves = []
    for c, p in pnow.items():
        old = line["prices"].get(c)
        if old is not None and abs(p - old) >= MOVE:
            q = next(m["question"] for m in line["markets"] if m["cond"] == c)
            moves.append({"cond": c, "question": q, "from": old, "to": p})
    line["prices"] = pnow
    if not cands:
        log(f"  [{line['name']}] no new connected headline")
        return None
    prev = line["chapters"][-3:]
    history = "\n".join(f"- {datetime.fromtimestamp(c['ts'], timezone.utc):%b %d}: {c['headline']}" for c in prev) or \
        "(no chapters yet: pick the headline that best states where the story stands now)"
    listing = "\n".join(f"{i}. [{datetime.fromtimestamp(h['ts'], timezone.utc):%b %d}] {h['title']} ({h['source']})"
                        for i, h in enumerate(cands, 1))
    try:
        out = llm(f"STORYLINE: {line['name']} (market: {line['markets'][0]['question']})\nSO FAR:\n{history}\n\n"
                  f"NEW HEADLINES:\n{listing}\n\n"
                  "Pick the ONE headline that is a real new development in this storyline (not a repeat, not an "
                  "opinion piece, not a different topic), or 0 if none is. Then say in one short sentence how it "
                  "follows from what happened so far. Use only what the headlines say.",
                  {"pick": {"type": "integer"}, "connects": {"type": "string"}}, JUDGE_MODEL)
        pick = int(out.get("pick") or 0)
    except Exception as ex:
        log(f"  [{line['name']}] model failed: {ex}")
        return None
    if not 1 <= pick <= len(cands):
        log(f"  [{line['name']}] {len(cands)} candidates, none moves the story")
        return None
    h = cands[pick - 1]
    connects = str(out.get("connects") or "").strip()
    nums = re.findall(r"\d[\d,.]*", connects)
    if any(n not in h["title"] + " ".join(c["headline"] for c in prev) for n in nums) or len(connects) > 240:
        connects = ""
    ch = {"ts": h["ts"], "headline": h["title"], "source": h["source"], "url": h["url"], "connects": connects,
          "moves": moves, "found": t_end, "posted": False, "n": len(line["chapters"]) + 1}
    line["chapters"].append(ch)
    line["last_chapter"] = t_end
    log(f"  [{line['name']}] chapter {ch['n']}: {h['title'][:80]}")
    return ch


# ---------------------------------------------------------------- messages
def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def chapter_msg(line, ch):
    prev = line["chapters"][-2] if len(line["chapters"]) > 1 else None
    d = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%b %d")
    msg = f"📖 <b>{_esc(line['name'])} · chapter {ch['n']}</b>\n"
    if prev:
        msg += f"Last time ({d(prev['ts'])}): {_esc(prev['headline'])}\n"
    link = f'<a href="{_esc(ch["url"])}">{_esc(ch["headline"])}</a>' if ch.get("url") else _esc(ch["headline"])
    msg += f"Now ({d(ch['ts'])}): {link} ({_esc(ch['source'])})\n"
    if ch["connects"]:
        msg += f"{_esc(ch['connects'])}\n"
    for mv in ch["moves"]:
        msg += f"Market: {_esc(mv['question'])} {mv['from'] * 100:.1f}¢ → {mv['to'] * 100:.1f}¢ since the last check\n"
    if not ch["moves"]:
        msg += f"Market: {_esc(line['markets'][0]['question'])} didn't move.\n"
    return msg


def digest_msg(st, data):
    pnow = {m["cond"]: m["prices"][0] for m in data.get("markets", [])}
    lines = [l for l in st["lines"].values() if l["status"] == "open"]
    if not lines:
        return None
    out = "☀️ <b>Storylines this morning</b>\n"
    for i, l in enumerate(sorted(lines, key=lambda l: -l["last_chapter"]), 1):
        mk = l["markets"][0]
        p = pnow.get(mk["cond"])
        last = l["chapters"][-1] if l["chapters"] else None
        out += f"\n{i}. <b>{_esc(l['name'])}</b>"
        out += f" · {mk['question'][:70]} {p * 100:.0f}¢" if p is not None else ""
        if last:
            out += f"\n   Latest ({datetime.fromtimestamp(last['ts'], timezone.utc):%b %d}): {_esc(last['headline'][:140])}"
        else:
            out += "\n   No chapter yet."
    return out


def send(text):
    import alerts
    return alerts.send(text)


# ---------------------------------------------------------------- main loop hook
def tick(data, paper=(), notify=True, force=False, log=print):
    """Called after every scan (every 10 min). Cheap unless a check or the digest is due."""
    if not _busy.acquire(blocking=False):
        return
    try:
        st = load()
        t = now()
        today = local(t).strftime("%Y-%m-%d")
        PLACES.update(m.get("place") for m in data.get("markets", []) if m.get("place"))
        kept = []
        for l in sorted(st["lines"].values(), key=lambda l: l["opened"]):   # re-clean terms, close duplicates
            l["terms"] = clean_terms(l["terms"], PLACES | {l.get("place")})
            if l["status"] == "open" and overlaps(l, kept):
                l["status"] = "closed"
                log(f"  closed duplicate: {l['name']}")
            elif l["status"] == "open":
                kept.append(l)
        save(st)
        if notify and local(t).hour >= DIGEST_HOUR and st["digest_day"] != today and st["lines"]:
            msg = digest_msg(st, data)
            if msg and send(msg):
                st["digest_day"] = today
                save(st)
        if not force and t - st["last_check"] < CHECK_EVERY:
            return
        st["last_check"] = t
        # open / retire
        PLACES.update(m.get("place") for m in data.get("markets", []) if m.get("place"))
        hot = hot_events(data, list(paper))
        live_conds = {m["cond"] for m in data.get("markets", [])}
        for l in st["lines"].values():
            gone = not any(mk["cond"] in live_conds for mk in l["markets"])
            quiet = t - max(l["last_chapter"], l["opened"]) > QUIET_DAYS * 86400
            if l["status"] == "open" and (gone or quiet):
                l["status"] = "closed"
                log(f"  retired: {l['name']} ({'markets closed' if gone else 'quiet for a week'})")
        open_ids = [k for k, l in st["lines"].items() if l["status"] == "open"]
        per_place = {}
        for k in open_ids:
            p = st["lines"][k].get("place")
            per_place[p] = per_place.get(p, 0) + 1
        for e in hot:
            if len(open_ids) >= MAX_OPEN:
                break
            if e["slug"] in st["lines"] or (e.get("place") and per_place.get(e["place"], 0) >= 3):
                continue                                      # max 3 storylines per country: keep variety
            per_place[e.get("place")] = per_place.get(e.get("place"), 0) + 1
            cand = open_line(e)
            if overlaps(cand, [st["lines"][k] for k in open_ids]) or not cand["terms"]:
                log(f"  skipped: {cand['name']} (same story as an open one, or no specific terms)")
                continue
            st["lines"][e["slug"]] = cand
            open_ids.append(e["slug"])
            log(f"  opened: {st['lines'][e['slug']]['name']} terms={st['lines'][e['slug']]['terms']}")
        save(st)
        # check each open storyline
        new = []
        for k in open_ids:
            l = st["lines"][k]
            try:
                ch = check_line(l, data, log)
            except Exception as ex:
                log(f"  [{l['name']}] check failed: {ex}")
                ch = None
            if ch and l["primed"]:
                new.append((l, ch))
            l["primed"] = True
            save(st)
        # post: market moves first, within the daily cap
        st["posts"] = [p for p in st["posts"] if t - p < 86400]
        for l, ch in sorted(new, key=lambda x: -len(x[1]["moves"])):
            if len(st["posts"]) >= MAX_POSTS_DAY or not notify:
                break
            if send(chapter_msg(l, ch)):
                ch["posted"] = True
                st["posts"].append(t)
        save(st)
        log(f"storylines: {len(open_ids)} open, {len(new)} new chapter(s), {sum(1 for _, c in new if c['posted'])} posted")
    finally:
        _busy.release()


def tick_async(data, paper=()):
    threading.Thread(target=tick, args=(data, paper), daemon=True, name="storylines").start()


def public(st=None):
    st = st or load()
    return [{k: l[k] for k in ("id", "name", "event", "place", "markets", "terms", "status", "opened", "last_chapter")}
            | {"chapters": [{k: c[k] for k in ("n", "ts", "headline", "source", "url", "connects", "moves", "posted")}
                            for c in l["chapters"]]} for l in st["lines"].values()]


if __name__ == "__main__":
    RUNTIME.mkdir(parents=True, exist_ok=True)
    data = json.loads((RUNTIME / "live.json").read_text(encoding="utf-8"))
    if "--tick" in sys.argv:
        import alerts
        tick(data, alerts._load(alerts.PAPER_F, []), notify="--no-send" not in sys.argv, force=True)
    elif "--digest" in sys.argv:
        print(digest_msg(load(), data) or "no storylines yet")
        if "--no-send" not in sys.argv:
            send(digest_msg(load(), data) or "")
    for l in public():
        print(f"\n[{l['status']}] {l['name']} | terms {l['terms']}")
        for c in l["chapters"]:
            print(f"   {c['n']}. {datetime.fromtimestamp(c['ts'], timezone.utc):%b %d} {c['headline'][:90]} "
                  f"{'(posted)' if c['posted'] else ''}\n      {c['connects']}")
