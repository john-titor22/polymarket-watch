"""Embeds data/backtest.json into web/template.html -> web/insider-map.html (one self-contained page)."""
import json
from pathlib import Path

ROOT = Path(__file__).parent
data = json.loads((ROOT / "data/backtest.json").read_text(encoding="utf-8"))
for c in data["cases"]:
    c["price"] = [[t, p] for t, p in c["price"]]
    for w in c["wallets"]:
        for t in w["trades"]:
            t.pop("tx", None)
# funding trail (funding.py), merged into each wallet
try:
    fu = json.loads((ROOT / "data/funding.json").read_text(encoding="utf-8"))
except FileNotFoundError:
    fu = {"wallets": {}, "addresses": {}, "links": []}
for c in data["cases"]:
    for w in c["wallets"]:
        f = fu["wallets"].get(w["wallet"])
        if not f:
            continue
        funders = {}
        for d in f["deposits"]:
            for a in d.get("direct", []) + ([d["submitter"]] if d.get("submitter") else []):
                info = fu["addresses"].get(a)
                if info:
                    funders[a] = {"kind": info["kind"], "shared_with": len(info["wallets"]) - 1}
        w["funding"] = {"deposits": len(f["deposits"]), "first_deposit": f["first_deposit"],
                        "hours_first_money_to_bet": f["hours_first_deposit_to_bet"], "funded_before_bet": f["funded_before_bet"],
                        "shared": funders,
                        "same_owner": [l["b"] if l["a"] == w["wallet"] else l["a"] for l in fu["links"]
                                       if w["wallet"] in (l["a"], l["b"]) and not l.get("weak")]}
data["funding_note"] = fu.get("note", "")
blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
html = (ROOT / "web/template.html").read_text(encoding="utf-8").replace("__DATA__", blob)
(ROOT / "web/insider-map.html").write_text(html, encoding="utf-8")
print(f"web/insider-map.html: {len(html) / 1024:.0f} KB")
