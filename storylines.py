"""Storylines: on quiet days, follow the news behind the hottest markets and post only real new chapters.

A storyline = one Polymarket event we watch (its markets, a name, search terms, its chapters so far).
Every CHECK_EVERY (3 h):
  1. open storylines for the hottest events (max MAX_OPEN), retire ones that went quiet for a week or closed
  2. per storyline: fetch fresh headlines, keep those naming the storyline's specific terms (code filter)
     code drops: soft news (opinion, analysis, explainers, live blogs, questions; newsq.soft), headlines about
     another theatre (a Gaza ceasefire in an Israel-Iran storyline), rewordings of a chapter from the last 72 h,
     and groups the rest by event, so each candidate carries how many outlets report it and its best source
  3. the local model picks the ONE headline that moves the story forward, or none, and rates it:
     impact 1-5 on the market question, which way it leans (Yes / No / unclear), why it matters, and a 2-sentence
     "where the story stands" that is carried from chapter to chapter (the storyline's narrative)
  4. a chapter needs impact >= MIN_IMPACT; within CHAPTER_GAP of the last chapter it needs impact 5 or a price move
Posting: chapters with impact >= POST_IMPACT or a price move, at most MAX_POSTS_DAY a day; the morning digest
(DIGEST_HOUR local) carries everything else. Every message has 👍/👎/✗ buttons (alerts.py logs the votes).
All facts in messages come from headlines and prices; model sentences are dropped if they add numbers.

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
import urllib.parse
import urllib.request

import newsq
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
MIN_IMPACT, POST_IMPACT, CHAPTER_GAP = 3, 4, 12 * 3600
_busy = threading.Lock()
# other theatres: a headline that only matches plain words ("ceasefire") and names one of these, while the event
# doesn't, belongs to another story
THEATRES = {"gaza", "hamas", "lebanon", "hezbollah", "ukraine", "kyiv", "russia", "sudan", "syria", "yemen", "houthi",
            "west bank", "taiwan", "venezuela", "kashmir", "congo", "armenia", "azerbaijan"}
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
    alerted = {p["event_slug"] for p in paper if now() - p["ts"] < 7 * 86400 and not p.get("muted")}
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


NAME_JUNK = re.compile(r"\b(odds|betting|bets?|speculation|prediction|market|markets|polymarket|forecast)\b", re.I)


def event_name(title):
    return re.sub(r"\s*\b(by|before|in|through|until)\b[^?]*\?$|\?$", "", title).strip(" .")


def clean_name(name, line):
    """Storyline names are for humans: no betting jargon, and a real subject. 'Ceasefire Extension Speculation'
    has neither, so it falls back to the event ('Israel x Iran ceasefire continues')."""
    n = re.sub(r"\s{2,}", " ", NAME_JUNK.sub("", name or "")).strip(" -·:")
    caps = lambda txt: {w.lower() for w in re.findall(r"[^\W\d_]\w*", txt or "") if w[:1].isupper()}
    ref = caps(line.get("event")) | caps(" ".join(line.get("terms", []))) | caps(line.get("place")) | \
        {w.lower()[:4] for w in PLACES if w}
    proper = [w for w in re.findall(r"[^\W\d_]\w*", n) if w[:1].isupper() and (w.lower() in ref or w.lower()[:4] in ref)]
    if len(n.split()) < 2 or not proper:
        return event_name(line.get("event") or name)[:60]
    return n[:60]


def open_line(e):
    import story
    top = max(e["markets"], key=lambda m: m["heat"])
    kw = story.keywords(top)
    name, terms = event_name(e["title"]), []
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
    name = clean_name(name, {"event": e["title"], "terms": specific, "place": place})
    return {"id": e["slug"], "name": name, "event": e["title"], "place": place, "state": "", "px_hist": [],
            "markets": [{"cond": m["cond"], "question": m["question"], "outcomes": m["outcomes"], "end": m.get("end")}
                        for m in
                        sorted(e["markets"], key=lambda m: -m["heat"])[:3]],
            "queries": list(dict.fromkeys(kw + ([f"{place} {terms[0]}"] if place and terms else []))),
            "terms": specific, "chapters": [], "seen": [], "prices": {}, "opened": now(), "last_chapter": 0,
            "status": "open", "primed": False}


# ---------------------------------------------------------------- one storyline check
def fit(title, line):
    """How many storyline terms the headline names. A headline matching only plain words ('ceasefire') must also
    name one of the event's countries, so a Gaza or Ukraine ceasefire doesn't join an Israel-Iran storyline."""
    t = title.lower()
    hits = [w for w in terms(line) if w.lower() in t]
    strong = [w for w in hits if w[:1].isupper() or " " in w]
    if hits and not strong:
        ev = (line.get("event", "") + " " + (line.get("place") or "")).lower()
        sides = [p for p in PLACES if p.lower() in ev]
        if not any(p.lower() in t for p in sides):
            return 0
        theatres = THEATRES | {x.lower() for x in newsq.tuning().get("theatres", [])}
        if any(re.search(rf"\b{re.escape(x)}", t) and x not in ev for x in theatres):
            return 0                                       # 'Israel ... Gaza despite ceasefire': another theatre
    return len(hits)


def prices_now(line, data):
    live = {m["cond"]: m for m in data.get("markets", [])}
    out = {}
    for mk in line["markets"]:
        m = live.get(mk["cond"])
        if m:
            out[mk["cond"]] = m["prices"][0]
    return out


AI_TELLS = re.compile(r"\b(this development|significant(ly)?|notably|underscores?|highlights? the|amid|"
                      r"in a (major|significant) (move|development)|it remains to be seen|landscape|delve|"
                      r"cette évolution|souligne|notamment)\b", re.I)
FR_PLACES = {"France", "French"}
# Betting talk readers shouldn't get in a lead: "Bet no.", "Bad for Yes.", "Bet on Feijóo.", "parier sur".
# The odds line under the lead already says where the market stands.
BET_TALK = re.compile(r"\b(bet|bets|betting|bettors?|wagers?|gamble|punters?|(?<!at )odds|"
                      r"pari|parier|parie|parient|parieurs?)\b", re.I)
YES_NO = re.compile(r"(?<!^)\b(Yes|No|Oui|Non)\b")          # capitalised mid-sentence = the market outcome


def no_bet_talk(txt):
    """Drop every sentence of a lead that talks about the bet; keep the news ones."""
    parts = re.split(r"(?<=[.!?])\s+", (txt or "").strip())
    keep = [s for s in parts if s and not BET_TALK.search(s) and not YES_NO.search(s.strip())]
    return " ".join(keep)


def writing_rules():
    """Rules the weekly review added (runtime/writer_rules_extra.md), as one line for the judge prompt."""
    try:
        txt = (RUNTIME / "writer_rules_extra.md").read_text(encoding="utf-8")
    except Exception:
        return ""
    return " ".join(re.sub(r"^-\s*(\(\d{4}-\d\d-\d\d\)\s*)?", "", l).strip() for l in txt.splitlines()
                    if l.startswith("-"))[:1200]


def tune(line):
    return newsq.tuning().get("lines", {}).get(line["id"], {})


def terms(line):
    t = tune(line)
    drop = {x.lower() for x in t.get("drop_terms", [])} | {x.lower() for x in line.get("banned_terms", [])}
    return [w for w in dict.fromkeys(line["terms"] + t.get("add_terms", [])) if w.lower() not in drop]


def queries(line):
    t = tune(line)
    return list(dict.fromkeys(line["queries"] + t.get("add_queries", [])))


def lang(line):
    return "fr" if line.get("place") in FR_PLACES else "en"


def check_line(line, data, log=print):
    import story
    t_end = now()
    t_start = max(line.get("checked", 0), t_end - (3 if not line["primed"] else 1) * 86400)
    heads = []
    qs = queries(line)
    k = line.get("q_turn", 0) % max(1, len(qs) - 1)
    line["q_turn"] = line.get("q_turn", 0) + 1
    use = qs[:1] + qs[1:][k:k + 1]                          # the main query + one rotating angle per check
    qstats = line.setdefault("qstats", {})
    for q in use:
        fr_news = story.google_news(q, t_start, t_end, "fr") if lang(line) == "fr" else []
        got = [h for h in story.gdelt(q, t_start, t_end) + story.google_news(q, t_start, t_end) + fr_news
               if not newsq.blocked(h.get("source"))]
        heads += got
        st_q = qstats.setdefault(q, [0, 0, 0])            # runs, headlines, headlines that fit the storyline
        st_q[0] += 1
        st_q[1] += len(got)
        st_q[2] += sum(1 for h in got if fit(h["title"], line) >= 1)
    seen = set(line["seen"])
    drop = line["terms"] + sorted(PLACES)
    pool, uniq = [], set()                                  # every distinct headline in the window (corroboration)
    for h in sorted(heads, key=lambda h: -h["ts"]):
        k = norm(h["title"])
        if k not in uniq:
            uniq.add(k)
            pool.append(h)
    recent = [c for c in line["chapters"] if t_end - c.get("found", c["ts"]) < 72 * 3600]
    cands, taken, dropped = [], [], {"soft": 0, "repeat": 0}
    tstats = line.setdefault("tstats", {})                   # term -> [headlines matched, chapters, noise]
    for h in pool:
        if norm(h["title"]) in seen or fit(h["title"], line) < 1:
            continue
        hit = [w for w in terms(line) if w.lower() in h["title"].lower()]
        for w in hit:
            tstats.setdefault(w, [0, 0, 0])[0] += 1
        if newsq.soft(h["title"]):
            dropped["soft"] += 1
            for w in hit:
                tstats[w][2] += 1
            continue
        if any(newsq.same_story(h["title"], c["headline"], drop) for c in recent):
            dropped["repeat"] += 1
            continue
        if any(h in g for g in taken):
            continue
        g = newsq.cluster(h, pool, drop)
        taken.append(g)
        best = newsq.best_source(g)
        ranked = sorted(g, key=lambda x: newsq.tier(x["source"]))
        links, seen_src = [], set()
        for x in ranked:
            if x.get("url") and x["source"] not in seen_src:
                seen_src.add(x["source"])
                links.append({"s": x["source"], "u": x["url"]})
        cands.append({**best, "outlets": len(g), "sources": [x["source"] for x in ranked][:4], "links": links[:8]})
    line["seen"] = (line["seen"] + sorted(uniq))[-600:]
    line["checked"] = t_end
    cands = sorted(cands, key=lambda h: (-min(h["outlets"], 4), -fit(h["title"], line),
                                         newsq.tier(h["source"]), -h["ts"]))[:5]
    pnow = prices_now(line, data)
    moves = []
    for c, p in pnow.items():
        old = line["prices"].get(c)
        if old is not None and (abs(p - old) >= MOVE or (abs(p - old) >= 0.01 and abs(p - old) / max(old, 0.01) >= 0.25)):
            q = next(m["question"] for m in line["markets"] if m["cond"] == c)
            moves.append({"cond": c, "question": q, "from": old, "to": p})
    line["prices"] = pnow
    main = line["markets"][0]
    if main["cond"] in pnow:
        line.setdefault("px_hist", []).append([t_end, pnow[main["cond"]]])
        line["px_hist"] = [x for x in line["px_hist"] if t_end - x[0] < 8 * 86400]
    if dropped["soft"] or dropped["repeat"]:
        log(f"  [{line['name']}] dropped {dropped['soft']} soft, {dropped['repeat']} repeat(s)")
    if not cands:
        log(f"  [{line['name']}] no new connected headline")
        return None
    prev = line["chapters"][-3:]
    history = "\n".join(f"- {datetime.fromtimestamp(c['ts'], timezone.utc):%b %d}: {c['headline']}" for c in prev) or \
        "(no chapters yet: pick the headline that best states where the story stands now)"
    listing = "\n".join(f"{i}. [{datetime.fromtimestamp(h['ts'], timezone.utc):%b %d}] {h['title']} ({h['source']}"
                        + (f", {h['outlets']} outlets)" if h["outlets"] > 1 else ")")
                        for i, h in enumerate(cands, 1))
    px = pnow.get(main["cond"])
    stake = f"{main['question']}" + (f" Yes trades at {px * 100:.0f}¢" if px is not None else "") + \
        (f", resolves {main['end']}" if main.get("end") else "")
    fr = lang(line) == "fr"
    note = " ".join(x for x in (tune(line).get("editor_note"), newsq.tuning().get("style_notes"), writing_rules()) if x)
    try:
        out = llm(f"MARKET: {stake}\nSTORYLINE: {line['name']}\n" + (f"EDITOR NOTE: {note}\n" if note else "") +
                  f"WHERE IT STOOD: {line.get('state') or '(new storyline)'}\nLAST CHAPTERS:\n{history}\n\n"
                  f"NEW HEADLINES:\n{listing}\n\n"
                  "pick: the ONE headline that reports a real new development for the market question (an action, "
                  "decision, vote, poll, official statement, attack, deal), or 0 if none does. Not an opinion or "
                  "analysis piece, not campaign colour, not another country or conflict, not a last chapter reworded.\n"
                  "impact: 1-5, how much it could change the chance the market resolves Yes (1 trivia, 2 colour, "
                  "3 real but incremental, 4 significant, 5 could decide it).\n"
                  "lean: \"yes\" if it makes Yes more likely, \"no\" if less likely, \"unclear\" otherwise.\n"
                  "why: one sentence, max 25 words: what it means for the market question.\n"
                  "state: max 2 short sentences: where the story stands now, from WHERE IT STOOD, the chapters and "
                  "this headline.\n"
                  "lead: 1-2 short sentences, the way a sharp friend would text it: what happened and what it means "
                  "for the story (e.g. 'blockade looks set to last'). Plain words, active voice. Never mention the "
                  "bet, betting, odds, Yes or No: the odds are shown under the lead. No 'this development', "
                  "'significant', 'notably', 'underscores', 'amid', no hype.\n"
                  + ("Write why, state and lead in French (natural French press style).\n" if fr else "") +
                  "Use only what the headlines say. No numbers that are not in the headlines.",
                  {"pick": {"type": "integer"}, "impact": {"type": "integer"},
                   "lean": {"type": "string", "enum": ["yes", "no", "unclear"]},
                   "why": {"type": "string"}, "state": {"type": "string"}, "lead": {"type": "string"}}, JUDGE_MODEL)
        pick = int(out.get("pick") or 0)
    except Exception as ex:
        log(f"  [{line['name']}] model failed: {ex}")
        return None
    if not 1 <= pick <= len(cands):
        log(f"  [{line['name']}] {len(cands)} candidates, none moves the story")
        return None
    h = cands[pick - 1]
    impact = max(1, min(5, int(out.get("impact") or 1)))
    if impact < tune(line).get("min_impact", line.get("min_impact", MIN_IMPACT)):
        log(f"  [{line['name']}] best headline only impact {impact}: {h['title'][:70]}")
        return None
    if recent and t_end - line["last_chapter"] < CHAPTER_GAP and impact < 5 and not moves:
        log(f"  [{line['name']}] impact {impact} within {CHAPTER_GAP // 3600} h of the last chapter: held")
        return None
    facts = h["title"] + " " + " ".join(c["headline"] for c in line["chapters"]) + " " + stake

    def clean(txt, n):
        txt = re.sub(r"\s+", " ", str(txt or "")).strip()
        nums = re.findall(r"\d[\d,.]*", txt)
        return "" if len(txt) > n or any(x.strip(".,") not in facts for x in nums) else txt
    why = clean(out.get("why"), 200)
    if why and newsq.same_story(why, h["title"], (), 0.8):
        why = ""                                            # it only restated the headline
    state = no_bet_talk(clean(out.get("state"), 320))
    lead = no_bet_talk(clean(out.get("lead"), 280))
    if lead and AI_TELLS.search(lead):
        lead = ""
    if state:
        line["state"] = state
    lean = out.get("lean") if out.get("lean") in ("yes", "no") else "unclear"
    prev_px = next((c.get("price") for c in reversed(line["chapters"]) if c.get("price") is not None), None)
    ch = {"ts": h["ts"], "headline": h["title"], "source": h["source"], "url": h["url"], "connects": why,
          "outlets": h["outlets"], "sources": h["sources"], "links": h.get("links", []), "impact": impact, "lean": lean, "state": state,
          "lead": lead, "lang": lang(line),
          "price": px, "prev_price": prev_px, "moves": moves, "found": t_end, "posted": False,
          "n": len(line["chapters"]) + 1}
    for w in terms(line):
        if w.lower() in h["title"].lower():
            tstats.setdefault(w, [0, 0, 0])[1] += 1
    ch["cluster"] = [x["title"] for x in next((g for g in taken if any(y["title"] == h["title"] for y in g)), [])][:8]
    line["chapters"].append(ch)
    line["last_chapter"] = t_end
    log(f"  [{line['name']}] chapter {ch['n']} (impact {impact}, {lean}): {h['title'][:80]}")
    return ch


# ---------------------------------------------------------------- messages
def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
JOURS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]


def _d(ts, lg="en"):
    t = local(ts)
    return f"{t.day} {MOIS[t.month - 1]}" if lg == "fr" else t.strftime("%b ") + str(t.day)


def _pct(p, lg="en"):
    v = p * 100
    s = f"{v:.1f}" if v < 1 else f"{v:.0f}"
    return (s.replace(".", ",") + " %") if lg == "fr" else s + "%"


def _pts(a, b, lg="en"):
    """Change in percentage points, said plainly."""
    if a is None or b is None:
        return ""
    d = (b - a) * 100
    if abs(d) < 0.5:
        return "stable" if lg == "fr" else "flat"
    n = f"{abs(d):.0f}" if abs(d) >= 1 else f"{abs(d):.1f}"
    pl = "s" if float(n) >= 2 else ""
    if lg == "fr":
        return ("+" if d > 0 else "−") + n.replace(".", ",") + " pt" + pl
    return ("+" if d > 0 else "−") + n + " pt" + pl


FR_WORDS = re.compile(r"\b(le|la|les|des|du|une|et|est|pour|sur|dans|avec|qui|au|aux|ne|pas|à)\b", re.I)


def is_fr(text):
    return len(FR_WORDS.findall(text or "")) >= 2


def _short(h, n=90):
    h = re.sub(r"\s+[-–|]\s+[^-–|]{2,40}$", "", h).strip()        # trailing " - Outlet"
    return h if len(h) <= n else h[:n].rsplit(" ", 1)[0] + "…"


def bet(line):
    """What 'Yes' means, in a few words: 'Netanyahu stays PM'. Written once by the model, in the storyline's
    language; until then the market question."""
    b = line.get("bet") or line["markets"][0]["question"]
    return b.strip().rstrip("?") + "?" if re.match(r"(will|is|does|did|can)\s", b, re.I) else b.rstrip("?")


def _bet_pct(b, p, lg, bold=False):
    """'Sánchez becomes PM: 12%' / 'Will the Iranian regime fall before 2027? 3%'."""
    pct = f"<b>{_pct(p, lg)}</b>" if bold else _pct(p, lg)
    b = b.strip()
    sep = " " if b.endswith("?") else (" : " if lg == "fr" else ": ")
    return _esc(b) + sep + pct


def _subjects(q):
    """Proper names in the market question ('Benjamin Netanyahu', 'Israel'), the words a label must keep."""
    return {w for w in re.findall(r"[^\W\d_][\w-]*", q) if w[:1].isupper() and w.lower() not in
            {"will", "who", "what", "which", "next", "prime", "minister", "president", "presidential", "election",
             "general", "yes", "no", "by", "before"}}


def plain_question(q):
    """Fallback label: the question itself."""
    return q.strip().rstrip("?")


def ensure_labels(line, log=print):
    """Once per storyline: a human name and the bet in plain words, in the storyline's language. Both must name
    the market's subject (a name from the question); otherwise the plain question is used."""
    if line.get("bet") and line.get("labels_lang") == lang(line):
        return
    fr = lang(line) == "fr"
    q = line["markets"][0]["question"]
    subj = _subjects(q)
    try:
        out = llm(f"Prediction market question: \"{q}\" (event: {line['event']}).\n"
                  "name: the news story behind it, 2-4 words, like a newspaper section title, naming the main "
                  "person or place (e.g. 'Netanyahu's future', 'Iran regime', 'Spain election').\n"
                  "bet: what a Yes means, 2-6 plain words, naming the person or place, e.g. 'Netanyahu stays PM', "
                  "'Iran regime falls by 2027', 'Mélenchon wins in 2027'. It must mean exactly the question, nothing "
                  "else.\n" + ("Write both in French (e.g. 'Mélenchon élu en 2027').\n" if fr else ""),
                  {"name": {"type": "string"}, "bet": {"type": "string"}}, JUDGE_MODEL)
        name = clean_name(str(out.get("name") or ""), line)
        b = re.sub(r"\s+", " ", str(out.get("bet") or "")).strip(" .?")
        names_it = lambda t: any(w.lower() in t.lower() for w in subj) if subj else True
        line["bet"] = b if 2 <= len(b.split()) <= 8 and names_it(b) else plain_question(q)
        if names_it(name) and all(n in q for n in re.findall(r"\d+", name)):   # no invented years
            line["name"] = name
        line["labels_lang"] = lang(line)
    except Exception as ex:
        log(f"  labels failed for {line['name']}: {ex}")


def _odds(line, p, lg):
    return f"{_esc(bet(line))} : {_pct(p, lg)}" if lg == "fr" else f"{_esc(bet(line))}: {_pct(p, lg)}"


def market_url(line):
    return f"https://polymarket.com/event/{line['id']}"


def _market(line, lg):
    return f'📊 <a href="{_esc(market_url(line))}">{"Voir le marché sur Polymarket" if lg == "fr" else "See the market on Polymarket"}</a>'


def _links(ch):
    """Every outlet that carried the chapter: [(source, url)], best source first."""
    out = [(x["s"], x["u"]) for x in ch.get("links") or []]
    if ch.get("url") and ch["url"] not in {u for _, u in out}:
        out.insert(0, (ch["source"], ch["url"]))
    return out


def _sources_line(ch, lg, skip_first=False):
    ls = _links(ch)[1 if skip_first else 0:]
    if not ls:
        return ""
    return ("Sources : " if lg == "fr" else "Sources: ") + " · ".join(
        f'<a href="{_esc(u)}">{_esc(src)}</a>' for src, u in ls[:8])


def _trend(p, p24, lg):
    """'▲ +3 pts in 24 h' / 'no change in 24 h'."""
    if p is None or p24 is None:
        return ""
    d = (p - p24) * 100
    if abs(d) < 0.5:
        return "inchangé en 24 h" if lg == "fr" else "no change in 24 h"
    return ("▲ " if d > 0 else "▼ ") + _pts(p24, p, lg) + (" en 24 h" if lg == "fr" else " in 24 h")


def _outlets(ch, lg):
    srcs = ch.get("sources") or [ch["source"]]
    n = ch.get("outlets") or 1
    first = _esc(srcs[0])
    if n == 1:
        return first
    if lg == "fr":
        return f"{first} et {n - 1} autre{'s' if n > 2 else ''} média{'s' if n > 2 else ''}"
    return f"{first} and {n - 1} other outlet{'s' if n > 2 else ''}"


def _names():
    """The real names the stories are about: they must survive a translation."""
    st = load()
    out = set()
    for l in st["lines"].values():
        out |= {w for t in l.get("terms", []) for w in re.findall(r"[^\W\d_][\w'-]{3,}", t) if w[:1].isupper()}
        for mk in l["markets"]:
            out |= _subjects(mk["question"])
    return sorted(w for w in out if len(w) >= 4 and w not in PLACES)


def _tx(texts, lg):
    import tr
    return tr.translate(texts, lg, _names())


def chapter_msg(line, ch, lg=None):
    """Short, human: the story's name, what happened in plain words, the odds, every source and the market.
    Written in `lg` (each channel's language); pieces in the other language are translated."""
    lg = lg or ch.get("lang") or lang(line)
    body = no_bet_talk(ch.get("lead")) or _short(ch["headline"], 200)
    name, body, head, b = _tx([line["name"], body, _short(ch["headline"], 140), bet(line)], lg)
    msg = f"<b>{_esc(name)}</b>\n{_esc(body)}\n"
    if line.get("scout") and ch.get("n") == 1:
        msg = ("<i>🔎 Nouvelle histoire : la cote bouge et personne ne la suivait</i>\n" if lg == "fr" else
               "<i>🔎 New story: the odds are moving and nobody was following it</i>\n") + msg
    if ch.get("lead"):
        msg += f"<i>« {_esc(head)} »</i>\n" if lg == "fr" else f"<i>“{_esc(head)}”</i>\n"
    if ch.get("price") is not None:
        msg += "\n<b>" + _bet_pct(b, ch["price"], lg) + "</b>"
        prev = line["chapters"][-2] if len(line["chapters"]) > 1 else None
        if ch.get("prev_price") is not None and prev:
            was = _pct(ch["prev_price"], lg)
            msg += (f" · {was} le {_d(prev['found'], lg)}" if lg == "fr" else f" · was {was} on {_d(prev['found'])}") \
                if abs(ch["prev_price"] - ch["price"]) >= 0.005 else (" · stable" if lg == "fr" else " · unchanged")
        msg += "\n"
    link = f'<a href="{_esc(ch["url"])}">{_outlets(ch, lg)}</a>' if ch.get("url") else _outlets(ch, lg)
    msg += (_sources_line(ch, lg) or link) + "\n" + _market(line, lg)
    return msg


_PX_CACHE = {}


def price_at(line, data, stamps):
    """The Yes price at each moment in `stamps` (hourly Polymarket history), None where unknown. Falls back
    to our own 3-hourly readings (px_hist) when the history can't be fetched."""
    cond = line["markets"][0]["cond"]
    tok = next((m.get("token") for m in (data or {}).get("markets", []) if m["cond"] == cond), None)
    pts = []
    if tok and stamps:
        key, t = (tok, int(min(stamps)) // 3600), now()
        got = _PX_CACHE.get(key)
        if not got or t - got[0] > 1800:
            pts, a = [], int(min(stamps)) - 6 * 3600
            while a < t:
                try:
                    q = urllib.parse.urlencode({"market": tok, "startTs": a, "endTs": int(min(t, a + 4 * 86400)),
                                                "fidelity": 60})
                    r = json.load(urllib.request.urlopen(urllib.request.Request(
                        "https://clob.polymarket.com/prices-history?" + q, headers={"User-Agent": "Mozilla/5.0"}),
                        timeout=20))
                    pts += [(int(x["t"]), float(x["p"])) for x in r.get("history", [])]
                except Exception as e:
                    print("price history failed:", type(e).__name__, flush=True)
                a += 4 * 86400
            _PX_CACHE[key] = (t, sorted(pts))
        pts = _PX_CACHE[key][1]
    pts = pts or [tuple(x) for x in line.get("px_hist") or []]
    out = []
    for s_ in stamps:
        before = [p for ts, p in pts if ts <= s_]
        out.append(before[-1] if before else None)
    return out


def story_so_far(line, data=None, lg=None):
    """The whole story in `lg` (the language of the channel the reader tapped from); other-language pieces
    are translated."""
    lg = lg or lang(line)
    pnow = {m["cond"]: m["prices"][0] for m in (data or {}).get("markets", [])}
    chs = line["chapters"][-8:]
    heads = [_short(c["headline"], 100) for c in chs]
    name, state, b, *heads = _tx([line["name"], line.get("state") or "", bet(line)] + heads, lg)
    head = "L'histoire jusqu'ici" if lg == "fr" else "The story so far"
    out = f"<b>{_esc(name)} · {head}</b>\n"
    if state:
        out += f"{_esc(state)}\n"
    out += "\n"
    p = pnow.get(line["markets"][0]["cond"]) or line.get("prices", {}).get(line["markets"][0]["cond"])
    then = price_at(line, data, [c["ts"] for c in chs])
    if any(x is not None for x in then):
        out += ("<i>Le % est la cote du pari au moment de la news.</i>\n" if lg == "fr" else
                "<i>The % is the bet's odds when the news came out.</i>\n")
    prev = None
    for c, h, x in zip(chs, heads, then):
        link = f'<a href="{_esc(c["url"])}">{_esc(h)}</a>' if c.get("url") else _esc(h)
        odds = ""
        if x is not None:
            mv = "" if prev is None or abs(x - prev) < 0.01 else (" ▲" if x > prev else " ▼")
            odds = f" · <b>{_pct(x, lg)}</b>{mv}"
            prev = x
        out += f"• {_d(c['ts'], lg)}{odds} · {link} — {_esc(c.get('source') or '')}\n"
    if p is not None:
        out += ("\n<b>Aujourd'hui : " if lg == "fr" else "\n<b>Now: ") + _bet_pct(b, p, lg) + "</b>"
        first = next((x for x in then if x is not None), None)
        if first is not None and abs(first - p) >= 0.005:
            pts = round((p - first) * 100)
            u = 'pts' if abs(pts) > 1 else 'pt'
            out += (f" ({'+' if pts > 0 else ''}{pts} {u} depuis le {_d(chs[0]['ts'], lg)})" if lg == "fr"
                    else f" ({'+' if pts > 0 else ''}{pts} {u} since {_d(chs[0]['ts'])})")
    return out + "\n" + _market(line, lg)


def answer(line, question, data=None, lg=None):
    """A reply to one of our posts: answer from what the storyline knows, in the language of the question."""
    facts = "\n".join(f"- {datetime.fromtimestamp(c['ts'], timezone.utc):%b %d}: {c['headline']} ({c['source']})"
                      for c in line["chapters"][-10:])
    p = line.get("prices", {}).get(line["markets"][0]["cond"])
    ctx = (f"MARKET: {line['markets'][0]['question']}" + (f" (Yes at {p * 100:.0f}%)" if p is not None else "") +
           f"\nWHERE IT STANDS: {line.get('state') or '-'}\nHEADLINES:\n{facts}")
    try:
        out = llm(f"{ctx}\n\nQUESTION FROM THE READER: {question}\n\nanswer: 2-4 short, plain sentences, in the "
                  "language of the question. Use only the facts above; if they don't answer it, say what is "
                  "known and what isn't.", {"answer": {"type": "string"}}, MODEL)
        a = re.sub(r"\s+", " ", str(out.get("answer") or "")).strip()
    except Exception:
        a = ""
    nums = re.findall(r"\d[\d,.]*", a)
    if not a or any(n.strip(".,") not in ctx for n in nums):
        return story_so_far(line, data, lg)
    return f"{_esc(a)}"


def _px_ago(line, secs, t):
    old = [p for ts, p in line.get("px_hist", []) if t - ts >= secs]
    return old[-1] if old else None


def digest_msg(st, data, lg="en"):
    """The morning text for someone who may be new: each story with its odds and 24 h direction, every headline
    linked with its outlet, and the market link. Written in `lg`; other-language pieces are translated."""
    t = now()
    pnow = {m["cond"]: m["prices"][0] for m in data.get("markets", [])}
    chg = {m["cond"]: m.get("change24") for m in data.get("markets", [])}
    lines = [l for l in st["lines"].values() if l["status"] == "open"]
    if not lines:
        return None
    since = t - 86400
    rows = []
    for l in lines:
        p = pnow.get(l["markets"][0]["cond"])
        p24 = _px_ago(l, 86400, t)
        ch24 = chg.get(l["markets"][0]["cond"])
        if p24 is None and p is not None and ch24 is not None:      # Polymarket's own 24 h change
            p24 = p - ch24
        new = [c for c in l["chapters"] if c.get("found", c["ts"]) >= since]
        top = max(new, key=lambda c: (c.get("impact") or 3, c.get("outlets") or 1, c["ts"])) if new else None
        move = abs(p - p24) if p is not None and p24 is not None else 0
        rows.append({"l": l, "p": p, "p24": p24, "new": new, "top": top, "move": move,
                     "rank": move * 100 + sum(c.get("impact") or 3 for c in new) + (5 if l.get("followed") else 0)})
    active = sorted([r for r in rows if r["new"] or r["move"] >= 0.02], key=lambda r: -r["rank"])[:6]
    quiet = [r for r in rows if r not in active]
    n = len(active)
    if lg == "fr":
        day = f"{JOURS[local(t).weekday()]} {local(t).day} {MOIS[local(t).month - 1]}"
        title = "Bonjour" if local(t).hour < 12 else "Le point"
        head = {0: "Rien de neuf sur nos histoires ces dernières 24 heures.",
                1: "Une histoire a bougé ces dernières 24 heures."}.get(n, f"{n} histoires ont eu du nouveau ces dernières 24 heures.")
        intro = (f"<b>{title} · {day}</b>\n{head}\n<i>% = la probabilité que donnent les parieurs · ▲▼ = évolution depuis "
                 f"hier. Touchez un titre pour le lire, ou le lien du marché pour voir le pari.</i>\n")
    else:
        day = f"{local(t):%a} {local(t).day} {local(t):%b}"
        title = "Good morning" if local(t).hour < 12 else "Where things stand"
        head = {0: "No news on the stories we follow in the last 24 hours.",
                1: "One story had news in the last 24 hours."}.get(n, f"{n} stories had news in the last 24 hours.")
        intro = (f"<b>{title} · {day}</b>\n{head}\n<i>% = the chance bettors give it now · ▲▼ = change since yesterday. "
                 f"Tap a headline to read it, or the market link to see the bet.</i>\n")
    want = []
    for r in rows:
        want += [r["l"]["name"], bet(r["l"])]
    for r in active:
        c = r["top"]
        want.append(no_bet_talk((c.get("lead") if c else "") or r["l"].get("state")))
        want += [_short(c["headline"], 110) for c in r["new"]]
    TX = dict(zip(want, _tx(want, lg)))
    T = lambda x: TX.get(x, x)

    def block(r, max_items):
        l = r["l"]
        star = "⭐ " if l.get("followed") else ""
        out = f"\n{star}<b>{_esc(T(l['name']))}</b>\n"
        if r["p"] is not None:
            tr = _trend(r["p"], r["p24"], lg)
            out += _bet_pct(T(bet(l)), r["p"], lg, bold=True)
            out += (f" · {tr}" if tr else "") + "\n"
        c = r["top"]
        text = no_bet_talk((c.get("lead") if c else "") or l.get("state"))
        if text:
            out += f"{_esc(T(text))}\n"
        chs = sorted(r["new"], key=lambda c: (-(c.get("impact") or 3), -c["ts"]))
        for c in chs[:max_items]:
            ls = _links(c)
            if not ls:
                continue
            src, url = ls[0]
            txt = T(_short(c["headline"], 110))
            also = " · ".join(f'<a href="{_esc(u)}">{_esc(s2)}</a>' for s2, u in ls[1:6])
            out += f'• <a href="{_esc(url)}">{_esc(txt)}</a> — {_esc(src)}' + \
                (f"\n   {'aussi' if lg == 'fr' else 'also'}: {also}" if also else "") + "\n"
        if len(chs) > max_items:
            more = len(chs) - max_items
            out += (f"• +{more} autre{'s' if more > 1 else ''} : bouton 📖 sous les posts\n" if lg == "fr" else
                    f"• +{more} more: tap 📖 Story so far under its posts\n")
        return out + _market(l, lg) + "\n"

    quiet_txt = ""
    if quiet:
        quiet_txt = ("\n<i>Rien de neuf :</i> " if lg == "fr" else "\n<i>Nothing new on:</i> ") + " · ".join(
            f'<a href="{_esc(market_url(r["l"]))}">{_esc(T(r["l"]["name"]))}</a>'
            + (f" {_pct(r['p'], lg)}" if r["p"] is not None else "") for r in quiet)
    for max_items in (6, 4, 3, 2, 1):           # Telegram's limit is ~4000 visible characters
        out = intro + "".join(block(r, max_items) for r in active) + quiet_txt
        if len(re.sub(r"<[^>]+>", "", out)) < 3800:
            break
    return out.rstrip()


def hunt_note(st):
    """What the daily review changed overnight: to the boss alone, once."""
    try:
        f = RUNTIME / "hunt_note.txt"
        mt = int(f.stat().st_mtime)
        txt = f.read_text(encoding="utf-8").strip()
        if now() - mt < 20 * 3600 and st.get("hunt_note_ts") != mt and txt:
            import alerts
            alerts.send(txt, {"kind": "hunt"})
            st["hunt_note_ts"] = mt
    except Exception:
        pass


def send(text, meta=None):
    import alerts
    return alerts.send(text, meta)


# ---------------------------------------------------------------- reader actions (buttons), applied on each tick
ACTIONS_F = RUNTIME / "actions.json"


def queue_action(a):
    try:
        acts = json.loads(ACTIONS_F.read_text(encoding="utf-8"))
    except Exception:
        acts = []
    acts.append({**a, "ts": now()})
    ACTIONS_F.write_text(json.dumps(acts, ensure_ascii=False), encoding="utf-8")


def apply_actions(st, log=print):
    try:
        acts = json.loads(ACTIONS_F.read_text(encoding="utf-8"))
    except Exception:
        return
    for a in acts:
        l = st["lines"].get(a.get("line"))
        if not l:
            continue
        if a["do"] == "follow":
            l["followed"] = not l.get("followed")
            l.pop("muted", None)
        elif a["do"] == "mute":
            l["muted"] = not l.get("muted")
            l.pop("followed", None)
        elif a["do"] == "off":                              # off-topic: remember the chapter, evolve learns from it
            l.setdefault("off_topic", []).append(a.get("n"))
        log(f"  reader: {a['do']} {l['name']}")
    ACTIONS_F.write_text("[]", encoding="utf-8")


# ---------------------------------------------------------------- main loop hook
def tick(data, paper=(), notify=True, force=False, log=print):
    """Called after every scan (every 10 min). Cheap unless a check or the digest is due."""
    if not _busy.acquire(blocking=False):
        return
    try:
        st = load()
        t = now()
        today = local(t).strftime("%Y-%m-%d")
        apply_actions(st, log)
        PLACES.update(m.get("place") for m in data.get("markets", []) if m.get("place"))
        kept = []
        live = {m["cond"]: m for m in data.get("markets", [])}
        for l in sorted(st["lines"].values(), key=lambda l: l["opened"]):   # re-clean terms, close duplicates
            l["terms"] = clean_terms(l["terms"], PLACES | {l.get("place")})
            l["name"] = clean_name(l["name"], l)
            for mk in l["markets"]:
                if not mk.get("end") and mk["cond"] in live:
                    mk["end"] = live[mk["cond"]].get("end")
            if l["status"] == "open" and overlaps(l, kept):
                l["status"] = "closed"
                log(f"  closed duplicate: {l['name']}")
            elif l["status"] == "open":
                kept.append(l)
        save(st)
        if notify and local(t).hour >= DIGEST_HOUR and st["digest_day"] != today and st["lines"]:
            import alerts
            if alerts.publish(lambda lg: digest_msg(st, data, lg) or "", {"kind": "digest", "day": today}):
                hunt_note(st)
                st["digest_day"] = today
                save(st)
        if st.get("evolve_day") != today and local(t).hour >= DIGEST_HOUR:
            import evolve                                   # daily self-review: terms, queries, pickiness
            try:
                evolve.daily(st, log)
            except Exception as ex:
                log(f"  evolve failed: {ex}")
            st["evolve_day"] = today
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
        for k in newsq.tuning().get("close_lines", []):          # the daily review can close a dead storyline
            if k in st["lines"] and st["lines"][k]["status"] == "open":
                st["lines"][k]["status"] = "closed"
                log(f"  closed by review: {st['lines'][k]['name']}")
        import scout                                            # hunt stories nobody in the feed tells yet
        try:
            scout.hunt(st, data, hot, log)
        except Exception as ex:
            log(f"  scout failed: {ex}")
        open_ids = [k for k, l in st["lines"].items() if l["status"] == "open"]
        save(st)
        # check each open storyline
        new = []
        for k in open_ids:
            l = st["lines"][k]
            ensure_labels(l, log)
            try:
                ch = check_line(l, data, log)
            except Exception as ex:
                log(f"  [{l['name']}] check failed: {ex}")
                ch = None
            if ch and l["primed"]:
                new.append((l, ch))
            l["primed"] = True
            save(st)
        # post: only chapters that matter now (impact >= POST_IMPACT or a price move), biggest first, within the
        # daily cap; the rest wait for the morning digest
        st["posts"] = [p for p in st["posts"] if t - p < 86400]
        def gate(l):
            return 3 if l.get("followed") else tune(l).get("post_impact", l.get("post_impact", POST_IMPACT))
        worth = [x for x in new if not x[0].get("muted") and (x[1].get("impact", 0) >= gate(x[0]) or x[1]["moves"])]
        for l, ch in sorted(worth, key=lambda x: (-len(x[1]["moves"]), -x[1].get("impact", 0), -x[1].get("outlets", 1))):
            if len(st["posts"]) >= MAX_POSTS_DAY or not notify:
                break
            import alerts
            if alerts.publish(lambda lg, l=l, ch=ch: chapter_msg(l, ch, lg),
                              {"kind": "chapter", "line": l["id"], "n": ch["n"], "lang": lang(l)}):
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
            | {"state": l.get("state", ""),
               "chapters": [{k: c.get(k) for k in ("n", "ts", "headline", "source", "url", "connects", "moves", "posted",
                                                   "impact", "lean", "outlets", "sources", "price")}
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
            send(digest_msg(load(), data) or "", {"kind": "digest", "day": "manual"})
    for l in public():
        print(f"\n[{l['status']}] {l['name']} | terms {l['terms']}")
        for c in l["chapters"]:
            print(f"   {c['n']}. {datetime.fromtimestamp(c['ts'], timezone.utc):%b %d} {c['headline'][:90]} "
                  f"{'(posted)' if c['posted'] else ''}\n      {c['connects']}")
