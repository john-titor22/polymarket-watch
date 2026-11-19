"""Daily self-review of the storylines, so the news search keeps moving with the story.

Runs once a day from storylines.tick (after the digest). Per open storyline:
  - new angles: names that keep showing up in the headlines of kept chapters (and the outlets that carried them)
    become new search queries, paired with the storyline's main subject ("Netanyahu Eisenkot"). Multi-word names
    (e.g. "Gadi Eisenkot") also become match terms. Max 1 new query a day, 6 queries per storyline.
  - dead searches: an added query that ran 4+ times without one fitting headline is dropped; an added term that
    matched 6+ headlines, none kept and mostly soft news, is banned.
  - pickiness from the reader: 2+ "off-topic" taps in a week -> the storyline needs impact +1 to keep a chapter
    (max 4), and the added queries/terms behind those chapters are dropped; 3+ positive taps (story so far,
    follow, useful) and no negative -> it posts at impact 3.
  - stuck: no chapter for 4 days -> try a broader query (the event's own title), once.
Stats decay 15% a day, so old behaviour fades. Every change is written to runtime/evolution.json with its
reason; the weekly Claude review (weekly_review.py on the PC) reads it.
"""
import json
import re
import time
from collections import Counter

import newsq
import storylines as sl

LOG_F = sl.RUNTIME / "evolution.json"
FEEDBACK_F = sl.RUNTIME / "feedback.json"
MAX_QUERIES, DECAY = 6, 0.85
BIG = {"trump", "biden", "putin", "xi", "us", "u.s", "uk", "un", "eu", "nato", "white house", "congress", "senate",
       "reuters", "ap", "afp", "bbc", "cnn", "nyt", "monday", "tuesday", "wednesday", "thursday", "friday",
       "saturday", "sunday", "breaking", "live", "exclusive", "report", "update", "watch", "video", "opinion"}
TITLE_WORDS = set("""says said after over amid with from into against about will would could new more first last
calls call warns warn plans plan push pushes backs back faces face set sets gets get makes make takes take
presses lobbying launch launches leads lead block blocks votes vote seeks seek""".split())


def _load(f, d):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return d


def names_in(title):
    """Proper names in a headline (1-3 capitalised words), skipping title-case filler words."""
    out = []
    for m in re.finditer(r"(?:\b[A-ZÀ-Ý][\w'’.-]+(?:\s+(?:de|del|da|van|von|al|el|la|le)?\s*[A-ZÀ-Ý][\w'’.-]+){0,2})", title):
        words = [w for w in re.split(r"\s+", m.group(0)) if w.lower() not in TITLE_WORDS]
        words = [re.sub(r"[’']s$", "", w).strip(" .’'") for w in words]
        n = " ".join(words)
        if len(words) > 1 and len(n) >= 4 and n.lower() not in BIG:
            out.append(n)
        out += [w for w in words if len(w) >= 5 and w.lower() not in BIG and "-" not in w]
    return list(dict.fromkeys(out))


def known(line, n):
    nl = n.lower()
    pool = [t.lower() for t in sl.terms(line)] + [p.lower() for p in sl.PLACES if p] + \
        [q.lower() for q in sl.queries(line)] + [b.lower() for b in line.get("banned_terms", [])]
    return any(nl in x or x in nl for x in pool) or nl in sl.GENERIC


def daily(st, log=print):
    t = sl.now()
    fb = [f for f in _load(FEEDBACK_F, []) if t - f["ts"] < 7 * 86400 and (f.get("meta") or {}).get("line") and f.get("by", "owner") == "owner"]
    changes = []

    def change(line, what, why):
        c = {"ts": t, "line": line["id"], "name": line["name"], "change": what, "why": why}
        changes.append(c)
        line.setdefault("evolution", []).append(c)
        line["evolution"] = line["evolution"][-40:]
        log(f"  evolve [{line['name']}] {what} ({why})")

    for line in st["lines"].values():
        if line["status"] != "open":
            continue
        line.setdefault("core_terms", line["terms"][:2])
        line.setdefault("core_queries", line["queries"][:2])
        for d in (line.get("tstats", {}), line.get("qstats", {})):
            for k, v in d.items():
                d[k] = [round(x * DECAY, 2) for x in v]

        # 1. pickiness from the reader
        mine = [f for f in fb if f["meta"]["line"] == line["id"]]
        neg = [f for f in mine if f.get("vote") in ("off", "noise", "wrong")]
        pos = [f for f in mine if f.get("vote") in ("more", "follow", "up")]
        off_chapters = {f["meta"].get("n") for f in neg} | set(line.get("off_topic", []))
        if len(neg) >= 2 and line.get("min_impact", sl.MIN_IMPACT) < 4 and line.get("picky_ts", 0) < t - 5 * 86400:
            line["min_impact"] = line.get("min_impact", sl.MIN_IMPACT) + 1
            line["picky_ts"] = t
            change(line, f"keeps chapters only at impact {line['min_impact']}+", f"{len(neg)} off-topic/noise taps this week")
        if len(pos) >= 3 and not neg and line.get("post_impact", sl.POST_IMPACT) > 3:
            line["post_impact"] = 3
            change(line, "posts at impact 3+", f"{len(pos)} positive taps, no negative")
        for ch in line["chapters"]:
            if ch["n"] in off_chapters:
                for q in list(line["queries"]):
                    if q not in line["core_queries"] and any(w.lower() in ch["headline"].lower()
                                                             for w in q.split() if w.lower() not in
                                                             {x.lower() for x in line["core_terms"]}):
                        line["queries"].remove(q)
                        change(line, f"dropped query '{q}'", f"chapter {ch['n']} was marked off-topic")
                for w in list(line["terms"]):
                    if w not in line["core_terms"] and w.lower() in ch["headline"].lower():
                        line["terms"].remove(w)
                        line.setdefault("banned_terms", []).append(w)
                        change(line, f"banned term '{w}'", f"chapter {ch['n']} was marked off-topic")
        line["off_topic"] = []

        # 2. dead searches and noisy terms
        for q, (runs, got, fits) in list(line.get("qstats", {}).items()):
            if q in line["queries"] and q not in line["core_queries"] and runs >= 4 * DECAY ** 3 and fits < 0.5:
                line["queries"].remove(q)
                change(line, f"dropped query '{q}'", f"{runs:.0f} runs, no headline that fits")
        for w, (hits, kept, noise) in list(line.get("tstats", {}).items()):
            if w in line["terms"] and w not in line["core_terms"] and hits >= 6 and kept < 0.5 and noise / hits >= 0.5:
                line["terms"].remove(w)
                line.setdefault("banned_terms", []).append(w)
                change(line, f"banned term '{w}'", f"{hits:.0f} headlines, none kept, {noise / hits:.0%} soft news")

        # 3. new angles from what was kept
        recent = [c for c in line["chapters"] if t - c.get("found", c["ts"]) < 4 * 86400]
        cnt, where = Counter(), {}
        for c in recent:
            seen_here = set()
            for title in (c.get("cluster") or [c["headline"]]):
                for n in names_in(title):
                    if not known(line, n) and n not in seen_here:
                        seen_here.add(n)
                        cnt[n] += 1
                        where.setdefault(n, set()).add(c["n"])
        good = [n for n, k in cnt.most_common() if k >= 3 and len(where[n]) >= 2] or \
               [n for n, k in cnt.most_common() if k >= 4]
        if good and len(line["queries"]) < MAX_QUERIES + 1:
            n = good[0]
            subject = line["core_terms"][0] if line["core_terms"] else (line.get("place") or "")
            q = f"{subject} {n}".strip()
            if len(line["queries"]) >= MAX_QUERIES:
                worst = min((x for x in line["queries"] if x not in line["core_queries"]),
                            key=lambda x: line.get("qstats", {}).get(x, [1, 0, 0])[2], default=None)
                if worst:
                    line["queries"].remove(worst)
                    change(line, f"dropped query '{worst}'", "make room for a new angle")
            line["queries"].append(q)
            change(line, f"new search '{q}'", f"'{n}' is in {cnt[n]} headlines across chapters {sorted(where[n])}")
            if " " in n and n not in line["terms"]:
                line["terms"].append(n)
                change(line, f"new match term '{n}'", "a full name the storyline keeps meeting")

        # 4. stuck
        last = max([c.get("found", c["ts"]) for c in line["chapters"]] + [line["opened"]])
        broad = sl.event_name(line["event"])
        if t - last > 4 * 86400 and broad not in line["queries"] and not line.get("broadened"):
            line["queries"].append(broad)
            line["broadened"] = t
            change(line, f"new search '{broad}'", "no chapter for 4 days: try the event's own words")

    log_all = _load(LOG_F, [])
    log_all += changes
    LOG_F.write_text(json.dumps(log_all[-1000:], ensure_ascii=False), encoding="utf-8")
    log(f"evolve: {len(changes)} change(s)")
    return changes


if __name__ == "__main__":
    st = sl.load()
    sl.PLACES.update(m.get("place") for m in json.loads((sl.RUNTIME / "live.json").read_text(encoding="utf-8"))
                     .get("markets", []) if m.get("place"))
    daily(st)
    if "--save" in __import__("sys").argv:
        sl.save(st)
