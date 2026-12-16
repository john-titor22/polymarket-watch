"""Polymarket Watch: local server for the live 3D globe.

    python serve.py            -> http://127.0.0.1:7790

- every 10 min: live.refresh() (open world-event markets, scored long-shot buyers) -> /api/live
- every 15 s:   newest trades >= $500 across Polymarket, kept when they hit a market on the map -> /api/pulses
- /api/brief:   morning brief (top 3 hot markets, wallets on watch, alerts 24h) for Hamid
- /api/paper:   paper-trading log (price at alert vs later)
- /api/scorecard + /record: every alert and what a $100 paper bet on it is worth now (sent vs muted)
- /api/cases:   the backtest cases + funding links, pinned on the globe as reference
Local only (127.0.0.1), read-only, public data.
"""
import json
import os
import re
import threading
import time
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import alerts
import storylines
import live
from scan import D, get

ROOT = Path(__file__).parent
DATA = ROOT / "data"                                        # backtest + funding (shipped with the code)
RUNTIME = Path(os.environ.get("DATA_DIR", ROOT / "data"))   # live.json, wallet cache
PORT = int(os.environ.get("PORT", 7790))
HOST = os.environ.get("HOST", "127.0.0.1")
STATE = {"live": None, "pulses": deque(maxlen=400), "seen": deque(maxlen=4000), "status": "starting"}
LOCK = threading.Lock()
PLACES = {"maduro": ("Venezuela", 10.5, -66.9), "iran": ("Iran", 35.7, 51.4), "nobel": ("Norway", 59.9, 10.75),
          "ctrl-maduro": ("Venezuela", 10.5, -66.9), "ctrl-iran": ("Iran", 35.7, 51.4)}


def load_live():
    try:
        return json.loads((RUNTIME / "live.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def refresher():
    while True:
        try:
            STATE["status"] = "refreshing watchlist"
            data = live.refresh()
            try:
                alerts.process(data)
            except Exception as e:
                print("alerts failed:", e, flush=True)
            try:
                storylines.tick_async(data, alerts._load(alerts.PAPER_F, []))
            except Exception as e:
                print("storylines failed:", e, flush=True)
            with LOCK:
                STATE["live"] = data
            STATE["status"] = "ok"
        except Exception as e:
            STATE["status"] = f"refresh failed: {e}"
        time.sleep(600)


def pulser():
    while True:
        try:
            d = STATE["live"]
            if d:
                where = {m["cond"]: m for m in d["markets"] if m["lat"] is not None}
                fp = {w["wallet"]: w["fingerprint"] for m in d["markets"] for w in m["wallets"]}
                r = get(D, "/trades", limit=500, filter_type="CASH", filter_amount=500)
                for t in reversed(r["data"]):
                    key = t.get("transaction_hash", "") + t["proxy_wallet"] + str(t["timestamp"])
                    m = where.get(t["condition_id"])
                    if not m or key in STATE["seen"]:
                        continue
                    STATE["seen"].append(key)
                    name = t.get("name") or ""
                    with LOCK:
                        STATE["pulses"].append({
                            "ts": t["timestamp"], "cond": t["condition_id"], "lat": m["lat"], "lon": m["lon"],
                            "place": m["place"], "question": m["question"], "side": t["side"], "outcome": t["outcome"],
                            "price": t["price"], "usd": round(t["size"] * t["price"], 2), "wallet": t["proxy_wallet"],
                            "name": "" if name.startswith("0x") else name, "fp": fp.get(t["proxy_wallet"])})
        except Exception as e:
            STATE["status"] = f"pulse error: {e}"
        time.sleep(15)


def cases():
    try:
        bt = json.loads((DATA / "backtest.json").read_text(encoding="utf-8"))
    except Exception:
        return {"cases": [], "links": []}
    try:
        fu = json.loads((DATA / "funding.json").read_text(encoding="utf-8"))
    except Exception:
        fu = {"links": []}
    home = {}
    out = []
    for c in bt["cases"]:
        place, lat, lon = PLACES.get(c["id"], ("?", 0, 0))
        top = [w for w in c["wallets"] if w["fp_alert"]]
        for w in c["wallets"]:
            home.setdefault(w["wallet"], (lat, lon, c["title"], w["name"] or w["pseudonym"]))
        out.append({"id": c["id"], "title": c["title"], "control": c["control"], "status": c["status"], "place": place,
                    "lat": lat, "lon": lon, "news_ts": c["news_ts"], "flagged": len(top), "market": c["market"]["question"],
                    "won": round(sum(w["profit_if_held"] for w in top))})
    links, clusters = [], []
    for l in fu["links"]:
        if l["a"] not in home or l["b"] not in home:
            continue
        a, b = home[l["a"]], home[l["b"]]
        item = {"from": [a[0], a[1]], "to": [b[0], b[1]], "a": a[3], "b": b[3], "a_case": a[2], "b_case": b[2],
                "via": l["via"], "hops": l.get("depth", 1), "weak": bool(l.get("weak")), "why": l.get("why", "")}
        (links if a[:2] != b[:2] else clusters).append(item)
    return {"cases": [c for c in out if not c["control"]], "links": links, "clusters": clusters}


class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "web"), **kw)

    def log_message(self, *a):
        pass

    def _json(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            self.path = "/globe.html"
            return super().do_GET()
        if u.path == "/api/live":
            with LOCK:
                return self._json({"status": STATE["status"], **(STATE["live"] or {"markets": [], "generated": 0})})
        if u.path == "/api/pulses":
            since = int(parse_qs(u.query).get("since", ["0"])[0])
            with LOCK:
                return self._json([p for p in STATE["pulses"] if p["ts"] > since])
        if u.path.startswith("/stories/"):
            name = u.path[len("/stories/"):]
            f = RUNTIME / "stories" / name
            if not re.fullmatch(r"[\w.-]+\.html", name) or ".embed." in name or not f.is_file():
                self.send_error(404)
                return
            b = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == "/api/brief":
            with LOCK:
                return self._json(alerts.brief(STATE["live"] or {"markets": []}))
        if u.path == "/api/storylines":
            return self._json(storylines.public())
        if u.path == "/api/paper":
            p = alerts._load(alerts.PAPER_F, [])
            return self._json({"stats": alerts.paper_stats(p), "log": p[-200:]})
        if u.path == "/api/scorecard":
            return self._json(alerts.scorecard(alerts._load(alerts.PAPER_F, [])))
        if u.path == "/record":
            self.path = "/record.html"
            return super().do_GET()
        if u.path == "/api/cases":
            return self._json(cases())
        return super().do_GET()


if __name__ == "__main__":
    RUNTIME.mkdir(parents=True, exist_ok=True)
    STATE["live"] = load_live()
    threading.Thread(target=refresher, daemon=True).start()
    threading.Thread(target=pulser, daemon=True).start()
    alerts.start_feedback()                      # Telegram 👍/👎/✗ taps and replies -> runtime/feedback.json
    import health
    health.start()                               # watchdog: messages the boss if a part stops
    print(f"Polymarket Watch on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
