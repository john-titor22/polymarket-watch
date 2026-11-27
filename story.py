"""Story reports: one chronological story of a market, with world news and money woven together.

    news -> the market prices it -> money moves here -> more news -> money again -> the event -> resolution

Pieces (all public, free):
  - price:  CLOB price history of the outcome (30-min points) + detected jumps
  - money:  the flagged wallets' buys (with who they are: age, funding), plus big-money hours on the market
  - news:   Google News RSS (any date, day precision) + GDELT (last ~3 months, 15-min precision)
  - anchors: hand-checked key moments (e.g. the first raid reports) when we have them
Claude then writes the story from that timeline only (no outside facts), chapter by chapter, and the page shows
each chapter next to the events it rests on, over a price chart.

    python story.py maduro            # backtest case -> data/stories/maduro.json + web/stories/maduro.html
    python story.py live <condition>  # an open market from the live scan
"""
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from scan import D, G, get, price_history

ROOT = Path(__file__).parent
DATA = ROOT / "data"
RUNTIME = Path(os.environ.get("DATA_DIR", DATA))
UA = {"User-Agent": "Mozilla/5.0 (research script)"}

# Hand-written context for the backtest cases: search words and the moments we know exactly.
CASES = {
    "maduro": {
        "keywords": ["Maduro", "Venezuela strike", "Venezuela military", "Venezuela Trump"],
        "start": "2025-12-20", "end": "2026-01-05",
        "anchors": [
            ("2026-01-03T06:00:00Z", "First reports of explosions in Caracas and US forces seizing Maduro", "case file"),
            ("2026-04-15T00:00:00Z", "SDNY indicts a US Army Special Forces master sergeant over the bets", "case file"),
        ],
    },
}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def day(ts):
    return utc(ts).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- news
GN_LOCALE = {"en": {"hl": "en-US", "gl": "US", "ceid": "US:en"},
             "fr": {"hl": "fr", "gl": "FR", "ceid": "FR:fr"}}


def google_news(q, start, end, lang="en"):
    """Headlines for q published between start and end (unix). Day precision; up to ~100 per call.
    lang="fr" searches the French edition (Le Monde, Le Figaro, BFM...), which the US edition mostly misses."""
    out = []
    a = start
    while a < end:
        b = min(end, a + 3 * 86400)
        query = f"{q} after:{day(a - 86400)} before:{day(b + 86400)}"
        u = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, **GN_LOCALE[lang]})
        try:
            x = urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=25).read().decode("utf-8", "replace")
        except Exception as e:
            print("news failed:", q, e, flush=True)
            _count(_gnews, "fail")
            a = b
            continue
        _count(_gnews, "ok")
        for it in re.findall(r"<item>(.*?)</item>", x, re.S):
            try:
                ts = int(parsedate_to_datetime(re.search(r"<pubDate>(.*?)</pubDate>", it).group(1)).timestamp())
            except Exception:
                continue
            if not (start <= ts <= end):
                continue
            title = html.unescape(re.search(r"<title>(.*?)</title>", it, re.S).group(1))
            src = re.search(r"<source[^>]*>(.*?)</source>", it, re.S)
            link = re.search(r"<link>(.*?)</link>", it, re.S)
            src = html.unescape(src.group(1)) if src else ""
            if src and title.endswith(" - " + src):
                title = title[: -len(src) - 3]
            out.append({"ts": ts, "title": title, "source": src, "url": link.group(1) if link else "",
                        "precision": "day", "q": q})
        a = b
        time.sleep(0.3)
    return out


_gdelt = {"last": 0.0, "blocked_until": 0.0}
_gnews = {}


def _count(d, key):
    """Per-day ok/fail counters for the health watchdog."""
    today = time.strftime("%Y-%m-%d")
    if d.get("day") != today:
        d.update(day=today, ok=0, fail=0)
    d[key] += 1


def gdelt(q, start, end):
    """GDELT DOC 2.0 (rolling ~3 months): 15-minute precision. Empty for older windows.
    Paced 10 s apart; after a 429 it is skipped for an hour (it rate-limits often; Google News still answers)."""
    if end < time.time() - 88 * 86400 or time.time() < _gdelt["blocked_until"]:
        return []
    u = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode({
        "query": f"{q} sourcelang:english", "mode": "artlist", "format": "json", "maxrecords": 150, "sort": "datedesc",
        "startdatetime": utc(start).strftime("%Y%m%d%H%M%S"), "enddatetime": utc(end).strftime("%Y%m%d%H%M%S")})
    try:
        wait = 10 - (time.time() - _gdelt["last"])
        if wait > 0:
            time.sleep(wait)
        _gdelt["last"] = time.time()
        arts = json.load(urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=30)).get("articles", [])
    except Exception as e:
        _count(_gdelt, "fail")
        if "429" in str(e):
            _gdelt["blocked_until"] = time.time() + 3600
        print("gdelt failed:", q, e, flush=True)
        return []
    _count(_gdelt, "ok")
    out = []
    for a in arts:
        ts = int(datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
        out.append({"ts": ts, "title": a["title"], "source": a.get("domain", ""), "url": a["url"],
                    "precision": "15min", "q": q})
    return out


def _norm(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower())[:70]


def news(keywords, start, end, cap=160):
    seen, rows = set(), []
    for q in keywords:
        for n in gdelt(q, start, end) + google_news(q, start, end):
            k = _norm(n["title"])
            if k in seen:
                continue
            seen.add(k)
            rows.append(n)
    rows.sort(key=lambda n: n["ts"])
    if len(rows) > cap:                          # keep the timeline readable: at most ~10 headlines per day
        per = defaultdict(list)
        for n in rows:
            per[day(n["ts"])].append(n)
        rows = [n for d in sorted(per) for n in per[d][:10]]
    return rows


# ---------------------------------------------------------------- market
def market(cond):
    for closed in ("false", "true"):
        r = get(G, "/markets", condition_ids=cond, closed=closed)
        if r:
            return r[0]
    raise SystemExit("market not found")


def jumps(hist, min_abs=0.03, min_rel=0.35, window=6 * 3600):
    """Price moves worth a line in the story: up or down >= 3 cents and >= 35% within 6 hours."""
    out, i = [], 0
    last_ts = 0
    for j, (t, p) in enumerate(hist):
        while hist[i][0] < t - window:
            i += 1
        lo = min(hist[k][1] for k in range(i, j + 1))
        hi = max(hist[k][1] for k in range(i, j + 1))
        for ref, d in ((lo, "up"), (hi, "down")):
            if abs(p - ref) >= min_abs and ref > 0 and abs(p - ref) / ref >= min_rel and t - last_ts > window:
                out.append({"ts": t, "from": ref, "to": p, "dir": "up" if p > ref else "down"})
                last_ts = t
    return out


def big_money(cond, start, end, outcome, min_hour=10000):
    """Hours where >= $10k went into the outcome (all wallets): the crowd's money, next to the flagged wallets'."""
    from scan import trades
    hours = defaultdict(lambda: {"usd": 0.0, "n": 0, "wallets": set()})
    for t in trades(cond, start):
        if t["timestamp"] > end or t["side"] != "BUY" or t["outcome"] != outcome:
            continue
        h = hours[t["timestamp"] // 3600 * 3600]
        h["usd"] += t["size"] * t["price"]
        h["n"] += 1
        h["wallets"].add(t["proxy_wallet"])
    return [{"ts": h, "usd": round(v["usd"]), "trades": v["n"], "wallets": len(v["wallets"])}
            for h, v in sorted(hours.items()) if v["usd"] >= min_hour]


# ---------------------------------------------------------------- timeline
def build(cond, outcome, start, end, keywords, wallets, anchors=()):
    m = market(cond)
    outs = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
    toks = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
    print(f"story: {m['question']}", flush=True)
    hist = price_history(toks[outs.index(outcome)], start, end)
    print(f"  {len(hist)} price points", flush=True)
    ev = []
    for n in news(keywords, start, end):
        ev.append({"ts": n["ts"], "kind": "news", "precision": n["precision"], "text": n["title"],
                   "source": n["source"], "url": n["url"]})
    print(f"  {sum(1 for e in ev if e['kind'] == 'news')} headlines", flush=True)
    for j in jumps(hist):
        ev.append({"ts": j["ts"], "kind": "price", "text": f"{outcome} moves {j['from'] * 100:.1f}¢ → {j['to'] * 100:.1f}¢",
                   **j})
    fund = json.loads((DATA / "funding.json").read_text(encoding="utf-8")).get("wallets", {}) if (DATA / "funding.json").exists() else {}
    for w in wallets:
        who = w.get("name") or w.get("pseudonym") or w["wallet"][:10]
        if w.get("join") and start <= w["join"] <= end:
            ev.append({"ts": w["join"], "kind": "chain", "text": f"Wallet {who} is created", "wallet": w["wallet"]})
        for d in (fund.get(w["wallet"], {}).get("deposits") or []):
            if start <= d["ts"] <= end and d["usd"] >= 5:
                ev.append({"ts": d["ts"], "kind": "chain", "text": f"{who} receives ${d['usd']:,.0f}",
                           "wallet": w["wallet"], "tx": d.get("tx")})
        for t in w["trades"]:
            if start <= t["ts"] <= end:
                ev.append({"ts": t["ts"], "kind": "money", "text": f"{who} buys {outcome} for ${t['usd']:,.0f} at "
                           f"{t['price'] * 100:.1f}¢", "wallet": w["wallet"], "usd": t["usd"], "price": t["price"],
                           "tx": t.get("tx"), "score": w.get("fingerprint")})
    flagged = {t.get("tx") for w in wallets for t in w["trades"]}
    for h in big_money(cond, start, end, outcome):
        ev.append({"ts": h["ts"], "kind": "crowd", "text": f"${h['usd']:,} flows into {outcome} in one hour "
                   f"({h['trades']} trades, {h['wallets']} wallets)", **h})
    for ts, text, src in anchors:
        ev.append({"ts": int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()), "kind": "anchor",
                   "text": text, "source": src})
    ev.sort(key=lambda e: (e["ts"], e["kind"] != "anchor"))
    for i, e in enumerate(ev):
        e["id"] = i
        e["when"] = utc(e["ts"]).strftime("%b %d" if e.get("precision") == "day" else "%b %d %H:%M")
    return {"question": m["question"], "cond": cond, "outcome": outcome, "slug": m.get("slug"), "keywords": list(keywords),
            "event_slug": (m.get("events") or [{}])[0].get("slug"), "start": start, "end": end,
            "price": hist, "events": ev, "wallets": [{k: w.get(k) for k in ("wallet", "name", "pseudonym", "age_days",
            "spent", "avg_price", "fingerprint", "profit_if_held")} for w in wallets]}


# ---------------------------------------------------------------- writer
PROMPT = """You are an investigator writing a chronological story of one Polymarket market.
You get a JSON timeline: news headlines (kind=news; precision "day" means only the date is known), price moves
(kind=price), the buys of wallets our detector flagged (kind=money), wallet creation and deposits (kind=chain),
hours of heavy buying by everyone (kind=crowd) and hand-checked key moments (kind=anchor).

Write the story the way a good journalist would: news, then how the market reacted, then where the money moved,
then the next news, and so on, until the end. Weave money and news together in time order. Point out when money
moved BEFORE the news that would explain it, and when it only followed the news. Be precise about times; for
day-precision headlines say "that day", never invent an hour.

Rules: use ONLY facts in the timeline. No outside knowledge, no guesses presented as facts. Cite the events each
chapter rests on by their ids. Plain, short English sentences. Dollar amounts and cents as given.

Answer with JSON only, no code fence:
{"title": "...", "summary": "3-4 sentences: what happened and what the money did",
 "verdict": {"label": "money ahead of news | money followed news | mixed | unclear", "why": "2-3 sentences"},
 "chapters": [{"period": "Dec 20 - Dec 28", "title": "...", "text": "1-2 short paragraphs", "events": [ids]}],
 "open_questions": ["..."]}
6 to 9 chapters."""


def slim(story):
    keep = ("id", "when", "kind", "text", "source", "precision")
    price = story["price"][:: max(1, len(story["price"]) // 60)]
    return json.dumps({"market": story["question"], "outcome": story["outcome"],
                       "price_samples": [[utc(t).strftime("%b %d %H:%M"), p] for t, p in price],
                       "wallets": story["wallets"],
                       "timeline": [{k: e[k] for k in keep if k in e} for e in story["events"]]}, ensure_ascii=False)


def write(story, writer=None):
    writer = writer or os.environ.get("STORY_WRITER") or ("local" if os.environ.get("OLLAMA_URL") else "claude")
    if writer in ("local", "claude", "none"):       # brief: 5-8 key moments (default)
        import brief
        return brief.write(story, writer)
    payload = PROMPT + "\n\nTIMELINE:\n" + slim(story)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:                                    # server: Anthropic API
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps({
            "model": os.environ.get("STORY_MODEL", "claude-sonnet-5-5"), "max_tokens": 6000,
            "messages": [{"role": "user", "content": payload}]}).encode(),
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        txt = json.load(urllib.request.urlopen(req, timeout=300))["content"][0]["text"]
    else:                                      # PC: the Claude Code CLI on the user's plan
        txt = subprocess.run(["claude", "-p", "--model", "sonnet", "--output-format", "text"], input=payload,
                             capture_output=True, text=True, encoding="utf-8", timeout=600).stdout
    txt = txt.strip()
    txt = txt[txt.find("{"): txt.rfind("}") + 1]
    return json.loads(txt)


# ---------------------------------------------------------------- page
KIND = {"news": ("News", "#2f6fb5"), "money": ("Flagged money", "#c8312a"), "chain": ("On-chain", "#7c4dbd"),
        "price": ("Price", "#b7791f"), "crowd": ("Crowd money", "#d0662b"), "anchor": ("Key moment", "#1f8a5b")}


def chart(story, w=960, h=220):
    pts = story["price"]
    if len(pts) < 2:
        return ""
    t0, t1 = pts[0][0], pts[-1][0]
    X = lambda t: 40 + (t - t0) / max(1, t1 - t0) * (w - 60)
    Y = lambda p: 10 + (1 - p) * (h - 40)
    line = " ".join(f"{X(t):.1f},{Y(p):.1f}" for t, p in pts)
    marks = []
    for e in story["events"]:
        if e["kind"] in ("money", "anchor") and t0 <= e["ts"] <= t1:
            c = KIND[e["kind"]][1]
            marks.append(f'<line x1="{X(e["ts"]):.1f}" x2="{X(e["ts"]):.1f}" y1="10" y2="{h - 30}" stroke="{c}" '
                         f'stroke-opacity=".55" stroke-dasharray="3 3"><title>{html.escape(e["when"] + " · " + e["text"])}</title></line>')
    ticks = []
    for d in range(t0 - t0 % 86400 + 86400, t1, 2 * 86400):
        ticks.append(f'<text x="{X(d):.1f}" y="{h - 12}" class="tick">{utc(d):%b %d}</text>')
    yt = "".join(f'<text x="34" y="{Y(p) + 4:.1f}" class="tick" text-anchor="end">{int(p * 100)}¢</text>'
                 f'<line x1="40" x2="{w - 20}" y1="{Y(p):.1f}" y2="{Y(p):.1f}" class="grid"/>' for p in (0, .25, .5, .75, 1))
    return (f'<svg viewBox="0 0 {w} {h}" class="chart" role="img" aria-label="Price of {html.escape(story["outcome"])}">'
            f'{yt}{"".join(ticks)}{"".join(marks)}<polyline points="{line}" fill="none" stroke="var(--accent)" '
            f'stroke-width="2"/></svg>')


def page(story, rep, embed=False):
    ev = {e["id"]: e for e in story["events"]}
    used = set()
    chs = []
    if rep.get("moments"):
        rows = []
        for n, m in enumerate(rep["moments"], 1):
            ids = [i for i in m["events"] if i in ev]
            src = "".join(
                f'<li><time>{ev[i]["when"]}</time>'
                + (f'<a href="{html.escape(ev[i]["url"])}" target="_blank" rel="noopener">{html.escape(ev[i]["text"])}</a>'
                   if ev[i].get("url") else html.escape(ev[i]["text"]))
                + (f' <em>{html.escape(ev[i]["source"])}</em>' if ev[i].get("source") else "") + "</li>" for i in ids)
            c = KIND[m["kind"]][1]
            rows.append(f'<li class="mo"><span class="num" style="border-color:{c};color:{c}">{n}</span><div class="mb">'
                        f'<div class="mh"><time>{m["when"]}</time><span class="k">{KIND[m["kind"]][0]}</span></div>'
                        f'<p>{html.escape(m["text"])}</p><details class="src"><summary>Sources ({len(ids)})</summary>'
                        f'<ul class="ev">{src}</ul></details></div></li>')
        chs.append(f'<ol class="moments">{"".join(rows)}</ol>')
    for c in rep.get("chapters", []):
        ids = [i for i in c.get("events", []) if i in ev]
        used.update(ids)
        items = "".join(
            f'<li><span class="dot" style="background:{KIND[ev[i]["kind"]][1]}"></span><time>{ev[i]["when"]}</time>'
            f'<span class="k">{KIND[ev[i]["kind"]][0]}</span> '
            + (f'<a href="{html.escape(ev[i]["url"])}" target="_blank" rel="noopener">{html.escape(ev[i]["text"])}</a>'
               if ev[i].get("url") else html.escape(ev[i]["text"]))
            + (f' <em>{html.escape(ev[i]["source"])}</em>' if ev[i].get("source") else "") + "</li>" for i in ids)
        paras = "".join(f"<p>{html.escape(p)}</p>" for p in c["text"].split("\n") if p.strip())
        chs.append(f'<section class="ch"><div class="period">{html.escape(c["period"])}</div><h2>{html.escape(c["title"])}</h2>'
                   f'{paras}<ul class="ev">{items}</ul></section>')
    legend = "".join(f'<span><i style="background:{c}"></i>{n}</span>' for n, c in KIND.values())
    oq = "".join(f"<li>{html.escape(q)}</li>" for q in rep.get("open_questions", []))
    full = "".join(
        f'<tr><td>{e["when"]}</td><td><i class="sq" style="background:{KIND[e["kind"]][1]}"></i>{KIND[e["kind"]][0]}</td><td>'
        + (f'<a href="{html.escape(e["url"])}" target="_blank" rel="noopener">{html.escape(e["text"])}</a>' if e.get("url") else html.escape(e["text"]))
        + "</td></tr>" for e in story["events"])
    v = rep.get("verdict", {})
    wr = rep.get("writer")
    writer_note = (f"Key moments written by code from public data; headline and summary by {html.escape(wr['model'])} "
                   f"({html.escape(wr.get('check', ''))}). ") if wr else "The story was written by Claude from this timeline only. "
    head = f"""<title>{html.escape(rep['title'].split('?')[-1].strip(' .') or 'Story report')}</title>
<meta name="claude:viewport-fit-sides" content="cover">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,400;6..72,600&family=IBM+Plex+Sans:wght@400;600&family=IBM+Plex+Mono:wght@400&display=swap">
<style>
/* Layout: one reading column, a case-file chart up top, chapters with their evidence underneath */
:root{{--bg:#f3f4f6;--card:#ffffff;--fg:#14171c;--mut:#5d6470;--line:#dde0e6;--accent:#1f4e79;--flag:#b42318;
--serif:'Newsreader',Georgia,serif;--sans:'IBM Plex Sans',system-ui,sans-serif;--mono:'IBM Plex Mono',ui-monospace,monospace}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#0f1216;--card:#171b21;--fg:#e6e8eb;--mut:#98a0ab;--line:#2a3039;--accent:#7fb2e5;--flag:#f97066;color-scheme:dark}}}}
:root[data-theme="dark"]{{--bg:#0f1216;--card:#171b21;--fg:#e6e8eb;--mut:#98a0ab;--line:#2a3039;--accent:#7fb2e5;--flag:#f97066;color-scheme:dark}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:17px/1.65 var(--serif)}}
main{{max-width:820px;margin:0 auto;padding-block:32px 80px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}}
.kicker{{font:600 12px/1.3 var(--sans);letter-spacing:.1em;text-transform:uppercase;color:var(--mut)}}
h1{{font-size:clamp(28px,5vw,40px);line-height:1.15;margin:.3em 0 .4em;text-wrap:balance;font-weight:600}}
.sum{{font-size:19px}}
.verdict{{border:1px solid var(--line);border-left:4px solid var(--flag);background:var(--card);padding:12px 16px;margin:20px 0;font:15px/1.55 var(--sans)}}
.verdict b{{text-transform:uppercase;letter-spacing:.05em;color:var(--flag)}}
.chartbox{{overflow-x:auto}}.chart{{width:100%;min-width:560px;height:auto;background:var(--card);border:1px solid var(--line);border-radius:6px;margin:10px 0 6px}}
.tick{{font:11px var(--mono);fill:var(--mut)}}.grid{{stroke:var(--line)}}
.legend{{display:flex;flex-wrap:wrap;gap:6px 14px;font:13px var(--sans);color:var(--mut)}}.legend i{{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}}
.ch{{border-top:1px solid var(--line);padding-top:20px;margin-top:28px}}.period{{font:13px var(--mono);color:var(--mut)}}
h2{{font-size:25px;line-height:1.25;margin:.2em 0 .5em;text-wrap:balance;font-weight:600}}
ul.ev{{list-style:none;padding:0;margin:12px 0 0;font:14px/1.45 var(--sans)}}ul.ev li{{padding:5px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:baseline;border-bottom:1px dashed var(--line)}}
.dot{{width:9px;height:9px;border-radius:50%;flex:none;transform:translateY(1px)}}time{{color:var(--mut);min-width:96px;font:12px var(--mono)}}
.k{{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut)}}em{{color:var(--mut);font-style:normal}}
a{{color:inherit;text-decoration-color:var(--accent);text-underline-offset:2px}}a:focus-visible,summary:focus-visible{{outline:2px solid var(--accent);outline-offset:2px}}
details{{margin-top:36px;font:14px var(--sans)}}summary{{cursor:pointer;font-weight:600}}
.tbl{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;margin-top:10px}}td{{border-bottom:1px solid var(--line);padding:5px 6px;vertical-align:top}}td:first-child{{white-space:nowrap;color:var(--mut);font:12px var(--mono)}}
.sq{{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:5px}}
ol.moments{{list-style:none;padding:0;margin:28px 0 0;position:relative}}
ol.moments:before{{content:"";position:absolute;left:15px;top:8px;bottom:8px;width:2px;background:var(--line)}}
.mo{{display:flex;gap:14px;padding:0 0 22px;position:relative}}.mb{{min-width:0;flex:1}}
.num{{flex:none;width:32px;height:32px;border-radius:50%;border:2px solid;background:var(--bg);display:grid;place-items:center;font:600 14px var(--sans);z-index:1}}
.mh{{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}}.mo p{{margin:.2em 0 .3em;font-size:18px}}
details.src{{margin:0;font:13px var(--sans)}}details.src summary{{color:var(--mut);font-weight:400}}
.foot{{margin-top:30px;font:13px var(--sans);color:var(--mut)}}
</style>"""
    body = f"""<main>
<div class="kicker">Polymarket Watch · story report</div>
<h1>{html.escape(rep['title'])}</h1>
<p class="sum">{html.escape(rep['summary'])}</p>
<div class="verdict"><b>{html.escape(v.get('label', ''))}</b>: {html.escape(v.get('why', ''))}</div>
<div class="kicker" style="margin-top:24px">Price of “{html.escape(story['outcome'])}” · {html.escape(story['question'])}</div>
<div class="chartbox">{chart(story)}</div>
<div class="legend">{legend}</div>
{''.join(chs)}
{f'<section class="ch"><h2>Open questions</h2><ul>{oq}</ul></section>' if oq else ''}
<details><summary>Full timeline ({len(story['events'])} events)</summary><div class="tbl"><table>{full}</table></div></details>
<p class="foot">Built from public data: Polymarket prices and trades, Polygon deposits, Google News and GDELT headlines.
Headlines marked by day only have no exact hour. {writer_note}Observation, not proof.</p>
</main>"""
    if embed:
        return head + "\n" + body
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            + head + "</head><body>" + body + "</body></html>")


# ---------------------------------------------------------------- entry points
def from_case(cid):
    bt = json.loads((DATA / "backtest.json").read_text(encoding="utf-8"))
    c = next(c for c in bt["cases"] if c["id"] == cid)
    cfg = CASES[cid]
    s = int(datetime.fromisoformat(cfg["start"]).replace(tzinfo=timezone.utc).timestamp())
    e = int(datetime.fromisoformat(cfg["end"]).replace(tzinfo=timezone.utc).timestamp()) + 86400
    wallets = [w for w in sorted(c["wallets"], key=lambda w: -w["fingerprint"]) if w["fp_alert"]][:5]
    anchors = [a for a in cfg["anchors"] if s <= int(datetime.fromisoformat(a[0].replace("Z", "+00:00")).timestamp()) <= e]
    return build(c["market"]["condition"], "Yes", s, e, cfg["keywords"], wallets, anchors)


STOP = {"Will", "The", "By", "Before", "After", "In", "On", "Of", "And", "Or", "A", "An", "Who", "What", "When",
        "January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
        "November", "December", "Yes", "No", "End", "Next"}
STOPL = {"before", "after", "between", "during", "under", "above", "other", "their", "there", "which", "would",
         "still", "least", "continues", "through", "happen", "announce", "announces"}


def keywords(m):
    """Search words for a live market, from its question and place: 'Iran invade U.S.'-style queries."""
    q = m["question"]
    caps = [w.strip(".'") for w in re.findall(r"[A-Z][\w.'-]+", q) if w.strip(".'") not in STOP]
    verbs = [w for w in re.findall(r"\b[a-z]{5,}\b", q) if w not in STOPL][:2]
    base = ([m["place"]] if m.get("place") else []) + caps[:2]
    base = [w for i, w in enumerate(base) if not any(w.startswith(x) for x in base[:i])]   # 'Iran' covers 'Iranian'
    out = [" ".join(dict.fromkeys(base)), " ".join(dict.fromkeys(caps[:2] + verbs))]
    return [k for k in dict.fromkeys(out) if k.strip()]


def from_live(m, flagged, outcome):
    """Brief for an open market from the live scan: last ~10 days of news, prices and the flagged wallets' buys."""
    from scan import trades
    now = int(time.time())
    start = now - 10 * 86400
    ws = {w["wallet"]: w for w in flagged}
    cache = {}
    try:
        cache = json.loads((RUNTIME / "wallet_cache.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    by = {w: [] for w in ws}
    for t in trades(m["cond"], start):
        if t["proxy_wallet"] in by and t["side"] == "BUY" and t["outcome"] == outcome:
            by[t["proxy_wallet"]].append({"ts": t["timestamp"], "usd": round(t["size"] * t["price"], 2),
                                          "price": t["price"], "tx": t.get("transaction_hash")})
    wallets = []
    for w, info in ws.items():
        wallets.append({**info, "join": (cache.get(w) or {}).get("join"), "trades": sorted(by[w], key=lambda x: x["ts"]),
                        "profit_if_held": None})
    return build(m["cond"], outcome, start, now, keywords(m), wallets)

def save(name, story, rep):
    (RUNTIME / "stories").mkdir(parents=True, exist_ok=True)
    (RUNTIME / "stories" / f"{name}.json").write_text(json.dumps({"story": story, "report": rep}), encoding="utf-8")
    out = RUNTIME / "stories" / f"{name}.html"
    out.write_text(page(story, rep), encoding="utf-8")
    (RUNTIME / "stories" / f"{name}.embed.html").write_text(page(story, rep, embed=True), encoding="utf-8")
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    name = sys.argv[1]
    writer = sys.argv[sys.argv.index("--writer") + 1] if "--writer" in sys.argv else None
    st = from_case(name)
    print(f"  {len(st['events'])} events; writing the story...", flush=True)
    rep = write(st, writer)
    print("saved", save(name + ("-" + writer if writer else ""), st, rep))
