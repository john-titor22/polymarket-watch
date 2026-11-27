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


def ask_claude(prompt, web=False):
    cmd = [CLAUDE, "-p", "--output-format", "text"] + (["--allowedTools", "WebSearch", "WebFetch"] if web else [])
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=2400)
    raw = r.stdout
    return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])


def validate(out, cur, line_ids, untold=(), open_ids=()):
    """Keep only well-formed, bounded changes. Returns (tuning, rules, rejected)."""
    rej = []
    tu = {k: v for k, v in cur.items()}
    new = out.get("tuning") or {}
    for k, ok_ids, cap in (("open_events", set(untold), 3), ("close_lines", set(open_ids), 3)):
        v = out.get(k) or []
        good = [x for x in v if isinstance(x, str) and x in ok_ids][:cap]
        rej += [f"{k} '{x}': not in the list" for x in v if x not in good]
        if good:
            tu[k] = list(dict.fromkeys(tu.get(k, []) + good))[-30:]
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
                if isinstance(v, str) and len(v) <= 400:
                    clean[k] = v
                else:
                    rej.append(f"lines.{lid}.editor_note: too long")
            elif k in ("min_impact", "post_impact"):
                lo, hi = (2, 5) if k == "min_impact" else (3, 5)
                if isinstance(v, int) and lo <= v <= hi:
                    clean[k] = v
                else:
                    rej.append(f"lines.{lid}.{k}: out of range")
        lines[lid] = {**(lines.get(lid) or {}), **clean}   # a rejected field keeps the old value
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
    daily = "--daily" in sys.argv
    subprocess.run([sys.executable, str(ROOT / "review.py"), "--days", "2" if daily else "7"], check=False, cwd=ROOT)
    untold = load("untold.json", {}).get("events", [])
    health = load("health.json", {})
    fixes = load("tr_fixes.json", {})
    trs = {k[3:]: v for k, v in load("tr_cache.json", {}).items() if k.startswith("fr|") and k not in fixes}
    trs = dict(list(trs.items())[-60:])                     # newest French lines not yet proofread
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
    hunt = f"""
UNTOLD: markets whose odds moved or drew money in the last 24 h while no storyline covers them (slug, question,
price, 24 h move, volume). The server already opens scout storylines for the top ones by itself:
{json.dumps(untold, ensure_ascii=False)[:8000]}

THE HUNT (do this first, with web search): the feed exists to tell stories before everyone else.
1. For the 5 biggest UNTOLD movers, search the web for what happened in the last 48 h. If there is real news behind
   a move, put its slug in "open_events" (max 3) and say what you found in "missed".
2. For each open storyline, search for developments of the last 48 h our feed did not post (compare with the
   chapters in the review). Give the new angles as add_queries / add_terms for that storyline (names, places,
   officials, in the language local media use), so tomorrow's searches find them.
3. Storylines that are dead or wrong: put their id in "close_lines".
""" if daily else ""
    note_spec = ("max 3 lines: the new stories you are now following and what you changed today; empty string if "
                 "nothing changed") if daily else "max 6 lines: what you changed this week and why"
    prompt = f"""You are the {"daily" if daily else "weekly"} editor of a Telegram intel feed that follows the news behind Polymarket markets.
{STYLE}

Already in code (don't ask for these again): leads lose every sentence about the bet/odds/Yes/No; French storylines
also search the French Google News edition; GDELT outages are only noted in health info, never messaged.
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

{hunt}
FRENCH TRANSLATIONS for the Poly Watch FR channel (English source -> French, made by a small local model):
{json.dumps(trs, ensure_ascii=False)}
Proofread them like a French news editor: wrong meaning, wrong place, bad grammar, anglicisms, English words left in.
Put each one that needs fixing in "tr_fixes" as {{"<English source exactly>": "<correct French>"}}. Keep names and
numbers. Leave the good ones out.

FEED HEALTH (server watchdog: scanner, checks, news sources; fix search problems it shows if tuning can):
{json.dumps({k: health.get(k) for k in ("ok", "problems", "info")}, ensure_ascii=False)}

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
  "open_events": ["untold slugs worth a storyline"], "close_lines": ["storyline ids to close"],
  "tr_fixes": {{"English source": "corrected French"}},
  "missed": "markdown bullets: stories we missed and where you found them",
  "note": "a short Telegram note to the boss, in English, plain and human, {note_spec}"}}
Change only what the evidence supports. Keep what works."""
    (OUT / "weekly-prompt.txt").write_text(prompt, encoding="utf-8")
    out = ask_claude(prompt, web=daily)
    tag = "daily" if daily else "weekly"
    (OUT / f"{tag}-raw-{datetime.now():%Y-%m-%d}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    tu, rules, rej = validate(out, cur, set(st["lines"]), {u["slug"] for u in untold}, set(lines))
    changes = diff(cur, tu)
    md = [f"# {tag.title()} review · {datetime.now():%Y-%m-%d}\n", "## Findings\n", out.get("findings", ""),
          "\n## Missed stories\n", out.get("missed", "") or "none",
          "\n## Opened / closed\n", f"open: {out.get('open_events')} · close: {out.get('close_lines')}",
          "\n## Tuning changes\n", "\n".join(changes) or "none",
          "\n## New writing rules\n", "\n".join(f"- {r}" for r in rules) or "none",
          "\n## Rejected by validation\n", "\n".join(f"- {r}" for r in rej) or "none",
          "\n## Note sent\n", out.get("note", "")]
    (OUT / f"{tag}-{datetime.now():%Y-%m-%d}.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))
    if dry:
        return
    (OUT / "tuning.json").write_text(json.dumps(tu, ensure_ascii=False, indent=1), encoding="utf-8")
    if rules:
        extra = (extra.rstrip() + "\n" if extra.strip() else "# Rules added by the weekly review\n") + \
            "".join(f"- ({datetime.now():%Y-%m-%d}) {r}\n" for r in rules)
        (OUT / "writer_rules_extra.md").write_text(extra, encoding="utf-8")
    note = (out.get("note") or "").strip()
    if daily:          # goes into the next morning digest instead of its own message
        (OUT / "hunt_note.txt").write_text(f"🔎 <b>Overnight hunt</b>\n{html.escape(note, quote=False)}" if note else "",
                                           encoding="utf-8")
    else:
        (OUT / "review_note.txt").write_text(f"🛠 <b>Weekly tune-up</b>\n{html.escape(note, quote=False)}" if note else "",
                                             encoding="utf-8")
    new_fix = {}                                            # French corrections: same numbers, known source line
    for src, fr in (out.get("tr_fixes") or {}).items():
        if src in trs and isinstance(fr, str) and 0 < len(fr) <= 300 and \
                sorted(re.findall(r"\d+", src)) == sorted(re.findall(r"\d+", fr)):
            new_fix[f"fr|{src}"] = fr.strip()
    if new_fix:
        (OUT / "tr_fixes.json").write_text(json.dumps({**fixes, **new_fix}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{len(new_fix)} French translation fix(es)")
    for f in ("tuning.json", "writer_rules_extra.md", "hunt_note.txt" if daily else "review_note.txt") + \
            (("tr_fixes.json",) if new_fix else ()):
        if (OUT / f).exists():
            subprocess.run(["scp", "-q", str(OUT / f), f"homeserver:/tmp/{f}"], check=False)
            subprocess.run(["ssh", "homeserver", f"sudo install -m 644 /tmp/{f} {REMOTE_DIR}{f}"], check=False)
    if note and not daily:
        subprocess.run(["ssh", "homeserver", "sudo docker exec polymarket-watch python alerts.py --say /runtime/review_note.txt"],
                       check=False)


def tell_boss(text):
    """When the review itself breaks, say so on Telegram (the boss's private chat)."""
    f = OUT / "fail_note.txt"
    f.write_text(text, encoding="utf-8")
    subprocess.run(["scp", "-q", str(f), "homeserver:/tmp/fail_note.txt"], check=False)
    subprocess.run(["ssh", "homeserver", f"sudo install -m 644 /tmp/fail_note.txt {REMOTE_DIR}fail_note.txt && "
                    "sudo docker exec polymarket-watch python alerts.py --say /runtime/fail_note.txt"], check=False)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        kind = "daily hunt" if "--daily" in sys.argv else "weekly review"
        print("FAILED:", type(e).__name__, e)
        if "--dry" not in sys.argv:
            tell_boss(f"🩺 The {kind} on the PC failed: {html.escape(type(e).__name__ + ': ' + str(e)[:200])}. "
                      "The feed keeps running with yesterday's tuning.")
        raise
