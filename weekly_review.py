"""Weekly deep review of the Telegram feed, by Claude on the PC (scheduled task "PolyWatch weekly review").

1. review.py --days 7 pulls what was sent, the reader's taps and replies, the storylines and the daily evolution log
2. Claude reads all of it and returns JSON: new tuning (filters, sources, per-storyline terms/queries/notes,
   pickiness), up to 3 new writing rules, findings, and a short note for the reader
3. code checks every value (keys, sizes, regexes, ranges, storyline ids) and drops what doesn't pass
4. tuning.json + writer_rules_extra.md go to the server runtime (read live, no redeploy); the note goes to Telegram

    python weekly_review.py            # full run
    python weekly_review.py --dry      # ask Claude and validate, but don't ship or send
Writes data/review/weekly-YYYY-MM-DD.md (findings, what changed, rejected items).
"""
import html
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "review"
CLAUDE = str(Path.home() / ".local" / "bin" / "claude.exe")
REMOTE_DIR = "/opt/polymarket-intel/runtime/"
LINE_KEYS = {"add_terms", "drop_terms", "add_queries", "editor_note", "min_impact", "post_impact"}
LIST_KEYS = {"extra_soft": 30, "theatres": 40, "tier1": 60, "tier2": 80, "blocked_sources": 60}

STYLE = """What the boss wants from the feed (his words, 2026-11-19): "our main source of intel around the world";
posts "easy to read, not AI looking and user friendly to interact with"; French-targeted stories in French, the rest
in English; the news search must keep evolving, not stay stuck with the same search process. Accuracy first:
wrong-topic or repeated chapters are the worst failure, then AI-sounding text, then missed developments.
Note: sent-message logging, taps, impact scores and leads started on 2026-11-19 (feed v3); chapters before that
have none of them. That is not a bug."""


def load(f, d):
    try:
        return json.loads((OUT / f).read_text(encoding="utf-8"))
    except Exception:
        return d


def ask_claude(prompt):
    r = subprocess.run([CLAUDE, "-p", "--output-format", "text"], input=prompt, capture_output=True, text=True,
                       encoding="utf-8", timeout=1800)
    raw = r.stdout
    return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])


def validate(out, cur, line_ids):
    """Keep only well-formed, bounded changes. Returns (tuning, rules, rejected)."""
    rej = []
    tu = {k: v for k, v in cur.items()}
    new = out.get("tuning") or {}
    for k, cap in LIST_KEYS.items():
        if k not in new:
            continue
        v = new[k]
        if not isinstance(v, list) or not all(isinstance(x, str) and 0 < len(x) <= 160 for x in v):
            rej.append(f"{k}: not a list of short strings")
            continue
        if k == "extra_soft":
            ok = []
            for x in v:
                try:
                    re.compile(x)
                    if re.search(x, "Netanyahu wins Knesset vote", re.I) or re.search(x, "Iran closes airspace", re.I):
                        rej.append(f"extra_soft '{x}': would drop hard news")
                    else:
                        ok.append(x)
                except re.error:
                    rej.append(f"extra_soft '{x}': bad regex")
            v = ok
        tu[k] = list(dict.fromkeys(v))[:cap]
    lines = dict(tu.get("lines", {}))
    for lid, o in (new.get("lines") or {}).items():
        if lid not in line_ids:
            rej.append(f"lines.{lid}: unknown storyline")
            continue
        if not isinstance(o, dict):
            continue
        clean = {}
        for k, v in o.items():
            if k not in LINE_KEYS:
                rej.append(f"lines.{lid}.{k}: unknown key")
            elif k in ("add_terms", "drop_terms", "add_queries"):
                if isinstance(v, list) and all(isinstance(x, str) and 2 < len(x) <= 60 for x in v):
                    clean[k] = v[:6]
                else:
                    rej.append(f"lines.{lid}.{k}: bad list")
            elif k == "editor_note":
                if isinstance(v, str) and len(v) <= 300:
                    clean[k] = v
                else:
                    rej.append(f"lines.{lid}.editor_note: too long")
            elif k in ("min_impact", "post_impact"):
                lo, hi = (2, 5) if k == "min_impact" else (3, 5)
                if isinstance(v, int) and lo <= v <= hi:
                    clean[k] = v
                else:
                    rej.append(f"lines.{lid}.{k}: out of range")
        lines[lid] = clean
    tu["lines"] = lines
    if isinstance(new.get("style_notes"), str) and len(new["style_notes"]) <= 600:
        tu["style_notes"] = new["style_notes"]
    rules = [r.strip() for r in (out.get("writer_rules_append") or []) if isinstance(r, str) and 10 < len(r) <= 300][:3]
    return tu, rules, rej


def diff(a, b, path=""):
    out = []
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            if isinstance(a.get(k), dict) and isinstance(b.get(k), dict):
                out += diff(a[k], b[k], f"{path}{k}.")
            else:
                out.append(f"- `{path}{k}`: {json.dumps(a.get(k), ensure_ascii=False)} → {json.dumps(b.get(k), ensure_ascii=False)}")
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    dry = "--dry" in sys.argv
    subprocess.run([sys.executable, str(ROOT / "review.py"), "--days", "7"], check=False, cwd=ROOT)
    report = (OUT / f"report-{datetime.now():%Y-%m-%d}.md").read_text(encoding="utf-8")[:60000]
    st = load("storylines.json", {"lines": {}})
    evo = load("evolution.json", [])[-120:]
    cur = load("tuning.json", {})
    try:
        extra = (OUT / "writer_rules_extra.md").read_text(encoding="utf-8")
    except Exception:
        extra = ""
    base_rules = (ROOT / "writer_rules.md").read_text(encoding="utf-8")
    lines = {k: {"name": l["name"], "status": l["status"], "terms": l["terms"], "queries": l["queries"],
                 "banned_terms": l.get("banned_terms", []), "min_impact": l.get("min_impact"),
                 "followed": l.get("followed"), "muted": l.get("muted"),
                 "qstats": l.get("qstats", {}), "tstats": l.get("tstats", {})}
             for k, l in st["lines"].items() if l["status"] == "open"}
    prompt = f"""You are the weekly editor of a Telegram intel feed that follows the news behind Polymarket markets.
{STYLE}

How it works: every 3 h each storyline searches Google News + GDELT with its queries, code keeps headlines that name
its terms, drops soft news / other theatres / repeats, and a local 8B model picks one headline, rates impact 1-5 and
writes a short lead. Every day evolve.py adjusts queries/terms from stats and taps. You tune it weekly through
tuning.json (read live by the server) and extra writing rules.

THIS WEEK'S REVIEW (messages sent with the reader's taps and replies, then an audit of every chapter):
{report}

DAILY EVOLUTION LOG (last changes):
{json.dumps(evo, ensure_ascii=False)[:12000]}

OPEN STORYLINES (ids, terms, queries, query stats [runs, headlines, fitting], term stats [matched, kept, noise]):
{json.dumps(lines, ensure_ascii=False)[:20000]}

CURRENT tuning.json:
{json.dumps(cur, ensure_ascii=False)}

WRITING RULES (base, then extra):
{base_rules}
{extra}

Find what went wrong and what is missing (wrong topic, repeats, soft news that slipped through, AI-sounding leads,
weak sources, storylines whose search is stuck, stories the boss reacted to). Then answer with JSON only:
{{"findings": "markdown, max 15 bullets, each with the evidence (chapter or message)",
  "tuning": {{ the FULL new tuning: "extra_soft": [regex], "theatres": [word], "tier1": [outlet], "tier2": [outlet],
             "blocked_sources": [outlet], "style_notes": "...",
             "lines": {{"<storyline id>": {{"add_terms": [], "drop_terms": [], "add_queries": [], "editor_note": "",
                                          "min_impact": 3, "post_impact": 4}}}} }},
  "writer_rules_append": ["at most 3 new rules for the brief writer, only if the evidence shows a need"],
  "note": "a short Telegram note to the boss, in English, max 6 lines, plain and human: what you changed this week and why"}}
Change only what the evidence supports. Keep what works."""
    (OUT / "weekly-prompt.txt").write_text(prompt, encoding="utf-8")
    out = ask_claude(prompt)
    (OUT / f"weekly-raw-{datetime.now():%Y-%m-%d}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    tu, rules, rej = validate(out, cur, set(st["lines"]))
    changes = diff(cur, tu)
    md = [f"# Weekly review · {datetime.now():%Y-%m-%d}\n", "## Findings\n", out.get("findings", ""),
          "\n## Tuning changes\n", "\n".join(changes) or "none",
          "\n## New writing rules\n", "\n".join(f"- {r}" for r in rules) or "none",
          "\n## Rejected by validation\n", "\n".join(f"- {r}" for r in rej) or "none",
          "\n## Note sent\n", out.get("note", "")]
    (OUT / f"weekly-{datetime.now():%Y-%m-%d}.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))
    if dry:
        return
    (OUT / "tuning.json").write_text(json.dumps(tu, ensure_ascii=False, indent=1), encoding="utf-8")
    if rules:
        extra = (extra.rstrip() + "\n" if extra.strip() else "# Rules added by the weekly review\n") + \
            "".join(f"- ({datetime.now():%Y-%m-%d}) {r}\n" for r in rules)
        (OUT / "writer_rules_extra.md").write_text(extra, encoding="utf-8")
    note = (out.get("note") or "").strip()
    (OUT / "review_note.txt").write_text(f"🛠 <b>Weekly tune-up</b>\n{html.escape(note, quote=False)}" if note else "", encoding="utf-8")
    for f in ("tuning.json", "writer_rules_extra.md", "review_note.txt"):
        if (OUT / f).exists():
            subprocess.run(["scp", "-q", str(OUT / f), f"homeserver:/tmp/{f}"], check=False)
            subprocess.run(["ssh", "homeserver", f"sudo install -m 644 /tmp/{f} {REMOTE_DIR}{f}"], check=False)
    if note:
        subprocess.run(["ssh", "homeserver", "sudo docker exec polymarket-watch python alerts.py --say /runtime/review_note.txt"],
                       check=False)


if __name__ == "__main__":
    main()
