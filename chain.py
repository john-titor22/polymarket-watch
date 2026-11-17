"""Tiny Polygon JSON-RPC client over free public nodes (rotates on errors / rate limits)."""
import json
import time
import urllib.request

RPCS = ["https://polygon-bor-rpc.publicnode.com", "https://polygon.drpc.org", "https://1rpc.io/matic",
        "https://polygon-rpc.com", "https://polygon.llamarpc.com", "https://rpc.ankr.com/polygon"]
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
STABLES = {"0x2791bca1f2de4661ed88a30c99a7a9449aa84174": "USDC.e", "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": "USDC",
           "0xc2132d05d31c914a87c6611c10748aeb04b58e8f": "USDT", "0xc011a7e12a19f7b1f670d46f03b03f3342e82dfb": "pUSD"}
_good = list(RPCS)


def rpc(method, params, tries=8):
    last = None
    for i in range(tries):
        url = _good[i % len(_good)]
        try:
            req = urllib.request.Request(url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
            r = json.load(urllib.request.urlopen(req, timeout=25))
            if "error" in r:
                last = r["error"]
                if "range" in str(r["error"]).lower() or "limit" in str(r["error"]).lower():
                    raise ValueError(str(r["error"]))
                continue
            if i % len(_good):   # move the node that worked to the front
                _good.insert(0, _good.pop(i % len(_good)))
            return r["result"]
        except ValueError:
            raise
        except Exception as e:
            last = e
            time.sleep(0.4)
    raise RuntimeError(f"{method} failed: {last}")


def addr(topic):
    return "0x" + topic[-40:]


def stable_transfers(receipt):
    out = []
    for lg in receipt["logs"]:
        t = lg["address"].lower()
        if t in STABLES and lg["topics"][0] == TRANSFER and len(lg["topics"]) == 3:
            out.append({"token": STABLES[t], "from": addr(lg["topics"][1]), "to": addr(lg["topics"][2]),
                        "amount": int(lg["data"], 16) / 1e6})
    return out
