"""Backtest: would the insider detectors have caught the known Polymarket cases BEFORE the news?

For each case market: pulls every trade >= $50 around the event (Data API v2, public, no login),
profiles the wallets that bought the winning side, then scores them two ways:
  1. TRACKER: a replica of pselamy/polymarket-insider-tracker's rules (fresh wallet <48h + >=$1k,
     size >= 2% of 24h volume, niche market <$50k/day; weights .40/.35/.25, x1.2 for 2+ signals,
     alert >= 0.80). No on-chain nonce / order-book depth here, so its bonuses for those are left out.
  2. FINGERPRINT: our score (0-100) built from the Maduro case: fresh account, single theme,
     long-shot price, split buys, bought in the last 24h before news, warm-up bets in related markets.
Writes data/backtest.json for the map. Observe only.
"""
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

D = "https://data-api.polymarket.com/v2"
G = "https://gamma-api.polymarket.com"
OUT = Path(__file__).parent / "data"
UA = {"User-Agent": "Mozilla/5.0 (research script)"}


def iso(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


CASES = [
    {"id": "maduro", "title": "Maduro captured", "market_q": "Maduro out by January 31, 2026?",
     "event": "maduro-out-in-2025", "outcome": "Yes",
     "news_ts": iso("2026-01-03T06:00:00Z"),
     "news_label": "First explosions reported in Caracas (~2:00 local)",
     "keywords": r"venezuela|maduro|caracas|war powers|invade|machado",
     "status": "Charged: US Army master sergeant indicted (SDNY, Apr 2026)",
     "source": "https://www.justice.gov/opa/pr/us-soldier-charged-using-classified-information-profit-prediction-market-bets"},
    {"id": "iran", "title": "US strikes Iran (Feb 2026)", "market_q": "US strikes Iran by February 28, 2026?",
     "event": "us-strikes-iran-by", "outcome": "Yes",
     "news_ts": None,   # no exact public timestamp: use the market's own repricing
     "news_label": "Market repriced (no exact public timestamp for the first strike reports)",
     "keywords": r"iran|tehran|khamenei|israel|strike|hormuz|irgc",
     "status": "Flagged by Bubblemaps: 6 fresh wallets, ~$1-1.2M. Unproven.",
     "source": "https://www.theblock.co/post/391650/fresh-accounts-netted-1-million-on-polymarket-hours-before-us-airstrikes-on-iran-bubblemaps"},
    {"id": "nobel", "title": "Nobel Peace Prize leak", "market_q": "Machado",
     "event": "nobel-peace-prize-winner-2025", "outcome": "Yes",
     "news_ts": iso("2025-10-10T09:00:00Z"),
     "news_label": "Official announcement in Oslo (11:00 CEST)",
     "keywords": r"nobel|machado|peace prize|venezuela",
     "status": "Leak: Nobel Institute blames a cyberattack. No charges.",
     "source": "https://www.bloomberg.com/news/articles/2025-10-13/norway-suspects-espionage-in-nobel-peace-prize-winner-breach"},
    # CONTROLS: same theme, long-shot "Yes" that did NOT happen. A good detector stays quiet here.
    {"id": "ctrl-maduro", "control": True, "title": "Control: Maduro out in 2025 (didn't happen)",
     "market_q": "Maduro out in 2025?", "event": "maduro-out-in-2025", "outcome": "Yes",
     "news_ts": iso("2026-01-01T04:00:00Z"), "news_label": "Deadline: end of 2025 (ET). Resolved No.",
     "keywords": r"venezuela|maduro|caracas|war powers|invade|machado",
     "status": "Control: long-shot Yes that lost", "source": "https://polymarket.com/event/maduro-out-in-2025"},
    {"id": "ctrl-iran", "control": True, "title": "Control: US strikes Iran by Feb 20 (didn't happen)",
     "market_q": "February 20, 2026", "event": "us-strikes-iran-by", "outcome": "Yes",
     "news_ts": iso("2026-02-21T05:00:00Z"), "news_label": "Deadline: end of Feb 20 (ET). Resolved No.",
     "keywords": r"iran|tehran|khamenei|israel|strike|hormuz|irgc",
     "status": "Control: long-shot Yes that lost", "source": "https://polymarket.com/event/us-strikes-iran-by"},
]


def get(base, path, **q):
    url = base + path + ("?" + urllib.parse.urlencode(q) if q else "")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                time.sleep(float(e.headers.get("Retry-After") or 2) + attempt)
                continue
            raise
        except Exception:
            time.sleep(1 + attempt)
    raise RuntimeError("failed: " + url)


def find_market(case):
    ev = get(G, f"/events/slug/{case['event']}")
    for m in ev["markets"]:
        if case["market_q"].lower() in m["question"].lower():
            return m
    raise SystemExit(f"market not found for {case['id']}")


def trades(cond, oldest_ts):
    """All trades >= $50 on a market, newest first, back to oldest_ts."""
    out, cur = [], None
    while True:
        q = dict(condition=cond, limit=1000, filter_type="CASH", filter_amount=50)
        if cur:
            q["cursor"] = cur
        r = get(D, "/trades", **q)
        out += r["data"]
        cur = r["pagination"].get("next_cursor")
        if not cur or not r["data"] or r["data"][-1]["timestamp"] < oldest_ts:
            return [t for t in out if t["timestamp"] >= oldest_ts]


def price_history(token, start, end):
    """30-minute price points of one outcome token (CLOB; the Data API only gives 3h buckets)."""
    pts = {}
    for a in range(start, end, 4 * 86400):   # the CLOB rejects long ranges: ask 4 days at a time
        try:
            r = get("https://clob.polymarket.com", "/prices-history", market=token, startTs=a,
                    endTs=min(end, a + 4 * 86400), fidelity=30)
        except urllib.error.HTTPError:
            continue
        for p in r.get("history", []):
            pts[int(p["t"])] = round(float(p["p"]), 4)
    return sorted([t, p] for t, p in pts.items())


def wallet_profile(w):
    stats = get(D, "/user-stats", user=w).get("data") or {}
    acts, cur = [], None
    for _ in range(3):   # first 1500 activities, oldest first
        q = dict(user=w, limit=500, sort_by="TIMESTAMP", sort_direction="ASC", type="TRADE")
        if cur:
            q["cursor"] = cur
        r = get(D, "/activity", **q)
        acts += r["data"]
        cur = r["pagination"].get("next_cursor")
        if not cur:
            break
    return stats, acts


def tracker_score(notional, age_h, vol24):
    """Replica of the tracker's per-trade score."""
    sig = {}
    if age_h is not None and age_h < 48 and notional >= 1000:
        c = 0.5 + (0.1 if age_h < 2 else 0) + (0.1 if notional > 10000 else 0)
        sig["fresh_wallet"] = c
    ratio = notional / vol24 if vol24 else 0
    if ratio > 0.02:
        sig["size_anomaly"] = min(ratio / 0.02, 3.0) / 3.0 * 0.5
    if vol24 < 50000 and notional >= 500:
        sig["niche_market"] = 1.0
        if "size_anomaly" in sig:
            sig["size_anomaly"] = min(1.0, sig["size_anomaly"] * 1.5)
    w = {"fresh_wallet": 0.40, "size_anomaly": 0.35, "niche_market": 0.25}
    s = sum(w[k] * v for k, v in sig.items())
    if len(sig) >= 2:
        s *= 1.2
    return round(min(1.0, s), 3), sorted(sig)


def run_case(case):
    m = find_market(case)
    cond = m["conditionId"]
    outcomes = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
    tokens = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
    win_token = tokens[outcomes.index(case["outcome"])]
    closed = iso(m["closedTime"].replace(" ", "T").replace("+00", "+00:00")) if m.get("closedTime") else int(time.time())
    print(f"[{case['id']}] {m['question']}  cond={cond[:12]}", flush=True)

    t_end = (case["news_ts"] or closed) + 6 * 3600
    t_start = t_end - 16 * 86400
    hist = price_history(win_token, t_start, t_end)
    news = case["news_ts"]
    if news is None:   # first time the winning side trades >= 0.90
        news = next((t for t, p in hist if p >= 0.9), closed)
        case["news_derived"] = True
    win_start = news - 7 * 86400
    tr = trades(cond, win_start - 86400)
    tr = [t for t in tr if t["timestamp"] <= news + 6 * 3600]
    tr.sort(key=lambda t: t["timestamp"])
    print(f"  {len(tr)} trades, news at {datetime.fromtimestamp(news, timezone.utc):%Y-%m-%d %H:%M} UTC", flush=True)

    # rolling 24h volume (from the >= $50 trades: slightly underestimates, so size signals err high)
    times = [t["timestamp"] for t in tr]
    cash = [t["size"] * t["price"] for t in tr]
    vol24 = []
    j, run = 0, 0.0
    for i, ts in enumerate(times):
        run += cash[i]
        while times[j] < ts - 86400:
            run -= cash[j]
            j += 1
        vol24.append(run)

    # buyers of the winning side before the news
    buys = defaultdict(list)
    for i, t in enumerate(tr):
        if t["side"] == "BUY" and t["outcome"] == case["outcome"] and win_start <= t["timestamp"] < news:
            buys[t["proxy_wallet"]].append((t, vol24[i]))
    ranked = sorted(buys, key=lambda w: -sum(t["size"] * t["price"] for t, _ in buys[w]))
    ranked = [w for w in ranked if sum(t["size"] * t["price"] for t, _ in buys[w]) >= 1000][:45]
    print(f"  profiling {len(ranked)} wallets", flush=True)

    kw = re.compile(case["keywords"], re.I)
    wallets, related = [], defaultdict(float)
    for w in ranked:
        stats, acts = wallet_profile(w)
        join = stats.get("join_date") or (acts[0]["timestamp"] if acts else None)
        mine = buys[w]
        first_buy = mine[0][0]["timestamp"]
        spent = sum(t["size"] * t["price"] for t, _ in mine)
        shares = sum(t["size"] for t, _ in mine)
        avg_px = spent / shares if shares else 0
        age_days = (first_buy - join) / 86400 if join else None
        # markets this wallet traded (from its first 1500 trades)
        mk = {}
        for a in acts:
            k = a.get("condition_id")
            if k and k not in mk:
                mk[k] = {"title": a.get("title", ""), "first": a["timestamp"], "usd": 0.0}
            if k:
                mk[k]["usd"] += float(a.get("usdc_size") or 0)
        themed = [k for k, v in mk.items() if kw.search(v["title"])]
        theme_share = len(themed) / len(mk) if mk else 0
        warmup = [k for k in themed if k != cond and mk[k]["first"] < first_buy]
        exited = any(a["timestamp"] > news and a.get("side") == "SELL" and a.get("condition_id") == cond for a in acts)
        per_trade = []
        best = (0, [])
        for t, v in mine:
            age_h = (t["timestamp"] - join) / 3600 if join else None
            s, sigs = tracker_score(t["size"] * t["price"], age_h, v)
            per_trade.append({"ts": t["timestamp"], "usd": round(t["size"] * t["price"], 2), "price": t["price"],
                              "tracker": s, "signals": sigs, "tx": t.get("transaction_hash")})
            if s > best[0]:
                best = (s, sigs)
        # Fingerprint v2: only what is visible LIVE (no hindsight). v1 used "bought <24h before news",
        # which separates cases from controls perfectly but can't be known in advance -> shown apart.
        fp = {
            "fresh": 30 if age_days is not None and age_days < 2 else 25 if age_days is not None and age_days < 7 else 0,
            "conviction": 25 if spent >= 10000 else 12 if spent >= 5000 else 0,
            "single_theme": 15 if theme_share >= 0.8 else 7 if theme_share >= 0.5 else 0,
            "long_shot": 10 if avg_px <= 0.25 else 5 if avg_px <= 0.4 else 0,
            "split_buys": 10 if len(mine) >= 3 else 0,
            "warm_up": 10 if warmup else 0,
        }
        name = mine[0][0].get("name") or ""
        wallets.append({
            "wallet": w, "name": name if not name.startswith("0x") else "", "pseudonym": mine[0][0].get("pseudonym", ""),
            "join": join, "age_days": None if age_days is None else round(age_days, 2),
            "markets": len(mk), "theme_share": round(theme_share, 2), "warmup": len(warmup),
            "spent": round(spent, 2), "avg_price": round(avg_px, 4), "buys": len(mine),
            "first_buy": first_buy, "last_buy": mine[-1][0]["timestamp"],
            "hours_before_news": round((news - mine[-1][0]["timestamp"]) / 3600, 1),
            "profit_if_held": round((-spent) if case.get("control") else shares - spent, 2), "exited_after": exited,
            "tracker_max": best[0], "tracker_alert": best[0] >= 0.8, "tracker_signals": best[1],
            "fingerprint": sum(fp.values()), "fp_parts": fp, "fp_alert": sum(fp.values()) >= 70,
            "hindsight_last24h": news - mine[-1][0]["timestamp"] < 86400, "trades": per_trade,
            "other_markets": [{"cond": k, "title": v["title"], "usd": round(v["usd"], 2), "themed": k in themed}
                              for k, v in sorted(mk.items(), key=lambda kv: -kv[1]["usd"])[:12]],
        })
        for k in themed:
            if k != cond:
                related[k] += mk[k]["usd"]
        time.sleep(0.15)

    wallets.sort(key=lambda x: -x["fingerprint"] * 100000 - x["spent"])
    # every winning-side buy in the window, for the timeline bubbles
    bubbles = [{"ts": t["timestamp"], "usd": round(t["size"] * t["price"], 2), "price": t["price"], "w": t["proxy_wallet"]}
               for t in tr if t["side"] == "BUY" and t["outcome"] == case["outcome"]
               and win_start <= t["timestamp"] <= news + 6 * 3600 and t["size"] * t["price"] >= 200]
    return {**{k: case[k] for k in ("id", "title", "news_label", "status", "source")},
            "news_ts": news, "news_derived": bool(case.get("news_derived")), "window_start": win_start,
            "control": bool(case.get("control")),
            "market": {"question": m["question"], "condition": cond, "slug": m.get("slug"),
                       "event": case["event"], "volume": round(float(m.get("volume") or 0))},
            "price": hist, "bubbles": bubbles, "wallets": wallets,
            "trades_scanned": len(tr)}


def main():
    OUT.mkdir(exist_ok=True)
    want = sys.argv[1:]
    res = [run_case(c) for c in CASES if not want or c["id"] in want]
    data = {"generated": int(time.time()), "cases": res,
            "method": {"tracker": "replica of pselamy/polymarket-insider-tracker scoring (no nonce/book depth)",
                       "fingerprint": "v2 (live-visible only): fresh<2d 30 / <7d 25, spent>=$10k 25 / >=$5k 12, single theme>=80% 15 / >=50% 7, "
                                      "avg price<=0.25 10 / <=0.40 5, 3+ buys 10, warm-up bets in related markets 10",
                       "alert": "tracker >= 0.80, fingerprint >= 70"}}
    (OUT / "backtest.json").write_text(json.dumps(data), encoding="utf-8")
    for c in res:
        ws = c["wallets"]
        print(f"\n== {c['title']}: {len(ws)} wallets bought >= $1k of the winning side in the 7 days before news")
        print(f"   tracker alerts: {sum(w['tracker_alert'] for w in ws)} | fingerprint v2 >= 70: {sum(w['fp_alert'] for w in ws)}")
        for w in ws[:8]:
            print(f"   fp={w['fingerprint']:3d} trk={w['tracker_max']:.2f} ${w['spent']:>9,.0f} @ {w['avg_price']:.3f} "
                  f"age={w['age_days']}d mk={w['markets']} theme={w['theme_share']} {w['name'] or w['wallet'][:10]} "
                  f"{w['hours_before_news']}h before")


if __name__ == "__main__":
    main()
