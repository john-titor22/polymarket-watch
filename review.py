"""Review the Telegram feed: what was sent, how the boss voted, and an audit of every storyline chapter.

The loop: run this, read the report, fix rules/filters (storylines.py, newsq.py, writer_rules.md), deploy, repeat.
Votes and replies come from the 👍/👎/✗ buttons and from replying to a bot message (alerts.poll_feedback).

    python review.py                 # pull runtime files from the server, report on the last 2 days
    python review.py --days 7 --local  # use the files already in data/review/
Writes data/review/report-YYYY-MM-DD.md and prints the summary.
"""
import json
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import newsq

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "review"
FILES = ("sent.json", "feedback.json", "storylines.json", "evolution.json", "tuning.json", "writer_rules_extra.md", "untold.json", "health.json", "tr_cache.json", "tr_fixes.json")
REMOTE = "homeserver:/opt/polymarket-intel/runtime/"


def pull():
    OUT.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        subprocess.run(["scp", "-q", REMOTE + f, str(OUT / f)], check=False)


def load(f, default):
    try:
        return json.loads((OUT / f).read_text(encoding="utf-8"))
    except Exception:
        return default


def plain(html):
    return re.sub(r"<[^>]+>", "", html).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def when(ts):
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=1)).strftime("%b %d %H:%M")


def audit(line, ch, earlier):
    """Known failure types, from the 2026-11-19 review."""
    flags = []
    drop = line["terms"]
    if newsq.soft(ch["headline"]):
        flags.append("soft news")
    if any(newsq.same_story(ch["headline"], c["headline"], drop) for c in earlier[-5:]):
        flags.append("repeat")
    if (ch.get("outlets") or 1) == 1:
        flags.append("single source")
    if newsq.tier(ch["source"]) == 3:
        flags.append("unknown outlet")
    if not any(t.lower() in ch["headline"].lower() for t in line["terms"]):
        flags.append("no storyline term")
    if ch.get("impact") is not None and ch["impact"] < 3:
        flags.append(f"low impact {ch['impact']}")
    if not ch.get("connects"):
        flags.append("no why")
    return flags


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 2
    if "--local" not in sys.argv:
        pull()
    since = time.time() - days * 86400
    sent = [s for s in load("sent.json", []) if s["ts"] >= since]
    fb = load("feedback.json", [])
    st = load("storylines.json", {"lines": {}})
    votes = defaultdict(list)
    for f in fb:
        votes[(str(f.get("chat") or ""), f["msg"])].append(f)

    rep = [f"# Telegram review · {datetime.now():%Y-%m-%d} · last {days} day(s)\n"]
    kinds = Counter(s["meta"].get("kind") for s in sent)
    v_all = Counter(f.get("vote") for f in fb if f.get("vote") and f["ts"] >= since)
    rep.append(f"Sent: {sum(kinds.values())} ({', '.join(f'{k} {n}' for k, n in kinds.items()) or 'none logged yet'}). "
               f"Votes: {dict(v_all) or 'none'}. Replies: {sum(1 for f in fb if f.get('comment') and f['ts'] >= since)}.\n")

    rep.append("## Messages sent\n")
    for s in sent:
        vs = votes.get((str(s.get("chat") or ""), s["id"]), []) + (votes.get(("", s["id"]), []) if not s.get("chat") else [])
        tag = " ".join(f"[{'reader ' if v.get('by') == 'reader' else ''}{v['vote']}]" for v in vs if v.get("vote")) or "[no vote]"
        rep.append(f"### {when(s['ts'])} · {s['meta'].get('kind')} {tag}\n```\n{plain(s['text'])}\n```")
        for v in vs:
            if v.get("comment"):
                rep.append(f"> {'Reader' if v.get('by') == 'reader' else 'Boss'}: {v['comment']}")
        rep.append("")

    rep.append("## Storyline audit\n")
    flag_count, per_line = Counter(), []
    for l in st["lines"].values():
        chs = [c for c in l["chapters"] if c.get("found", c["ts"]) >= since]
        if l["status"] != "open" and not chs:
            continue
        rep.append(f"### {l['name']} ({l['status']}) · {len(chs)} chapter(s) in window")
        rep.append(f"_Market: {l['markets'][0]['question']}_  ")
        rep.append(f"Where it stands: {l.get('state') or '(no state yet)'}\n")
        for c in chs:
            i = l["chapters"].index(c)
            fl = audit(l, c, l["chapters"][:i])
            flag_count.update(fl)
            meta = f"impact {c.get('impact', '?')}, {c.get('lean', '?')}, {c.get('outlets', 1)} outlet(s)"
            rep.append(f"- **{c['n']}** {when(c['ts'])} {c['headline'][:110]} ({c['source']}) · {meta}"
                       f"{' · POSTED' if c['posted'] else ''}{' · ⚠ ' + ', '.join(fl) if fl else ''}")
            if c.get("connects"):
                rep.append(f"  - why: {c['connects']}")
        per_line.append((l["name"], len(chs)))
        rep.append("")

    total = sum(n for _, n in per_line)
    summary = [f"Chapters in window: {total} across {len(per_line)} storylines "
               f"(busiest: {', '.join(f'{n} {c}' for n, c in sorted(per_line, key=lambda x: -x[1])[:3])})",
               "Flags: " + (", ".join(f"{k} {v}" for k, v in flag_count.most_common()) or "none")]
    rep.insert(2, "\n".join(f"- {x}" for x in summary) + "\n")
    OUT.mkdir(parents=True, exist_ok=True)
    f = OUT / f"report-{datetime.now():%Y-%m-%d}.md"
    f.write_text("\n".join(rep), encoding="utf-8")
    print("\n".join(rep[:3]))
    print(f"report: {f}")


if __name__ == "__main__":
    main()
