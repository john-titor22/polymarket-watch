"""Funding trace for the backtest wallets: who paid for them, how soon before the bet, and which wallets share a funder.

Reads each wallet's DEPOSIT transactions (Data API v2) and decodes them on Polygon (public RPC, receipts only):
  - direct funder:  the address that sent stablecoins into the wallet in that deposit
  - submitter:      the account that sent the transaction (a person's own wallet, or a relayer/bundler)
  - upstream:       addresses that sent stablecoins to the direct funder inside the same transaction
Addresses seen funding many unrelated wallets are hubs (Polymarket's deposit system, exchanges, relayers) and
don't link wallets; a funder shared by only a few of our wallets does. Writes data/funding.json.
"""
import json
import time
from collections import defaultdict
from pathlib import Path

import chain
from scan import D, get

OUT = Path(__file__).parent / "data"
_code = {}


def is_contract(a):
    if a not in _code:
        try:
            _code[a] = len(chain.rpc("eth_getCode", [a, "latest"])) > 2
        except Exception:
            _code[a] = None
    return _code[a]


def deposits(w, limit=12):
    r = get(D, "/activity", user=w, limit=200, sort_by="TIMESTAMP", sort_direction="ASC",
            exclude_deposits_withdrawals="false", type="DEPOSIT")
    return [a for a in r["data"] if a["type"] == "DEPOSIT"][:limit]


def trace_wallet(w):
    out = []
    for dep in deposits(w):
        try:
            rc = chain.rpc("eth_getTransactionReceipt", [dep["transaction_hash"]])
        except Exception as e:
            out.append({"ts": dep["timestamp"], "usd": dep["usdc_size"], "tx": dep["transaction_hash"], "error": str(e)[:80]})
            continue
        tr = chain.stable_transfers(rc)
        into = [t for t in tr if t["to"].lower() == w.lower()]
        direct = sorted({t["from"].lower() for t in into})
        upstream = sorted({t["from"].lower() for t in tr if t["to"].lower() in direct and t["from"].lower() != w.lower()})
        out.append({"ts": dep["timestamp"], "usd": round(dep["usdc_size"], 2), "tx": dep["transaction_hash"],
                    "submitter": rc["from"].lower(), "direct": direct, "upstream": upstream[:6],
                    "tokens": sorted({t["token"] for t in into})})
        time.sleep(0.1)
    return out


def classify(a):
    """personal | contract | hub. Only a personal wallet (plain address, modest history) funding two of our
    wallets suggests the same owner; relayers (0x4337... bundlers), routers and exchange hot wallets don't."""
    contract = is_contract(a)
    try:
        nonce = int(chain.rpc("eth_getTransactionCount", [a, "latest"]), 16)
    except Exception:
        nonce = None
    if contract:
        kind = "contract"
    elif a.startswith("0x4337") or (nonce is not None and nonce > 2000):
        kind = "hub"
    else:
        kind = "personal"
    return {"kind": kind, "nonce": nonce, "contract": contract}


def main():
    bt = json.loads((OUT / "backtest.json").read_text(encoding="utf-8"))
    cache = OUT / "funding.json"
    old = json.loads(cache.read_text(encoding="utf-8"))["wallets"] if cache.exists() else {}
    res, seen_by = {}, defaultdict(set)     # address -> wallets it funded (direct/submitter/upstream)
    for c in bt["cases"]:
        picks = sorted(c["wallets"], key=lambda w: -w["fingerprint"])[:15]
        print(f"[{c['id']}] tracing {len(picks)} wallets", flush=True)
        for w in picks:
            if w["wallet"] in res:
                continue
            deps = old[w["wallet"]]["deposits"] if w["wallet"] in old else trace_wallet(w["wallet"])
            first_bet = w["first_buy"]
            before = [d for d in deps if d["ts"] <= first_bet]
            res[w["wallet"]] = {
                "deposits": deps,
                "first_deposit": deps[0]["ts"] if deps else None,
                # how long the account had money before its first bet on this market (minutes = "funded to bet")
                "hours_first_deposit_to_bet": round((first_bet - deps[0]["ts"]) / 3600, 1) if before else None,
                "funded_before_bet": round(sum(d["usd"] for d in before), 2),
            }
            for d in deps:
                for role in ("direct", "upstream"):
                    for a in d.get(role, []):
                        seen_by[a].add(w["wallet"])
                if d.get("submitter"):
                    seen_by[d["submitter"]].add(w["wallet"])

    # how widely does each address fund? (hubs fund lots of unrelated people)
    addrs, links = {}, []
    for a, ws in seen_by.items():
        if len(ws) < 2:
            continue
        info = {"wallets": sorted(ws), **classify(a)}
        if len(ws) >= 5:
            info["kind"] = "hub"          # funds many of our unrelated wallets
        addrs[a] = info
        if info["kind"] == "personal":
            for i in range(len(ws := info["wallets"])):
                for j in range(i + 1, len(ws)):
                    links.append({"a": ws[i], "b": ws[j], "via": a})
        time.sleep(0.05)
    data = {"generated": int(time.time()), "wallets": res, "addresses": addrs, "links": links,
            "note": "One hop, from deposit receipts (public RPC limits log search to 50 blocks). Only personal "
                    "wallets link; relayers (0x4337... bundlers), contracts and busy hot wallets are hubs."}
    (OUT / "funding.json").write_text(json.dumps(data), encoding="utf-8")
    kinds = defaultdict(int)
    for v in addrs.values():
        kinds[v["kind"]] += 1
    print(f"\n{len(res)} wallets traced, {sum(len(v['deposits']) for v in res.values())} deposits decoded")
    print(f"shared addresses by kind: {dict(kinds)}, same-owner links: {len(links)}")
    for l in links:
        print("  link", l["a"][:10], "<->", l["b"][:10], "via personal wallet", l["via"], "nonce", addrs[l["via"]]["nonce"])
    fast = sorted((v["hours_first_deposit_to_bet"], k) for k, v in res.items() if v["hours_first_deposit_to_bet"] is not None)[:10]
    print("first money in -> first bet (hours):", [(k[:10], h) for h, k in fast])


if __name__ == "__main__":
    main()
