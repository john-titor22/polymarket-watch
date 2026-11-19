"""News quality: which headlines are hard news, which are the same story, and how much to trust a source.

Used by storylines.py (chapters) and brief.py (news moments). Pure code, no model.
  - soft(title): opinion, analysis, explainers, live blogs, "what to know", questions -> not a chapter
  - stems(title): content words cut to 5 letters, number words -> digits ("Four-to-Seven" == "4-to-7")
  - same_story(a, b): two headlines about the same event (overlap of content stems)
  - tier(source): 1 = wire/major outlet, 2 = known national outlet, 3 = unknown
  - cluster(head, heads): the other headlines on the same event in this fetch (= corroboration)
"""
import json
import os
import re
import time
from pathlib import Path

TUNING_F = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data")) / "tuning.json"
_tuning = {"t": 0, "v": {}}


def tuning():
    """Knobs the reviews change without touching code (weekly Claude review writes it; re-read every minute):
    extra_soft (regexes), theatres, tier1, tier2, blocked_sources, lines {storyline id: {add_terms, drop_terms,
    add_queries, editor_note, min_impact, post_impact}}, style_notes."""
    if time.time() - _tuning["t"] > 60:
        try:
            _tuning["v"] = json.loads(TUNING_F.read_text(encoding="utf-8"))
        except Exception:
            _tuning["v"] = {}
        _tuning["t"] = time.time()
    return _tuning["v"]

TIER1 = ("reuters", "associated press", "apnews", "ap news", "afp", "bloomberg", "bbc", "financial times", "ft.com",
         "wall street journal", "wsj", "new york times", "nytimes", "washington post", "the guardian", "guardian",
         "politico", "axios", "al jazeera", "le monde", "el país", "el pais", "haaretz", "times of israel",
         "the economist", "npr", "cnn", "france 24", "dw", "deutsche welle", "nikkei", "the hill", "cnbc", "abc news",
         "nbc news", "cbs news", "le figaro", "el mundo", "la nación", "clarín", "ynet", "jerusalem post", "iran international")
TIER2 = ("anadolu", "euronews", "sky news", "the independent", "telegraph", "times", "fox news", "newsweek", "abc",
         "rtve", "europa press", "efe", "libération", "les echos", "jiji", "kyodo", "yonhap", "middle east eye",
         "i24", "al arabiya", "tasnim", "irna", "press tv", "infobae", "eldiario", "el confidencial", "la vanguardia",
         "inspain", "euobserver", "the national", "arab news", "semafor", "business insider", "fortune", "forbes",
         "time", "voa", "rfi", "ouest-france", "bfm", "jfeed", "jns", "israel national news", "world israel news")

SOFT = re.compile(
    r"^(opinion|analysis|explainer|editorial|commentary|comment|column|letters?|podcast|watch|live|video)\b|"
    r"\b(opinion|op-ed|analysis|explainer|explained|what to know|what we know|things to know|live updates?|"
    r"live blog|podcast|newsletter|quiz|in pictures|photos?:|horoscope|recap|preview)\b|"
    r"\b(will verify|fact.?check(s|ing)? live|how to watch|where to watch)\b|"
    r"\?\s*$|^(why|how|what|is|are|can|could|should|will) ", re.I)

NUMW = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8",
        "nine": "9", "ten": "10"}
STOP = set("""a an the and or but of to in on at by for with from as into over after before about against amid
despite says said say report reports reported new news is are was were be been has have had will would could may might
not no its it this that these those his her their they he she we you after than more most up down out off
latest breaking update exclusive""".split())


def soft(title):
    if SOFT.search(title or ""):
        return True
    for rx in tuning().get("extra_soft", []):
        try:
            if re.search(rx, title or "", re.I):
                return True
        except re.error:
            pass
    return False


def blocked(source):
    s = (source or "").lower()
    return any(b.lower() in s for b in tuning().get("blocked_sources", []) if b)


def stems(title, drop=()):
    drop = {d.lower()[:5] for d in drop}
    out = set()
    for w in re.findall(r"[^\W_]+", (title or "").lower()):
        w = NUMW.get(w, w)
        if w in STOP or (len(w) < 3 and not w.isdigit()):
            continue
        s = w[:5]
        if s not in drop:
            out.add(s)
    return out


def overlap(a, b):
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def same_story(a, b, drop=(), at=0.5):
    """Same event if at least half of the shorter headline's content stems (minus storyline terms) are shared,
    and at least 3 stems in common."""
    sa, sb = stems(a, drop), stems(b, drop)
    return len(sa & sb) >= 3 and overlap(sa, sb) >= at


def tier(source):
    s = (source or "").lower()
    tu = tuning()
    if any(k in s for k in TIER1 + tuple(tu.get("tier1", []))):
        return 1
    if any(k in s for k in TIER2 + tuple(tu.get("tier2", []))):
        return 2
    return 3


def cluster(head, heads, drop=()):
    """Headlines in this fetch about the same event as `head` (itself included), distinct sources only."""
    seen, out = set(), []
    for h in heads:
        src = (h.get("source") or "").lower()
        if src in seen:
            continue
        if h is head or same_story(head["title"], h["title"], drop):
            seen.add(src)
            out.append(h)
    return out


def best_source(group):
    """The most trustworthy headline of a cluster (lowest tier, then earliest)."""
    return min(group, key=lambda h: (tier(h.get("source")), h.get("ts", 0)))
