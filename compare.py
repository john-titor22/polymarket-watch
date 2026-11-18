"""Side-by-side test of two local models on the exact jobs they do in production (same inputs for both).

    python compare.py qwen2.5:7b-instruct qwen3:8b   -> data/compare.json (+ printed summary)
Jobs: (A) name a storyline + search terms, (B) pick the headline that moves a storyline, (C) brief headline/summary.
"""
import json
import os
import sys
import time
from pathlib import Path

import brief
import story
import storylines as sl

RUNTIME = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))


def timed(fn):
    t = time.time()
    try:
        out = fn()
    except Exception as e:
        out = {"error": str(e)[:200]}
    return out, round(time.time() - t, 1)


def main(models):
    data = json.loads((RUNTIME / "live.json").read_text(encoding="utf-8"))
    st = sl.load()
    sl.PLACES.update(m.get("place") for m in data["markets"] if m.get("place"))
    events = sl.hot_events(data, [])
    picked, places = [], {}
    for e in events:                                   # 4 events, varied countries
        if places.get(e["place"], 0) >= 1:
            continue
        places[e["place"]] = 1
        picked.append(e)
        if len(picked) == 4:
            break
    # B inputs: real candidate headlines for 3 open storylines, fetched once
    lines = [l for l in st["lines"].values() if l["status"] == "open"][:3]
    cands = {}
    now = int(time.time())
    for l in lines:
        heads = []
        for q in l["queries"][:2]:
            heads += story.google_news(q, now - 2 * 86400, now)
        seen, c = set(), []
        for h in sorted(heads, key=lambda h: -h["ts"]):
            k = sl.norm(h["title"])
            if k not in seen and sl.fit(h["title"], l) >= 1:
                seen.add(k)
                c.append(h)
        cands[l["id"]] = c[:5]
    maduro = json.loads((RUNTIME / "stories" / "maduro.json").read_text(encoding="utf-8"))["story"]
    bs, v = brief.beats(maduro), brief.verdict(maduro)
    for b in bs:
        b["text"] = b["draft"]
    res = {"models": models, "naming": [], "picking": [], "brief": []}
    for model in models:
        for e in picked:
            top = max(e["markets"], key=lambda m: m["heat"])
            out, sec = timed(lambda: sl.llm(
                f"A prediction market event: \"{e['title']}\". Main market: \"{top['question']}\".\n"
                "Give a short name for the news storyline behind it (2-5 words), and 3-6 specific search terms "
                "(people, organisations, places more specific than the country, key words) that headlines about "
                "this storyline would contain.",
                {"name": {"type": "string"}, "terms": {"type": "array", "items": {"type": "string"}}}, model))
            terms = out.get("terms") or []
            clean = sl.clean_terms(terms, sl.PLACES | {e.get("place")})
            res["naming"].append({"model": model, "event": e["title"], "name": out.get("name"), "terms": terms,
                                  "kept_after_cleaning": clean, "seconds": sec})
        for l in lines:
            c = cands[l["id"]]
            if not c:
                continue
            hist = "\n".join(f"- {ch['headline']}" for ch in l["chapters"][-3:]) or "(none)"
            listing = "\n".join(f"{i}. {h['title']} ({h['source']})" for i, h in enumerate(c, 1))
            out, sec = timed(lambda: sl.llm(
                f"STORYLINE: {l['name']} (market: {l['markets'][0]['question']})\nSO FAR:\n{hist}\n\nNEW HEADLINES:\n{listing}\n\n"
                "Pick the ONE headline that is a real new development in this storyline (not a repeat, not an "
                "opinion piece, not a different topic), or 0 if none is. Then say in one short sentence how it "
                "follows from what happened so far. Use only what the headlines say.",
                {"pick": {"type": "integer"}, "connects": {"type": "string"}}, model))
            p = out.get("pick")
            res["picking"].append({"model": model, "storyline": l["name"], "candidates": [h["title"] for h in c],
                                   "pick": p, "picked": c[p - 1]["title"] if isinstance(p, int) and 1 <= p <= len(c) else None,
                                   "connects": out.get("connects"), "seconds": sec})
        raw, sec = timed(lambda: brief.run_local(brief.prompt(maduro, bs, v), len(bs), model))
        try:
            out = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            out = {"raw": raw}
        every = brief._ok_set(" ".join(b["draft"] for b in bs) + " " + v["why"] + " " + maduro["question"])
        txt = f"{out.get('title', '')} {out.get('summary', '')}"
        res["brief"].append({"model": model, "title": out.get("title"), "summary": out.get("summary"),
                             "bad_numbers": brief.bad_numbers(txt, every), "seconds": sec})
        print(f"{model}: done", flush=True)
    (RUNTIME / "compare.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ("naming", "picking", "brief"):
        print(f"\n=== {k}")
        for r in res[k]:
            print(json.dumps(r, ensure_ascii=False)[:700])


if __name__ == "__main__":
    main(sys.argv[1:] or ["qwen2.5:7b-instruct", "qwen3:8b"])
