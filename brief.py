"""Brief: the story of a market in 5-8 key moments, one sentence each, plus a headline, 2 sentences and a verdict.

Code does the thinking: picks the moments (background news, wallet creations, runs of flagged buys with their
deposits, the big price move, the key event with the rush that followed, the reaction), writes a correct draft
line for each, and computes the verdict. The writer only turns drafts into readable sentences in ONE call:
  - local: Ollama on the server (free)       - claude: Claude Code CLI on the PC
Every number in the writer's text must exist in that moment's data; otherwise the code's draft is kept.
Rules for the writer live in writer_rules.md (Claude Code edits it after reviewing briefs).
"""
import json
import os
import re
import subprocess
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import newsq

ROOT = Path(__file__).parent
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("STORY_LOCAL_MODEL", "qwen2.5:7b-instruct")
MAX_BEATS = 8


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def _who(story, w):
    for x in story["wallets"]:
        if x["wallet"] == w:
            return x.get("name") or x.get("pseudonym") or w[:10]
    return w[:10]


def _cents(p):
    return f"{p * 100:.1f}¢"


def _price_at(story, ts):
    p = None
    for t, v in story["price"]:
        if t > ts:
            break
        p = v
    return p


def _fit(story):
    terms = {w.lower() for k in story.get("keywords", []) for w in k.split() if len(w) >= 4 and w[0].isupper()}
    place = {w.lower() for w in (story.get("keywords") or [""])[0].split()[:1]}     # the country: weakest match

    def fit(e):
        t = e["text"].lower()
        return sum(1 if w in place else 3 for w in terms if w in t)
    fit.specific = bool(terms - place)
    return fit


def relevant_news(story):
    """News that names the market's subject. The country alone is not enough: a Gaza roundup that mentions France
    is not Melenchon news."""
    fit = _fit(story)
    return [e for e in story["events"] if e["kind"] == "news" and (not fit.specific or fit(e) >= 3)]


# ---------------------------------------------------------------- picking the moments
def beats(story):
    ev = story["events"]
    out = []
    anchors = [e for e in ev if e["kind"] == "anchor"]
    t_key = anchors[0]["ts"] if anchors else None
    money = [e for e in ev if e["kind"] == "money"]

    # runs of flagged buys (gaps under 18h), with deposits that came just before or during
    runs, cur = [], []
    for e in money:
        if cur and e["ts"] - cur[-1]["ts"] > 18 * 3600:
            runs.append(cur)
            cur = []
        cur.append(e)
    if cur:
        runs.append(cur)
    for r in runs:
        a, b = r[0]["ts"], r[-1]["ts"]
        deps = [e for e in ev if e["kind"] == "chain" and "receives" in e["text"] and a - 6 * 3600 <= e["ts"] <= b
                and float(re.sub(r"[^\d.]", "", e["text"].split("$")[-1]) or 0) >= 1000]
        by = defaultdict(float)
        for e in r:
            by[e["wallet"]] += e["usd"]
        who = " and ".join(_who(story, w) for w in by)
        lo, hi = min(e["price"] for e in r), max(e["price"] for e in r)
        px = _cents(lo) if abs(hi - lo) < 0.002 else f"{lo * 100:.1f}-{_cents(hi)}"
        n = "in one buy" if len(r) == 1 else f"over {len(r)} buys"
        bet = f"put{'s' if len(by) == 1 else ''} ${sum(by.values()):,.0f} on {story['outcome']} at {px} {n}"
        if deps:
            amt = deps[0]["text"].split("$")[-1]
            draft = f"{_who(story, deps[0]['wallet'])} is funded with ${amt}, then " + (bet if len(by) == 1 else f"{who} {bet}")
        else:
            draft = f"{who} {bet}"
        if t_key and b < t_key:
            h = (t_key - b) / 3600
            lead = f"{h:.0f} hours" if h < 48 else f"{h / 24:.1f} days"
            draft += (f"; the last came {lead} before the first report" if len(r) > 1 else f", {lead} before the first report")
        out.append({"ts": a, "kind": "money", "draft": draft + ".", "events": [e["id"] for e in deps + r], "prio": 1})

    # wallet creations close together = one moment
    made = [e for e in ev if e["kind"] == "chain" and e["text"].endswith("is created")]
    if made:
        names = [e["text"][len("Wallet "):-len(" is created")] for e in made]
        span = (made[-1]["ts"] - made[0]["ts"]) / 3600
        words = {2: "Two", 3: "Three", 4: "Four", 5: "Five"}
        draft = (f"A new wallet, {names[0]}, appears" if len(made) == 1 else
                 f"{words.get(len(made), len(made))} new wallets appear {span:.0f} hours apart: "
                 f"{', '.join(names[:-1])} and {names[-1]}")
        out.append({"ts": made[0]["ts"], "kind": "chain", "draft": draft + ".", "events": [e["id"] for e in made], "prio": 2})

    # key moments, with the rush of money and the price right after
    for an in anchors:
        crowd = [e for e in ev if e["kind"] == "crowd" and an["ts"] <= e["ts"] <= an["ts"] + 6 * 3600]
        draft = an["text"]
        ids = [an["id"]]
        if crowd:
            peak = max(crowd, key=lambda e: e["usd"])
            p = _price_at(story, an["ts"] + 6 * 3600)
            draft += f". Within hours, up to ${peak['usd']:,} an hour pours into {story['outcome']}"
            if p is not None:
                draft += f" and the price hits {_cents(p)}"
            ids += [e["id"] for e in crowd]
        out.append({"ts": an["ts"], "kind": "anchor", "draft": draft + ".", "events": ids, "prio": 0})

    # news: the busiest day before the first flagged buy (background), the last news day before the key moment,
    # and the reaction after it. Only headlines naming the market's subject count (the country alone is not enough:
    # a Gaza roundup that mentions France is not Melenchon news); the count shown is of those headlines only.
    fit = _fit(story)
    news = relevant_news(story)
    by_day = defaultdict(list)
    for e in news:
        by_day[utc(e["ts"]).date()].append(e)
    first_money = money[0]["ts"] if money else t_key
    picks = []
    if first_money:
        before = [d for d in by_day if utc(by_day[d][0]["ts"]) < utc(first_money)]
        if before:                                        # live: the news right before the bet (what the verdict
            pick = max(before) if not t_key else max(before, key=lambda d: len(by_day[d]))   # counts); backtest: busiest
            picks.append((pick, "background"))
    if not t_key and by_day:                              # live market: the latest news so far
        last = max(by_day)
        if not picks or last != picks[0][0]:
            picks.append((last, "latest"))
    if t_key:
        late = [d for d in by_day if utc(t_key).date() > d and (not picks or d != picks[0][0])
                and (not money or utc(by_day[d][0]["ts"]) > utc(money[0]["ts"]))]
        if late:
            picks.append((max(late), "just before"))
        after = [d for d in by_day if d > utc(t_key).date()]
        if after:
            picks.append((max(after, key=lambda d: len(by_day[d])), "reaction"))
    for d, why in picks:
        items = [e for e in by_day[d] if why != "background" or e["ts"] < first_money]   # background = before the bet
        items = sorted(items, key=lambda e: (-fit(e), newsq.soft(e["text"]), newsq.tier(e.get("source"))))
        top = items[0]
        more = f" (+{len(items) - 1} more that day)" if len(items) > 1 else ""
        draft = f"{top.get('source') or 'News'}: \"{top['text']}\"{more}"
        out.append({"ts": items[0]["ts"], "kind": "news", "draft": draft + ".", "events": [e["id"] for e in items[:6]],
                    "prio": 3 if why != "reaction" else 4, "news_role": why})

    # the biggest price move before the key moment that isn't explained by it
    jumps = [e for e in ev if e["kind"] == "price" and (not t_key or e["ts"] < t_key - 3600)]
    if jumps:
        j = max(jumps, key=lambda e: abs(e["to"] - e["from"]))
        quiet = utc(j["ts"]).date() not in by_day
        out.append({"ts": j["ts"], "kind": "price", "draft": f"{story['outcome']} {'jumps' if j['to'] > j['from'] else 'drops'} "
                    f"from {_cents(j['from'])} to {_cents(j['to'])}{' with no headline that day' if quiet else ''}.",
                    "events": [j["id"]], "prio": 5})

    out.sort(key=lambda b: b["prio"])
    out = out[:MAX_BEATS]
    order = {"news": 0, "chain": 1, "money": 2, "anchor": 3, "price": 4}
    out.sort(key=lambda b: (b["ts"], order.get(b["kind"], 5)))   # same minute: wallet appears, then buys
    for b in out:
        day_only = b["kind"] == "news"
        b["when"] = utc(b["ts"]).strftime("%b %d" if day_only else "%b %d %H:%M")
    return out


def verdict(story):
    ev = story["events"]
    anchors = [e for e in ev if e["kind"] == "anchor"]
    money = [e for e in ev if e["kind"] == "money"]
    if not money:
        return {"label": "unclear", "why": "No flagged wallet bought in this window."}
    if not anchors:                                        # live: the event hasn't happened (yet)
        first = money[0]["ts"]
        news24 = [e for e in relevant_news(story) if first - 86400 <= e["ts"] <= first]
        usd = sum(e["usd"] for e in money)
        if not news24:
            return {"label": "money without news", "why": f"${usd:,.0f} of flagged buys, and no headline on this topic in "
                    "the 24 hours before the first one. Watch for news."}
        return {"label": "open", "why": f"${usd:,.0f} of flagged buys; {len(news24)} headline"
                f"{'s' if len(news24) > 1 else ''} on this topic in the 24 hours before the first one."}
    t = anchors[0]["ts"]
    before = [e for e in money if e["ts"] < t]
    usd_b, usd = sum(e["usd"] for e in before), sum(e["usd"] for e in money)
    if usd_b / usd >= 0.8:
        first = (t - min(e["ts"] for e in before)) / 86400
        last = (t - max(e["ts"] for e in before)) / 3600
        return {"label": "money ahead of news",
                "why": f"${usd_b:,.0f} of flagged buys came before the first report: the first {first:.1f} days ahead, "
                       f"the last {last:.1f} hours ahead."}
    if usd_b / usd <= 0.2:
        return {"label": "money followed news", "why": "Most flagged buys came after the first report."}
    return {"label": "mixed", "why": f"${usd_b:,.0f} of ${usd:,.0f} in flagged buys came before the first report."}


# ---------------------------------------------------------------- fact check
NUM = re.compile(r"\$\s?[\d,]+(?:\.\d+)?k?|\d+(?:\.\d+)?\s?¢|\b\d{1,2}:\d{2}\b")


def _norm(tok):
    t = tok.replace(" ", "").replace(",", "")
    if t.startswith("$"):
        v = t[1:]
        try:
            return ("$", round(float(v.rstrip("k")) * (1000 if v.endswith("k") else 1)))
        except ValueError:
            return ("$", v)
    if t.endswith("¢"):
        return ("¢", round(float(t[:-1]), 1))
    return ("t", t.zfill(5))


def _ok_set(text):
    return {_norm(m) for m in NUM.findall(text)}


def bad_numbers(text, ok):
    bad = []
    for m in NUM.findall(text):
        n = _norm(m)
        if n in ok or (n[0] == "$" and isinstance(n[1], int) and any(
                k[0] == "$" and isinstance(k[1], int) and k[1] and abs(k[1] - n[1]) / k[1] < 0.02 for k in ok)):
            continue
        bad.append(m)
    return bad


COMMON = {"Headline", "Yes", "No", "First", "Within", "New", "The", "This", "That", "After", "Before", "Will", "Were"}


def subject_words(draft):
    """Names the sentence must keep (wallets, places, outlets): capitalised words of 4+ letters, minus common ones."""
    words = re.findall(r"\b[A-Z][\w.-]{3,}|\b0x[0-9a-f]{6,}", draft)
    return [w.strip(".") for w in words if w.strip(".") not in COMMON]


CAUSAL = re.compile(r"\b(after|following|in response to|on the back of|amid|spawns?|sparks?|triggers?|prompts?)\b", re.I)


def order_error(text, bs):
    """The writer may not say the money followed news when no news moment comes before the first flagged buy."""
    fb = _first_buy(bs)
    if fb is None or not CAUSAL.search(text):
        return False
    if not any(b["kind"] == "news" and b["ts"] < fb for b in bs):
        return True
    said = newsq.stems(text)                                # cites a later article as the cause ("anti-elite")
    common = set.intersection(*[newsq.stems(b["draft"]) for b in bs if b["kind"] == "news"]) \
        if sum(b["kind"] == "news" for b in bs) > 1 else set()
    for b in bs:
        if b["kind"] == "news" and b["ts"] >= fb:
            own = newsq.stems(b["draft"].split(":", 1)[-1]) - common
            if len(own & said) >= 2:
                return True
    return False


# ---------------------------------------------------------------- writers
def _rules():
    """writer_rules.md (in the code) + rules the weekly review added (runtime/writer_rules_extra.md)."""
    out = ""
    for f in (ROOT / "writer_rules.md", Path(os.environ.get("DATA_DIR", ROOT / "data")) / "writer_rules_extra.md"):
        try:
            out += f.read_text(encoding="utf-8") + "\n"
        except Exception:
            pass
    return out.strip()


def _first_buy(bs):
    return min((b["ts"] for b in bs if b["kind"] == "money"), default=None)


def prompt(story, bs, v, lang="en"):
    fb = _first_buy(bs)
    tag = lambda b: "" if fb is None or b["kind"] != "news" else (" (BEFORE the first flagged buy)" if b["ts"] < fb
                                                                  else " (AFTER the first flagged buy)")
    lines = "\n".join(f"- [{b['when']}]{tag(b)} {b['draft']}" for b in bs)
    style = newsq.tuning().get("style_notes", "")
    return (f"{_rules()}\n{style}\n\nMARKET: {story['question']}\nVERDICT: {v['label']}: {v['why']}\n\nKEY MOMENTS:\n{lines}\n\n"
            "Write a headline (max 10 words) and a summary of exactly 2 short sentences: what happened, and what the "
            "flagged money did relative to the news. Use only the facts above. Write it the way a good reporter "
            "would text it to a friend: plain words, no 'notably', 'significant', 'amid', 'this development'.\n"
            + ("Write the headline and summary in French. Keep amounts and prices exactly as written ($862, 14.0¢).\n"
               if lang == "fr" else "") +
            'Answer JSON only: {"title": "...", "summary": "..."}')


def schema(n=None):
    return {"type": "object", "properties": {"title": {"type": "string"}, "summary": {"type": "string"}},
            "required": ["title", "summary"]}


def run_local(p, n, model=None):
    model = model or MODEL
    extra = {"think": False} if "qwen3" in model else {}
    body = json.dumps({"model": model, "stream": False, "format": schema(n), **extra,
                       "messages": [{"role": "system", "content": "You are a careful news editor. You only use the "
                                     "facts given. You answer in JSON."}, {"role": "user", "content": p}],
                       "options": {"temperature": 0.2, "num_ctx": 4096, "num_thread": 3}}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(OLLAMA + "/api/chat", data=body,
                                         headers={"Content-Type": "application/json"}), timeout=1800))
    return r["message"]["content"]


def run_claude(p, n=None):
    return subprocess.run(["claude", "-p", "--model", "sonnet", "--output-format", "text"], input=p,
                          capture_output=True, text=True, encoding="utf-8", timeout=600).stdout


def translate_fr(texts, writer="local"):
    """Code-written English lines -> French, one call. A line whose numbers or names don't survive stays English."""
    p = ("Translate each line into natural French (press style). Keep every amount, price, time, wallet name and "
         "outlet name exactly as written ($862, 14.0¢, 13:17, 100ballesetunMarx). Same order, same count.\n\n"
         + "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1)) + '\n\nAnswer JSON only: {"lines": ["...", ...]}')
    try:
        if writer == "claude":
            raw = run_claude(p)
        else:
            body = json.dumps({"model": MODEL, "stream": False, "format": {"type": "object", "properties": {
                "lines": {"type": "array", "items": {"type": "string"}}}, "required": ["lines"]},
                "messages": [{"role": "user", "content": p}],
                "options": {"temperature": 0.1, "num_ctx": 4096, "num_thread": 3}}).encode()
            raw = json.load(urllib.request.urlopen(urllib.request.Request(
                OLLAMA + "/api/chat", data=body, headers={"Content-Type": "application/json"}), timeout=1800))["message"]["content"]
        out = json.loads(raw[raw.find("{"): raw.rfind("}") + 1]).get("lines") or []
    except Exception:
        return texts
    res = []
    for i, t in enumerate(texts):
        f = str(out[i]).strip() if i < len(out) else ""
        f = re.sub(r"^\d+\.\s*", "", f)
        names = [w for w in subject_words(t) if w.startswith("0x") or re.search(r"\d|\.|[a-z][A-Z]", w)]
        ok = f and not bad_numbers(f, _ok_set(t)) and all(w in f for w in names)   # wallets, outlets survive
        res.append(f if ok else t)
    return res


VERDICT_FR = {"money without news": "argent sans nouvelle", "money ahead of news": "l'argent avant la nouvelle",
              "money followed news": "l'argent après la nouvelle", "mixed": "mixte", "open": "ouvert",
              "unclear": "incertain"}


def write(story, writer="local", log=print, lang="en"):
    """Moments: the code's lines. Headline + summary: the writer (local / claude), checked; 'none' = code only."""
    t0 = time.time()
    v = verdict(story)
    bs = beats(story)
    for b in bs:
        b["text"] = b["draft"]
    log(f"  brief: {len(bs)} key moments, verdict: {v['label']}; writer: {writer}")
    title, summary, check = story["question"], v["why"], "code only"
    if writer in ("local", "claude"):
        try:
            raw = (run_local if writer == "local" else run_claude)(prompt(story, bs, v, lang), len(bs))
            out = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
            every = _ok_set(" ".join(b["draft"] for b in bs) + " " + v["why"] + " " + story["question"])
            t, sm = str(out.get("title") or "").strip(), str(out.get("summary") or "").strip()
            bad = bad_numbers(t + " " + sm, every)
            if order_error(t + " " + sm, bs):
                bad.append("says the buying followed news that came later")
            if t and sm and not bad and len(t) <= 90:
                title, summary, check = t, sm, "ok"
            else:
                check = f"writer text rejected ({', '.join(bad) or 'empty or too long'})"
        except Exception as e:
            check = f"writer failed: {str(e)[:80]}"
    if lang == "fr" and writer in ("local", "claude"):
        fr = translate_fr([b["text"] for b in bs] + [v["why"]] + ([summary] if check != "ok" else []), writer)
        for b, t in zip(bs, fr):
            b["text"] = t
        v = {**v, "label_fr": VERDICT_FR.get(v["label"], v["label"]), "why": fr[len(bs)]}
        if check != "ok":
            summary = fr[-1]
    secs = round(time.time() - t0)
    log(f"  done in {secs}s; headline/summary: {check}")
    return {"title": title, "summary": summary, "verdict": v, "moments": bs, "lang": lang,
            "writer": {"model": MODEL if writer == "local" else "claude (sonnet)" if writer == "claude" else "none",
                       "seconds": secs, "check": check}}
