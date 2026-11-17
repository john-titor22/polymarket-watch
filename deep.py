"""Deep funding trace (Etherscan V2, Polygon): follow the money behind each backtest wallet up to 3 hops.

For a wallet, read every stablecoin transfer INTO it (tokentx). Each sender is either:
  - a hub: contract, relayer/bundler (0x4337...), exchange-like hot wallet (huge nonce or >1000 transfers in a week),
           or an address already known as a hub from funding.py -> the trail stops there (it funds everyone)
  - personal: an ordinary wallet -> we follow ITS incoming money, but only money that arrived before it paid us
Two backtest wallets sharing a personal ancestor (within 3 hops, shared by at most 4 of our wallets) = a link.
Money sent directly from one backtest wallet to another is a link too.

Needs ETHERSCAN_API_KEY (env or .env). Writes data/funding_deep.json and adds the links to data/funding.json.
"""
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

from chain import STABLES

ROOT = Path(__file__).parent
DATA = ROOT / "data"
CACHE = DATA / "etherscan_cache.json"
MAX_DEPTH, FANOUT, MIN_USD, MAX_SHARED = 3, 4, 100, 4


def key():
    k = os.environ.get("ETHERSCAN_API_KEY")
    if not k and (ROOT / ".env").exists():
        for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
            if line.startswith("ETHERSCAN_API_KEY="):
                k = line.split("=", 1)[1].strip()
    if not k:
        raise SystemExit("ETHERSCAN_API_KEY missing")
    return k


KEY = key()
_cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
_last = [0.0]


def es(**params):
    ck = json.dumps(params, sort_keys=True)
    if ck in _cache:
        return _cache[ck]
    for attempt in range(5):
        wait = 0.25 - (time.time() - _last[0])          # stay under 5 calls/s
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        q = urllib.parse.urlencode({"chainid": 137, "apikey": KEY, **params})
        try:
            r = json.load(urllib.request.urlopen(urllib.request.Request(
                "https://api.etherscan.io/v2/api?" + q, headers={"User-Agent": "polymarket-intel"}), timeout=30))
        except Exception:
            time.sleep(1 + attempt)
            continue
        res = r.get("result")
        if r.get("status") == "1" or r.get("message", "").startswith("No transactions") or "jsonrpc" in r:
            _cache[ck] = res if isinstance(res, (list, str)) else []
            return _cache[ck]
        if "rate limit" in str(res).lower():
            time.sleep(1.5)
            continue
        _cache[ck] = []
        return []
    return []


def transfers(a):
    """Stablecoin transfers touching a (oldest 1000: funding comes before the bets)."""
    rows = es(module="account", action="tokentx", address=a, page=1, offset=1000, sort="asc")
    return [t for t in rows if isinstance(t, dict) and t["contractAddress"].lower() in STABLES]


_kind = {}


def classify(a, known_hubs):
    if a in _kind:
        return _kind[a]
    if a in known_hubs or a.startswith("0x4337"):
        k = "hub"
    else:
        code = es(module="proxy", action="eth_getCode", address=a, tag="latest")
        if isinstance(code, str) and len(code) > 2:
            k = "contract"
        else:
            n = es(module="proxy", action="eth_getTransactionCount", address=a, tag="latest")
            nonce = int(n, 16) if isinstance(n, str) and n.startswith("0x") else 0
            rows = es(module="account", action="tokentx", address=a, page=1, offset=1000, sort="desc")
            busy = len(rows) >= 1000 and int(rows[0]["timeStamp"]) - int(rows[-1]["timeStamp"]) < 7 * 86400
            k = "hub" if nonce > 2000 or busy else "personal"
    _kind[a] = k
    return k


def senders(a, before):
    """Who paid a (stablecoins), only money that arrived before `before`. -> {sender: (usd, first_ts)}."""
    agg = {}
    for t in transfers(a):
        if t["to"].lower() != a or int(t["timeStamp"]) > before:
            continue
        s = t["from"].lower()
        usd = int(t["value"]) / 10 ** int(t["tokenDecimal"] or 6)
        u, ts = agg.get(s, (0.0, 1e12))
        agg[s] = (u + usd, min(ts, int(t["timeStamp"])))
    return agg


def trace(seed, before, known_hubs, seeds):
    """BFS upstream. Returns (ancestors {addr: {depth, usd, kind, path}}, direct seed links)."""
    anc, direct = {}, set()
    frontier = [(seed, before, [seed])]
    for depth in range(1, MAX_DEPTH + 1):
        nxt = []
        for node, cut, path in frontier:
            ranked = sorted(senders(node, cut).items(), key=lambda kv: -kv[1][0])
            taken = 0
            for s, (usd, ts) in ranked:
                if usd < MIN_USD or s in path:
                    continue
                if s in seeds and s != seed:
                    direct.add(s)
                kind = classify(s, known_hubs)
                if s not in anc or anc[s]["depth"] > depth:
                    anc[s] = {"depth": depth, "usd": round(usd, 2), "kind": kind, "path": path + [s]}
                if kind == "personal" and taken < FANOUT:
                    nxt.append((s, ts, path + [s]))
                    taken += 1
        frontier = nxt
    return anc, direct


def main():
    bt = json.loads((DATA / "backtest.json").read_text(encoding="utf-8"))
    fu = json.loads((DATA / "funding.json").read_text(encoding="utf-8"))
    known_hubs = {a for a, v in fu["addresses"].items() if v["kind"] != "personal"}
    info = {}
    for c in bt["cases"]:
        for w in c["wallets"]:
            if w["wallet"] in fu["wallets"] and w["wallet"] not in info:
                info[w["wallet"]] = {"case": c["id"], "name": w["name"] or w["pseudonym"], "first_buy": w["first_buy"],
                                     "fp": w["fingerprint"]}
    seeds = set(info)
    print(f"tracing {len(seeds)} wallets, up to {MAX_DEPTH} hops", flush=True)
    res, owners = {}, defaultdict(set)
    for i, (w, m) in enumerate(info.items(), 1):
        anc, direct = trace(w, m["first_buy"], known_hubs, seeds)
        res[w] = {**m, "ancestors": anc, "direct_from_seed": sorted(direct),
                  "exits": sorted({a for a, v in anc.items() if v["kind"] != "personal"})}
        for a, v in anc.items():
            if v["kind"] == "personal":
                owners[a].add(w)
        if i % 10 == 0:
            print(f"  {i}/{len(seeds)}", flush=True)
            CACHE.write_text(json.dumps(_cache))
    CACHE.write_text(json.dumps(_cache))

    links = []
    for a, ws in owners.items():
        ws = sorted(ws - {a})
        if 2 <= len(ws) <= MAX_SHARED:
            for i in range(len(ws)):
                for j in range(i + 1, len(ws)):
                    da, db = res[ws[i]]["ancestors"][a]["depth"], res[ws[j]]["ancestors"][a]["depth"]
                    links.append({"a": ws[i], "b": ws[j], "via": a, "depth": max(da, db),
                                  "path_a": res[ws[i]]["ancestors"][a]["path"], "path_b": res[ws[j]]["ancestors"][a]["path"]})
    for w, v in res.items():
        for s in v["direct_from_seed"]:
            links.append({"a": s, "b": w, "via": s, "depth": 0, "path_a": [s], "path_b": [w, s]})
    # keep the shallowest link per pair
    best = {}
    for l in links:
        p = tuple(sorted((l["a"], l["b"])))
        if p not in best or l["depth"] < best[p]["depth"]:
            best[p] = l
    links = sorted(best.values(), key=lambda l: l["depth"])
    cross = [l for l in links if res[l["a"]]["case"].replace("ctrl-", "") != res[l["b"]]["case"].replace("ctrl-", "")]
    out = {"generated": int(time.time()), "max_depth": MAX_DEPTH, "wallets": res, "links": links,
           "note": f"Etherscan tokentx, up to {MAX_DEPTH} hops upstream, only money received before each hop paid "
                   f"the next. Trails stop at hubs (contracts, relayers, exchange-like wallets). A link = a personal "
                   f"wallet upstream of 2-{MAX_SHARED} of our wallets, or a direct transfer between them."}
    (DATA / "funding_deep.json").write_text(json.dumps(out), encoding="utf-8")

    # merge into funding.json so the map and globe pick them up
    fu["links"] = [l for l in fu["links"] if "depth" not in l] + [
        {"a": l["a"], "b": l["b"], "via": l["via"], "depth": l["depth"]} for l in links]
    seen, merged = set(), []
    for l in fu["links"]:
        p = tuple(sorted((l["a"], l["b"])))
        if p not in seen:
            seen.add(p)
            merged.append(l)
    fu["links"] = merged
    fu["note"] = fu["note"].split(" Deep:")[0] + " Deep: " + out["note"]
    (DATA / "funding.json").write_text(json.dumps(fu), encoding="utf-8")

    hit = sum(1 for v in res.values() if any(x["kind"] == "personal" for x in v["ancestors"].values()))
    print(f"\n{len(res)} wallets, {hit} with a personal funder upstream; {len(links)} links "
          f"({len(cross)} across different events)")
    for l in links[:40]:
        A, B = res[l["a"]], res[l["b"]]
        print(f"  d{l['depth']} {A['name'][:18]:18} ({A['case']}, fp {A['fp']}) <-> {B['name'][:18]:18} "
              f"({B['case']}, fp {B['fp']}) via {l['via'][:12]}")


if __name__ == "__main__":
    main()
