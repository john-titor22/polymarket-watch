"""Alerts on top of the live watchlist: noise filters, funder boost, Telegram push, paper-trading log, morning brief.

Runs after every live.refresh() (serve.py calls process(data)). Observe only: nothing here trades.

Filters (cut the noise the backtest controls showed):
  - noisy event: an event with >= NOISY_WALLETS long-shot buyers in 48h (Iran-style). There a wallet needs
    >= NOISY_MIN_USD of long-shot buys to count at all; smaller bets are dropped from alerts and the watchlist.
  - funder boost: wallets scoring >= TRACE_FROM get a one-hop funding trace (deposit receipts, public Polygon RPC).
    Two of them paid by the same personal wallet: +10 (+15 if in the same event). A funder already known from the
    backtest clusters (data/funding*.json, e.g. the Nobel pair's 0x36626bd8): +15.
Alerts:
  - wallet: adjusted score >= ALERT (70).
  - surge:  >= SURGE_WALLETS fresh wallets (< 7 days old) buying the same long shot within 48h, >= SURGE_USD together.
Each alert goes to Telegram (if TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID are set) and into the paper log, which
records the price at alert time and re-reads it at +1h, +6h, +24h, +72h and at resolution: how much move was left.

    python alerts.py                 # process data/live.json once (no Telegram unless the env is set)
    python alerts.py --chat-id       # after you message the bot: print the chat ids it has seen
    python alerts.py --test          # send a test message to Telegram
    python alerts.py --brief         # print the brief line
"""
import json
import os
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).parent
DATA = ROOT / "data"
RUNTIME = Path(os.environ.get("DATA_DIR", DATA))
ALERT, WATCH = 70, 40
NOISY_WALLETS, NOISY_MIN_USD = 6, 7500
TRACE_FROM, TRACE_MAX = 55, 25          # funding traces per refresh (cached for a day)
SURGE_WALLETS, SURGE_USD, FRESH_DAYS = 3, 5000, 7
CHECKS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "72h": 3 * 86400}
STATE_F, PAPER_F, FUND_F = RUNTIME / "alerts_state.json", RUNTIME / "paper.json", RUNTIME / "funder_cache.json"
SITE = "https://polymarket.com/event/"
STORY_BASE = os.environ.get("STORY_BASE", "https://homeserver.tail923c58.ts.net:8447")
_jobs = queue.Queue()
_worker = []


def _env(name):
    v = os.environ.get(name)
    if not v and (ROOT / ".env").exists():
        for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
            if line.startswith(name + "="):
                v = line.split("=", 1)[1].strip()
    return v or None


def _load(f, default):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(f, obj):
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    tmp.replace(f)


# ---------------------------------------------------------------- telegram
def telegram(method, **params):
    tok = _env("TELEGRAM_BOT_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/{method}",
                                 data=urllib.parse.urlencode(params).encode())
    try:
        return json.load(urllib.request.urlopen(req, timeout=20))
    except Exception as e:                       # never print the URL: it holds the token
        print("telegram", method, "failed:", type(e).__name__, flush=True)
        return None


def send(text):
    chat = _env("TELEGRAM_CHAT_ID")
    if not chat:
        return False
    r = telegram("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview="true")
    return bool(r and r.get("ok"))


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- funder boost
def known_funders():
    """Personal wallets that linked backtest wallets (same-owner clusters)."""
    out = set()
    for f in ("funding.json", "funding_deep.json"):
        d = _load(DATA / f, {})
        for l in d.get("links", []):
            if not l.get("weak") and l.get("via"):
                out.add(l["via"].lower())
    return out


def funders_of(w, cache):
    c = cache.get(w)
    if c and time.time() - c["at"] < 86400:
        return c["personal"]
    import funding                              # lazy: pulls in the RPC client
    personal = set()
    for d in funding.trace_wallet(w)[:8]:
        for a in d.get("direct", []) + d.get("upstream", []) + ([d["submitter"]] if d.get("submitter") else []):
            if a == w.lower() or int(a, 16) == 0:       # self, or a mint from the zero address
                continue
            k = cache.setdefault("_kind", {}).get(a) or funding.classify(a)["kind"]
            cache["_kind"][a] = k
            if k == "personal":
                personal.add(a)
    cache[w] = {"at": time.time(), "personal": sorted(personal)}
    return cache[w]["personal"]


# ---------------------------------------------------------------- scoring
def score(data):
    """Adds 'adj' (filtered + boosted score), 'noisy', 'boost' to each wallet; returns the kept wallets."""
    markets = data["markets"]
    per_event = defaultdict(set)
    for m in markets:
        for w in m["wallets"]:
            per_event[m["event_slug"]].add(w["wallet"])
    kept = []
    for m in markets:
        m["noisy"] = len(per_event[m["event_slug"]]) >= NOISY_WALLETS
        for w in m["wallets"]:
            w["adj"], w["boost"] = w["fingerprint"], []
            if m["noisy"] and w["spent"] < NOISY_MIN_USD:
                w["adj"], w["dropped"] = 0, f"small bet in a noisy event (< ${NOISY_MIN_USD:,})"
                continue
            kept.append((m, w))

    cache, known = _load(FUND_F, {}), known_funders()
    traced = 0
    by_funder = defaultdict(list)
    for m, w in sorted(kept, key=lambda x: -x[1]["fingerprint"]):
        if w["fingerprint"] < TRACE_FROM or traced >= TRACE_MAX:
            continue
        try:
            fs = funders_of(w["wallet"], cache)
        except Exception as e:
            print("funding trace failed", w["wallet"][:10], e, flush=True)
            continue
        traced += 1
        w["funders"] = fs
        for a in fs:
            by_funder[a].append((m, w))
            if a in known:
                w["boost"].append({"pts": 15, "why": f"funded by known cluster wallet {a[:10]}"})
    _save(FUND_F, cache)
    for a, group in by_funder.items():
        if len({w["wallet"] for _, w in group}) < 2 or len(group) > 4:   # > 4 = probably a hub we didn't spot
            continue
        for m, w in group:
            same = sum(1 for m2, w2 in group if w2["wallet"] != w["wallet"] and m2["event_slug"] == m["event_slug"])
            w["boost"].append({"pts": 15 if same else 10, "why": f"shares funder {a[:10]} with "
                               f"{len(group) - 1} other flagged wallet(s){' in the same event' if same else ''}"})
    for m, w in kept:
        seen = set()
        w["boost"] = [b for b in w["boost"] if not (b["why"] in seen or seen.add(b["why"]))]
        w["adj"] = min(100, w["fingerprint"] + sum(b["pts"] for b in w["boost"]))
    return kept


def surges(data):
    out = []
    for m in data["markets"]:
        by_out = defaultdict(list)
        for w in m["wallets"]:
            if w.get("dropped") or w["age_days"] is None or w["age_days"] >= FRESH_DAYS:
                continue
            by_out[w["outcome"]].append(w)
        for outcome, ws in by_out.items():
            usd = sum(w["spent"] for w in ws)
            if len(ws) >= SURGE_WALLETS and usd >= SURGE_USD:
                out.append({"m": m, "outcome": outcome, "wallets": ws, "usd": round(usd)})
    return out


def price_of(m, outcome):
    try:
        return m["prices"][m["outcomes"].index(outcome)]
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------- paper log
def _gamma_markets(conds):
    from scan import G, get
    res = {}
    for closed in ("false", "true"):
        todo = [c for c in conds if c not in res]
        for i in range(0, len(todo), 20):
            q = urllib.parse.urlencode([("condition_ids", c) for c in todo[i:i + 20]] + [("closed", closed)])
            try:
                for mk in get(G, "/markets?" + q):
                    res[mk["conditionId"]] = mk
            except Exception as e:
                print("gamma lookup failed:", e, flush=True)
    return res


def update_paper(paper, data, now):
    live = {m["cond"]: m for m in data["markets"]}
    open_ = [p for p in paper if not p.get("resolved")]
    missing = [p["cond"] for p in open_ if p["cond"] not in live]
    extra = _gamma_markets(sorted(set(missing))) if missing else {}
    for p in open_:
        if p["cond"] in live:
            px, closed = price_of(live[p["cond"]], p["outcome"]), False
        elif p["cond"] in extra:
            mk = extra[p["cond"]]
            outs = json.loads(mk["outcomes"]) if isinstance(mk["outcomes"], str) else mk["outcomes"]
            prices = [float(x) for x in (json.loads(mk["outcomePrices"]) if isinstance(mk["outcomePrices"], str) else mk["outcomePrices"])]
            px = prices[outs.index(p["outcome"])] if p["outcome"] in outs else None
            closed = bool(mk.get("closed"))
        else:
            continue
        if px is None:
            continue
        p["latest"], p["latest_ts"] = px, now
        p["peak"] = max(p.get("peak", px), px)
        for k, sec in CHECKS.items():
            if k not in p["checks"] and now - p["ts"] >= sec:
                p["checks"][k] = px
        if closed:
            p["resolved"] = {"ts": now, "price": px, "won": px >= 0.99}
    return paper


def paper_stats(paper):
    """Move left after our alert: cents gained per $ of max upside, at each checkpoint and at resolution."""
    out = {"n": len(paper), "resolved": sum(1 for p in paper if p.get("resolved"))}
    for k in list(CHECKS) + ["resolved"]:
        moves = []
        for p in paper:
            v = (p["resolved"]["price"] if p.get("resolved") else None) if k == "resolved" else p["checks"].get(k)
            if v is not None and p["price"] < 1:
                moves.append((v - p["price"]) / (1 - p["price"]))
        if moves:
            out[k] = {"n": len(moves), "avg_share_of_upside": round(sum(moves) / len(moves), 3),
                      "up": sum(1 for x in moves if x > 0)}
    return out


# ---------------------------------------------------------------- messages
def wallet_msg(m, w):
    who = w["name"] or w["pseudonym"] or w["wallet"][:10]
    age = f"{w['age_days']:.1f} d old" if w["age_days"] is not None else "age ?"
    why = "".join(f"\n  + {b['pts']}: {_esc(b['why'])}" for b in w.get("boost", []))
    return (f"🚨 <b>Polymarket alert · score {w['adj']}</b>\n"
            f"<b>{_esc(m['question'])}</b>\n"
            f"Wallet <b>{_esc(who)}</b> ({age}, {w['markets']} markets)\n"
            f"Bought <b>{_esc(w['outcome'])}</b>: ${w['spent']:,.0f} at {w['avg_price'] * 100:.1f}¢ "
            f"in {w['buys']} buy(s) → ${w['payout_if_right']:,.0f} if right\n"
            f"Fingerprint {w['fingerprint']} {json.dumps(w['fp_parts'])}{why}\n"
            f"{SITE}{m['event_slug']}\nhttps://polymarket.com/profile/{w['wallet']}")


def surge_msg(s):
    m = s["m"]
    names = ", ".join(_esc(w["name"] or w["pseudonym"] or w["wallet"][:8]) for w in s["wallets"][:6])
    return (f"🌊 <b>Fresh-money surge · {len(s['wallets'])} new wallets</b>\n"
            f"<b>{_esc(m['question'])}</b>\n"
            f"${s['usd']:,} on <b>{_esc(s['outcome'])}</b> (now {(price_of(m, s['outcome']) or 0) * 100:.1f}¢) "
            f"from wallets under {FRESH_DAYS} days old, last 48h\n{names}\n{SITE}{m['event_slug']}")


# ---------------------------------------------------------------- briefs after alerts
def brief_msg(rep, url):
    v = rep["verdict"]
    lines = "".join(f"\n• <b>{_esc(b['when'])}</b> {_esc(b['text'][:220])}" for b in rep["moments"][-6:])
    if rep["summary"].strip() == v["why"].strip():
        rep = {**rep, "summary": ""}
    return (f"📰 <b>{_esc(rep['title'])}</b>\n{_esc(rep['summary'])}\n\n<i>{_esc(v['label'])}</i>: {_esc(v['why'])}\n"
            f"{lines}\n\n{url}")


def make_brief(m, outcome, wallets, notify=True):
    import brief
    import story
    st = story.from_live(m, wallets, outcome)
    rep = brief.write(st, os.environ.get("STORY_WRITER", "local"))
    name = f"{m['cond'][:12]}-{int(time.time())}"
    story.save(name, st, rep)
    url = f"{STORY_BASE}/stories/{name}.html"
    sent = send(brief_msg(rep, url)) if notify else False
    print(f"BRIEF {m['question'][:60]} -> {url} telegram={sent}", flush=True)
    return url


def _brief_worker():
    while True:
        m, outcome, wallets = _jobs.get()
        try:
            make_brief(m, outcome, wallets)
        except Exception as e:
            print("brief failed:", m.get("question", "")[:60], e, flush=True)
        finally:
            _jobs.task_done()


def queue_brief(m, outcome, wallets):
    """One at a time in the background: the scan loop never waits for a brief."""
    if not _worker:
        _worker.append(threading.Thread(target=_brief_worker, daemon=True, name="briefs"))
        _worker[0].start()
    _jobs.put((m, outcome, wallets))


# ---------------------------------------------------------------- main hook
def process(data, notify=True):
    now = int(time.time())
    state = _load(STATE_F, {"sent": {}})
    paper = _load(PAPER_F, [])
    kept = score(data)
    new = []
    for m, w in kept:
        if w["adj"] < ALERT:
            continue
        key = f"w:{w['wallet']}:{m['cond']}"
        prev = state["sent"].get(key)
        if prev and w["spent"] < 2 * prev["spent"]:          # re-alert only if the position doubled
            continue
        state["sent"][key] = {"ts": now, "spent": w["spent"]}
        new.append(("wallet", m, w["outcome"], wallet_msg(m, w),
                    {"wallet": w["wallet"], "score": w["adj"], "spent": w["spent"], "_wallets": [w]}))
    for s in surges(data):
        m = s["m"]
        key = f"s:{m['cond']}:{s['outcome']}"
        prev = state["sent"].get(key)
        if prev and len(s["wallets"]) < prev["n"] + 2:
            continue
        state["sent"][key] = {"ts": now, "n": len(s["wallets"])}
        new.append(("surge", m, s["outcome"], surge_msg(s), {"wallets": len(s["wallets"]), "usd": s["usd"],
                                                              "_wallets": s["wallets"]}))

    briefs = {}
    for kind, m, outcome, text, info in new:
        ws = info.pop("_wallets")
        b = briefs.setdefault((m["cond"], outcome), (m, outcome, {}))
        for w in ws:
            b[2][w["wallet"]] = w
        px = price_of(m, outcome)
        sent = send(text) if notify else False
        paper.append({"id": f"{kind}-{m['cond'][:10]}-{now}", "type": kind, "ts": now, "cond": m["cond"],
                      "question": m["question"], "event_slug": m["event_slug"], "place": m["place"], "outcome": outcome,
                      "price": px, "checks": {}, "telegram": sent, **info})
        print(f"ALERT {kind} {m['question'][:60]} {outcome} @ {px} telegram={sent}", flush=True)
    if notify and os.environ.get("STORY_WRITER", "local") != "off":
        for m, outcome, ws in briefs.values():
            queue_brief(m, outcome, list(ws.values()))
    paper = update_paper(paper, data, now)
    # forget dedupe keys after 14 days
    state["sent"] = {k: v for k, v in state["sent"].items() if now - v["ts"] < 14 * 86400}
    _save(STATE_F, state)
    _save(PAPER_F, paper)
    data["alerts_new"] = len(new)
    return new


def brief(data, paper=None):
    """Short morning brief: top 3 hot markets, wallets on watch, alerts of the last 24h."""
    paper = paper if paper is not None else _load(PAPER_F, [])
    now = int(time.time())
    ms = data.get("markets", [])
    hot, seen = [], set()
    for m in ms:                                   # top 3, one per place
        k = m["place"] or m["event_slug"]
        if k in seen:
            continue
        seen.add(k)
        hot.append({"question": m["question"], "place": m["place"], "heat": m["heat"], "slug": m["event_slug"],
                    "top": max([w.get("adj", w["fingerprint"]) for w in m["wallets"]] or [0])})
        if len(hot) == 3:
            break
    watch = sorted(({"wallet": w["wallet"], "name": w["name"] or w["pseudonym"], "score": w.get("adj", w["fingerprint"]),
                     "question": m["question"], "spent": w["spent"]}
                    for m in ms for w in m["wallets"] if WATCH <= w.get("adj", w["fingerprint"]) < ALERT),
                   key=lambda x: -x["score"])
    alerts = [p for p in paper if now - p["ts"] < 86400]

    def short(q):
        q = q.rstrip("?")
        return q if len(q) <= 60 else q[:57].rsplit(" ", 1)[0] + "…"

    places = []
    for h in hot:
        p = h["place"] or short(h["question"])
        if p not in places:
            places.append(p)
    line = "Polymarket: "
    if alerts:
        a = alerts[-1]
        line += (f"{len(alerts)} alert{'s' if len(alerts) > 1 else ''} in the last day, latest on "
                 f"{short(a['question'])}. ")
    else:
        line += "no alerts overnight. "
    if places:
        line += f"Hottest: {', '.join(places[:3])}. "
    line += f"{len(watch)} wallet{'s' if len(watch) != 1 else ''} on watch" + (
        f", top one scores {watch[0]['score']}." if watch else ".")
    return {"generated": data.get("generated"), "line": line, "hot": hot, "watch": watch[:10], "n_watch": len(watch),
            "alerts": alerts[-10:], "paper": paper_stats(paper)}


if __name__ == "__main__":
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if "--chat-id" in sys.argv:
        r = telegram("getUpdates")
        if not r:
            sys.exit("TELEGRAM_BOT_TOKEN missing or invalid")
        chats = {(u.get("message") or u.get("my_chat_member") or {}).get("chat", {}).get("id"): (u.get("message") or {}).get("chat", {}).get("first_name") for u in r.get("result", [])}
        print(chats or "no messages yet: send /start to your bot, then run this again")
    elif "--brief" in sys.argv and len(sys.argv) > 2 and sys.argv[2].startswith("0x"):
        # python alerts.py --brief <condition>  -> brief of a live market's top wallets, sent to Telegram
        d = _load(RUNTIME / "live.json", {"markets": []})
        m = next(x for x in d["markets"] if x["cond"].startswith(sys.argv[2]))
        ws = m["wallets"][:3]
        print(make_brief(m, ws[0]["outcome"] if ws else m["outcomes"][0], ws, notify="--no-send" not in sys.argv))
    elif "--test" in sys.argv:
        print("sent" if send("✅ Polymarket Watch is connected. Alerts (score ≥ 70, fresh-money surges) will land here.") else "not sent (check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
    else:
        d = _load(RUNTIME / "live.json", None)
        if not d:
            sys.exit("no live.json yet: run python live.py")
        if "--brief" not in sys.argv:
            new = process(d, notify="--no-send" not in sys.argv)
            print(f"{len(new)} new alert(s)")
        print(brief(d)["line"])
