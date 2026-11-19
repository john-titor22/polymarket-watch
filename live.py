"""Live watchlist: open world-event markets right now, placed on the map, with the wallets buying their long shots
scored by fingerprint v2 (the one that caught the Maduro wallet). Writes data/live.json. Observe only.

    python live.py          # one refresh
"""
import json
import math
import os
import re
import time
from collections import defaultdict
from pathlib import Path

import geo
from scan import D, G, get

OUT = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
TAGS = ["geopolitics", "world", "middle-east", "military", "ukraine", "russia", "venezuela", "iran", "israel",
        "china", "foreign-policy", "global-elections"]
LONGSHOT = 0.25          # an outcome priced at or under 25 cents
MIN_BET = 500            # wallets with >= $500 of long-shot buys on a market in the last 48h get profiled
MAX_WALLETS = 160        # per refresh (profiles are cached)
CACHE = OUT / "wallet_cache.json"
CACHE_TTL = 6 * 3600


def universe():
    events = {}
    for tag in TAGS:
        try:
            for e in get(G, "/events", tag_slug=tag, closed="false", limit=50, order="volume24hr", ascending="false"):
                events[e["id"]] = e
        except Exception as ex:
            print("tag", tag, "failed:", ex)
        time.sleep(0.1)
    markets = {}
    for e in events.values():
        for m in e.get("markets") or []:
            if m.get("closed") or not m.get("active") or not m.get("conditionId"):
                continue
            try:
                outs = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
                prices = [float(p) for p in (json.loads(m["outcomePrices"]) if isinstance(m["outcomePrices"], str) else m["outcomePrices"])]
            except Exception:
                continue
            if not prices or max(prices) >= 0.995:      # already decided
                continue
            loc = geo.locate(m.get("question"), e.get("title")) or geo.locate((e.get("description") or "")[:400])
            markets[m["conditionId"]] = {
                "cond": m["conditionId"], "question": m["question"], "event": e["title"], "event_slug": e["slug"],
                "outcomes": outs, "prices": prices, "end": (m.get("endDate") or "")[:10],
                "volume24": round(float(m.get("volume24hr") or 0)), "event_volume24": round(float(e.get("volume24hr") or 0)),
                "liquidity": round(float(m.get("liquidityNum") or m.get("liquidity") or 0)),
                "change24": float(m["oneDayPriceChange"]) if m.get("oneDayPriceChange") is not None else None,
                "token": _first_token(m),
                **(loc or {"place": None, "lat": None, "lon": None}),
            }
    return markets


def _first_token(m):
    """The CLOB id of the first outcome (Yes): its price history is what the story timeline shows."""
    try:
        t = json.loads(m["clobTokenIds"]) if isinstance(m.get("clobTokenIds"), str) else m.get("clobTokenIds")
        return str(t[0]) if t else None
    except Exception:
        return None


def recent_trades(conds, since):
    out = []
    conds = list(conds)
    for i in range(0, len(conds), 20):
        cur, pages = None, 0
        while pages < 6:
            q = dict(condition=",".join(conds[i:i + 20]), limit=1000, filter_type="CASH", filter_amount=200)
            if cur:
                q["cursor"] = cur
            try:
                r = get(D, "/trades", **q)
            except Exception as ex:
                print("trades failed:", ex)
                break
            out += [t for t in r["data"] if t["timestamp"] >= since]
            pages += 1
            cur = r["pagination"].get("next_cursor")
            if not cur or not r["data"] or r["data"][-1]["timestamp"] < since:
                break
        time.sleep(0.1)
    return out


def load_cache():
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def profile(w, cache):
    c = cache.get(w)
    if c and time.time() - c["at"] < CACHE_TTL:
        return c
    stats = get(D, "/user-stats", user=w).get("data") or {}
    acts, cur = [], None
    for _ in range(2):
        q = dict(user=w, limit=500, sort_by="TIMESTAMP", sort_direction="ASC", type="TRADE")
        if cur:
            q["cursor"] = cur
        r = get(D, "/activity", **q)
        acts += r["data"]
        cur = r["pagination"].get("next_cursor")
        if not cur:
            break
    mk = {}
    for a in acts:
        k = a.get("condition_id")
        if k and k not in mk:
            mk[k] = {"title": a.get("title", ""), "first": a["timestamp"]}
    c = {"at": time.time(), "join": stats.get("join_date") or (acts[0]["timestamp"] if acts else None),
         "n_markets": stats.get("trades") or len(mk), "markets": mk,
         "pnl": ((stats.get("all_time_pnl") or {}).get("realized_market_pnl"))}
    cache[w] = c
    return c


def fingerprint(spent, avg_px, buys, age_days, theme_share, warmup):
    return {
        "fresh": 30 if age_days is not None and age_days < 2 else 25 if age_days is not None and age_days < 7 else 0,
        "conviction": 25 if spent >= 10000 else 12 if spent >= 5000 else 0,
        "single_theme": 15 if theme_share >= 0.8 else 7 if theme_share >= 0.5 else 0,
        "long_shot": 10 if avg_px <= 0.25 else 5 if avg_px <= 0.4 else 0,
        "split_buys": 10 if buys >= 3 else 0,
        "warm_up": 10 if warmup else 0,
    }


def refresh():
    t0 = time.time()
    now = int(time.time())
    markets = universe()
    print(f"{len(markets)} open markets ({sum(1 for m in markets.values() if m['lat'] is not None)} placed on the map)", flush=True)
    trades = recent_trades(markets.keys(), now - 2 * 86400)
    print(f"{len(trades)} trades >= $200 in the last 48h", flush=True)

    per = defaultdict(lambda: defaultdict(list))     # cond -> wallet -> long-shot buys
    flow = defaultdict(lambda: {"usd24": 0.0, "usd6": 0.0, "ls24": 0.0, "ls6": 0.0, "n": 0})
    for t in trades:
        m = markets.get(t["condition_id"])
        if not m:
            continue
        usd = t["size"] * t["price"]
        f = flow[t["condition_id"]]
        day = t["timestamp"] >= now - 86400
        if day:
            f["usd24"] += usd
            f["n"] += 1
        recent = t["timestamp"] >= now - 6 * 3600
        if recent:
            f["usd6"] += usd
        if t["side"] == "BUY" and t["price"] <= LONGSHOT + 0.05:
            if day:
                f["ls24"] += usd
            if recent:
                f["ls6"] += usd
            per[t["condition_id"]][t["proxy_wallet"]].append(t)

    cands = []
    for cond, ws in per.items():
        for w, ts in ws.items():
            spent = sum(t["size"] * t["price"] for t in ts)
            if spent >= MIN_BET:
                cands.append((spent, cond, w))
    cands.sort(reverse=True)
    cands = cands[:MAX_WALLETS]
    print(f"profiling {len(cands)} long-shot buyers", flush=True)

    cache = load_cache()
    flagged = defaultdict(list)
    for spent, cond, w in cands:
        try:
            p = profile(w, cache)
        except Exception as ex:
            print("profile failed", w[:10], ex)
            continue
        ts = sorted(per[cond][w], key=lambda t: t["timestamp"])
        m = markets[cond]
        shares = sum(t["size"] for t in ts)
        avg = spent / shares if shares else 1
        age = (ts[0]["timestamp"] - p["join"]) / 86400 if p["join"] else None
        rx = geo.theme_regex(m["place"]) if m["place"] else None
        mk = p["markets"]
        themed = [k for k, v in mk.items() if rx and re.search(rx, v["title"], re.I)] if rx else []
        share = len(themed) / len(mk) if mk else 0
        warm = [k for k in themed if k != cond and mk[k]["first"] < ts[0]["timestamp"]]
        fp = fingerprint(spent, avg, len(ts), age, share, warm)
        score = sum(fp.values())
        name = ts[0].get("name") or ""
        flagged[cond].append({
            "wallet": w, "name": "" if name.startswith("0x") else name, "pseudonym": ts[0].get("pseudonym", ""),
            "spent": round(spent, 2), "avg_price": round(avg, 4), "buys": len(ts), "outcome": ts[0]["outcome"],
            "age_days": None if age is None else round(age, 2), "markets": p["n_markets"], "theme_share": round(share, 2),
            "warmup": len(warm), "fingerprint": score, "fp_parts": fp, "last": ts[-1]["timestamp"],
            "payout_if_right": round(shares, 2)})
    CACHE.write_text(json.dumps(cache), encoding="utf-8")

    out = []
    for cond, m in markets.items():
        f = flow.get(cond, {"usd24": 0, "usd6": 0, "ls24": 0, "ls6": 0, "n": 0})
        ws = sorted(flagged.get(cond, []), key=lambda x: -x["fingerprint"])
        top = ws[0]["fingerprint"] if ws else 0
        n_alert = sum(1 for x in ws if x["fingerprint"] >= 70)
        # surge: share of the day's long-shot money that came in the last 6 hours (0.25 = steady pace)
        surge = round(f["ls6"] / f["ls24"], 2) if f["ls24"] >= 2000 else None
        heat = top + 6 * n_alert + (8 if surge and surge >= 0.6 else 0) + min(15, 3 * math.log10(1 + f["ls24"]))
        ls = [(o, p) for o, p in zip(m["outcomes"], m["prices"]) if 0.01 <= p <= LONGSHOT]
        out.append({**m, "trades24": f["n"], "usd24": round(f["usd24"]), "longshot_usd24": round(f["ls24"]),
                    "longshot_usd6": round(f["ls6"]), "surge": surge, "longshots": ls,
                    "wallets": ws[:12], "top_fp": top, "alerts": n_alert, "heat": round(heat, 1)})
    out.sort(key=lambda m: -m["heat"])
    data = {"generated": now, "took_s": round(time.time() - t0), "markets": out,
            "params": {"longshot": LONGSHOT, "min_bet": MIN_BET, "alert": 70, "tags": TAGS}}
    (OUT / "live.json").write_text(json.dumps(data), encoding="utf-8")
    print(f"done in {data['took_s']}s: {sum(m['alerts'] for m in out)} wallet alerts on "
          f"{sum(1 for m in out if m['alerts'])} markets", flush=True)
    for m in out[:10]:
        print(f"  heat {m['heat']:5.1f} | {m['place'] or '?':16} | {m['question'][:60]} | top {m['top_fp']} | "
              f"long-shot ${m['longshot_usd24']:,} (6h {m['longshot_usd6']:,})")
    return data


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    refresh()
