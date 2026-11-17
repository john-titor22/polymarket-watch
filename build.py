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
blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
html = (ROOT / "web/template.html").read_text(encoding="utf-8").replace("__DATA__", blob)
(ROOT / "web/insider-map.html").write_text(html, encoding="utf-8")
print(f"web/insider-map.html: {len(html) / 1024:.0f} KB")
