"""Free story writer: a small local model (Ollama, CPU) does the prose, the code does the thinking.

Code: splits the timeline into chapters (at flagged money, key moments, big price moves, wallet creations, long
gaps), computes the verdict (how many hours the flagged money came before the first key moment), and checks facts.
Model: writes 2-4 sentences per chapter from 10-20 events, following writer_rules.md and approved examples.
Fact check: every $ amount, ¢ price and HH:MM time in the text must exist in that chapter's events or facts;
otherwise one retry with the errors listed, then a plain listing of the events as a fallback.

Corrections: Claude Code reviews stories now and then and adds rules to writer_rules.md or approved chapters to
writer_examples.json. No retraining needed.
"""
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("STORY_LOCAL_MODEL", "qwen2.5:7b-instruct")
MAX_CHAPTERS, MAX_NEWS = 9, 8


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


# ---------------------------------------------------------------- chapters (code, not the model)
def pivots(story):
    """Event ids where a new chapter should start."""
    ev = story["events"]
    out, last_money = set(), -10 ** 12
    for e in ev:
        if e["kind"] == "anchor":
            out.add(e["id"])
        elif e["kind"] == "money":
            if e["ts"] - last_money > 18 * 3600:           # a new run of flagged buys
                out.add(e["id"])
            last_money = e["ts"]
        elif e["kind"] == "chain" and e["text"].endswith("is created"):
            out.add(e["id"])
        elif e["kind"] == "price" and abs(e["to"] - e["from"]) >= 0.25:
            out.add(e["id"])
    return out


def chapters(story):
    ev = story["events"]
    if not ev:
        return []
    piv = pivots(story)
    groups, cur = [], [ev[0]]
    for e in ev[1:]:
        quiet = cur[-1]["ts"] < e["ts"] - 3 * 86400 or e["ts"] - cur[0]["ts"] > 4 * 86400
        if e["id"] in piv or quiet:
            groups.append(cur)
            cur = []
        cur.append(e)
    groups.append(cur)
    # money/anchor right before a pivot belong together: merge tiny groups into their neighbour
    merged = []
    for g in groups:
        if merged and (len(g) < 3 and not any(x["kind"] in ("anchor", "money") for x in g)):
            merged[-1] += g
        else:
            merged.append(g)
    while len(merged) > MAX_CHAPTERS:                    # join the two quietest neighbours
        score = [sum(1 for x in a + b if x["kind"] != "news") for a, b in zip(merged, merged[1:])]
        i = score.index(min(score))
        merged[i:i + 2] = [merged[i] + merged[i + 1]]
    return [chapter_facts(story, g) for g in merged]


def _price_at(story, ts):
    p = None
    for t, v in story["price"]:
        if t > ts:
            break
        p = v
    return p


def chapter_facts(story, g):
    a, b = g[0]["ts"], g[-1]["ts"]
    money = [e for e in g if e["kind"] == "money"]
    keep = [e for e in g if e["kind"] != "news"]
    news = [e for e in g if e["kind"] == "news"]
    if len(news) > MAX_NEWS:                             # spread the headlines over the period
        step = len(news) / MAX_NEWS
        news = [news[int(i * step)] for i in range(MAX_NEWS)]
    shown = sorted(keep + news, key=lambda e: e["id"])
    p0, p1 = _price_at(story, a), _price_at(story, b)
    period = utc(a).strftime("%b %d") if utc(a).date() == utc(b).date() else f"{utc(a):%b %d} - {utc(b):%b %d}"
    facts = {"period": period, "price_start": f"{p0 * 100:.1f}¢" if p0 is not None else None,
             "price_end": f"{p1 * 100:.1f}¢" if p1 is not None else None,
             "flagged_buys": len(money), "flagged_usd": f"${sum(e['usd'] for e in money):,.0f}" if money else None}
    return {"period": period, "events": [e["id"] for e in shown], "all_events": [e["id"] for e in g],
            "facts": facts, "_shown": shown}


def verdict(story):
    ev = story["events"]
    anchors = [e for e in ev if e["kind"] == "anchor"]
    money = [e for e in ev if e["kind"] == "money"]
    if not money:
        return {"label": "unclear", "why": "No flagged wallet bought in this window."}
    if not anchors:
        return {"label": "unclear", "why": "No key moment is fixed for this market yet, so the money can't be placed "
                "before or after the news."}
    t = anchors[0]["ts"]
    before = [e for e in money if e["ts"] < t]
    usd_b, usd = sum(e["usd"] for e in before), sum(e["usd"] for e in money)
    if usd and usd_b / usd >= 0.8:
        last = max(e["ts"] for e in before)
        h = (t - last) / 3600
        first = (t - min(e["ts"] for e in before)) / 86400
        return {"label": "money ahead of news",
                "why": f"${usd_b:,.0f} of the flagged buys (out of ${usd:,.0f}) came before the first report at "
                       f"{utc(t):%b %d %H:%M} UTC: the first {first:.1f} days ahead, the last {h:.1f} hours ahead."}
    if usd_b / usd <= 0.2:
        return {"label": "money followed news", "why": f"Most flagged buys came after the first report at {utc(t):%b %d %H:%M} UTC."}
    return {"label": "mixed", "why": f"${usd_b:,.0f} of ${usd:,.0f} in flagged buys came before the first report."}


# ---------------------------------------------------------------- model
def ollama(messages, fmt="json", tries=2):
    body = json.dumps({"model": MODEL, "messages": messages, "stream": False, "format": fmt,
                       "options": {"temperature": 0.3, "num_ctx": 6144, "num_thread": 3}}).encode()
    last = None
    for _ in range(tries):
        try:
            r = json.load(urllib.request.urlopen(urllib.request.Request(
                OLLAMA + "/api/chat", data=body, headers={"Content-Type": "application/json"}), timeout=1800))
            return r["message"]["content"], r.get("eval_count", 0), r.get("total_duration", 0) / 1e9
        except Exception as e:
            last = e
            time.sleep(3)
    raise RuntimeError(f"ollama failed: {last}")


def rules():
    try:
        return (ROOT / "writer_rules.md").read_text(encoding="utf-8")
    except Exception:
        return ""


def examples():
    try:
        return json.loads((ROOT / "writer_examples.json").read_text(encoding="utf-8"))
    except Exception:
        return []


def _events_txt(evs):
    return "\n".join(f"[{e['when']}{' (date only)' if e.get('precision') == 'day' else ''}] {e['kind'].upper()}: "
                     f"{e['text']}" + (f" ({e['source']})" if e.get("source") else "") for e in evs)


def _facts_txt(f):
    return "; ".join(f"{k}: {v}" for k, v in f.items() if v not in (None, 0))


# ---------------------------------------------------------------- fact check
NUM = re.compile(r"\$\s?[\d,]+(?:\.\d+)?k?|\d+(?:\.\d+)?\s?¢|\b\d{1,2}:\d{2}\b")


def _norm(tok):
    t = tok.replace(" ", "").replace(",", "")
    if t.startswith("$"):
        v = t[1:]
        mult = 1000 if v.endswith("k") else 1
        try:
            return ("$", round(float(v.rstrip("k")) * mult))
        except ValueError:
            return ("$", v)
    if t.endswith("¢"):
        return ("¢", round(float(t[:-1]), 1))
    return ("t", t.zfill(5))


def allowed(ch, story, verdict_):
    src = _events_txt(ch["_shown"]) + " " + _facts_txt(ch["facts"]) + " " + verdict_["why"]
    ok = {_norm(m) for m in NUM.findall(src)}
    # prices from the chart over the chapter's span are fair to quote too
    ts = [e["ts"] for e in ch["_shown"]]
    for t, p in story["price"]:
        if ts and ts[0] - 3600 <= t <= ts[-1] + 3600:
            ok.add(("¢", round(p * 100, 1)))
    return ok


def check(text, ok):
    bad = []
    for m in NUM.findall(text):
        n = _norm(m)
        if n in ok:
            continue
        if n[0] == "$" and isinstance(n[1], int) and any(k[0] == "$" and isinstance(k[1], int) and k[1] and
                                                          abs(k[1] - n[1]) / k[1] < 0.02 for k in ok):
            continue                                     # rounding ($31.6k for $31,600)
        bad.append(m)
    return bad


# ---------------------------------------------------------------- writing
SYSTEM = """You write one chapter of an investigative timeline about a Polymarket prediction market.
You only use the events and facts given. You never add outside knowledge. You answer in JSON."""


def write_chapter(story, ch, verdict_, prev_title=None):
    ex = examples()[:2]
    shots = "".join(f"\nEXAMPLE EVENTS:\n{x['events']}\nEXAMPLE ANSWER:\n{json.dumps({'title': x['title'], 'text': x['text']})}\n"
                    for x in ex)
    ask = (f"{rules()}\n{shots}\nMARKET: {story['question']} (outcome followed: {story['outcome']})\n"
           f"PERIOD: {ch['period']}\nFACTS: {_facts_txt(ch['facts'])}\n"
           + (f"PREVIOUS CHAPTER: {prev_title}\n" if prev_title else "")
           + f"EVENTS:\n{_events_txt(ch['_shown'])}\n\n"
           'Answer: {"title": "short chapter title, 3-7 words", "text": "2-4 short sentences"}')
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": ask}]
    ok = allowed(ch, story, verdict_)
    stats = {"tokens": 0, "seconds": 0.0, "retries": 0}
    for attempt in range(2):
        txt, n, sec = ollama(msgs)
        stats["tokens"] += n
        stats["seconds"] += sec
        try:
            out = json.loads(txt)
            title, text = str(out["title"]).strip(), str(out["text"]).strip()
        except Exception:
            title, text = "", ""
        bad = check(title + " " + text, ok) if text else ["(no text)"]
        if not bad:
            return {"title": title, "text": text, "check": "ok", **stats}
        stats["retries"] += 1
        msgs += [{"role": "assistant", "content": txt},
                 {"role": "user", "content": f"These numbers are not in the events or facts: {', '.join(bad)}. "
                  "Rewrite using only numbers that appear above. Same JSON format."}]
    lines = [f"{e['when']}: {e['text']}" for e in ch["_shown"] if e["kind"] != "news"][:6]
    heads = [e["text"] for e in ch["_shown"] if e["kind"] == "news"][:3]
    return {"title": f"{ch['period']}", "text": " ".join(lines + (["Headlines: " + "; ".join(heads)] if heads else [])),
            "check": f"fallback (unverified numbers: {', '.join(bad)})", **stats}


def write_summary(story, chs, verdict_):
    outline = "\n".join(f"- {c['period']}: {c['title']}. {c['text']}" for c in chs)
    ask = (f"{rules()}\nMARKET: {story['question']}\nVERDICT: {verdict_['label']}: {verdict_['why']}\n"
           f"CHAPTERS:\n{outline}\n\n"
           'Write the headline and summary of this story. Answer: {"title": "headline, max 12 words", '
           '"summary": "3 sentences: what happened and what the flagged money did", '
           '"open_questions": ["2-3 questions the evidence leaves open"]}')
    txt, n, sec = ollama([{"role": "system", "content": SYSTEM}, {"role": "user", "content": ask}])
    try:
        out = json.loads(txt)
    except Exception:
        out = {}
    return {"title": out.get("title") or story["question"], "summary": out.get("summary") or verdict_["why"],
            "open_questions": [q for q in out.get("open_questions") or [] if isinstance(q, str)][:3]}, n, sec


def write(story, log=print):
    t0 = time.time()
    v = verdict(story)
    chs = chapters(story)
    log(f"  local writer ({MODEL}): {len(chs)} chapters, verdict: {v['label']}")
    out, prev, tok = [], None, 0
    for i, ch in enumerate(chs, 1):
        w = write_chapter(story, ch, v, prev)
        tok += w["tokens"]
        log(f"    chapter {i}/{len(chs)} {ch['period']}: {w['check']} ({w['seconds']:.0f}s, {w['tokens']} tokens)")
        out.append({"period": ch["period"], "title": w["title"], "text": w["text"], "events": ch["events"],
                    "check": w["check"]})
        prev = w["title"]
    head, n, _ = write_summary(story, out, v)
    tok += n
    rep = {**head, "verdict": v, "chapters": out,
           "writer": {"model": MODEL, "seconds": round(time.time() - t0), "tokens": tok,
                      "checked": sum(1 for c in out if c["check"] == "ok"), "fallback": sum(1 for c in out if c["check"] != "ok")}}
    log(f"  done in {rep['writer']['seconds']}s, {rep['writer']['checked']}/{len(out)} chapters passed the fact check")
    return rep
