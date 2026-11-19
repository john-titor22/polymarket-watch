"""Translation for the two channels (Poly Watch in English, Poly Watch FR in French).

translate(texts, to) -> same list in `to` ("en" or "fr"), one local-model call per 12 lines, cached in
runtime/tr_cache.json. A line whose numbers or names don't survive the translation stays as it was.
"""
import json
import os
import re
import threading
import urllib.request
from pathlib import Path

RUNTIME = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
CACHE_F = RUNTIME / "tr_cache.json"
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("STORY_LOCAL_MODEL", "qwen2.5:7b-instruct")
LANG = {"en": "English", "fr": "French"}
_lock = threading.Lock()
FR_WORDS = re.compile(r"\b(le|la|les|des|du|une|et|est|pour|sur|dans|avec|qui|au|aux|ne|pas|à|élu|élue|de)\b", re.I)


def looks_fr(t):
    return len(FR_WORDS.findall(t or "")) >= 2 or bool(re.search(r"\b(élu|élue|présidentielle|sondage)\b", t or "", re.I))


def _cache():
    try:
        return json.loads(CACHE_F.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _keep(src, out, names=()):
    """Numbers and the stories' real names (Netanyahu, Sánchez...) found in the source must survive."""
    nums = re.findall(r"\d+(?:[.,]\d+)?", src)
    if any(n.replace(",", ".") not in out.replace(",", ".") and n not in out for n in nums):
        return False
    low = out.lower()
    return all(w.lower()[:6] in low for w in names if re.search(rf"{re.escape(w)}", src, re.I))


GLOSSARY = ("Glossary: ceasefire = cessez-le-feu, PM / prime minister = Premier ministre, regime = régime (le régime "
            "iranien), "
            "poll = sondage, runoff = second tour, the Knesset = la Knesset, Netanyahu = Netanyahou, "
            "tanker = pétrolier, trade = commerce, court = la justice, Genoa (PP headquarters in Madrid) = Génova, IAEA = AIEA, "
            "nuclear watchdog = gendarme du nucléaire (l'AIEA), deny access = refuser l'accès. "
            "Adjectives go after the noun (le régime iranien). ")
FIXES_F = RUNTIME / "tr_fixes.json"


def _fixes():
    """Corrections by the daily review (and by hand): always win over the model and the cache."""
    try:
        return json.loads(FIXES_F.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _call(texts, to):
    p = (f"Translate each line into natural {LANG[to]} (news style, short). Keep names, numbers, dates and outlet "
         "names exactly; never change a place into another place. " + (GLOSSARY if to == "fr" else "") +
         "Same order, same count.\n\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
         + '\n\nAnswer JSON only: {"lines": ["...", ...]}')
    body = json.dumps({"model": MODEL, "stream": False, "format": {"type": "object", "properties": {
        "lines": {"type": "array", "items": {"type": "string"}}}, "required": ["lines"]},
        "messages": [{"role": "user", "content": p}],
        "options": {"temperature": 0.1, "num_ctx": 4096, "num_thread": 3}}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(
        OLLAMA + "/api/chat", data=body, headers={"Content-Type": "application/json"}), timeout=900))
    out = json.loads(r["message"]["content"]).get("lines") or []
    return [re.sub(r"^\d+\.\s*", "", str(x)).strip() for x in out]


def translate(texts, to, names=()):
    """texts in any language -> `to`. Lines already in `to` come back unchanged. `names` must survive."""
    texts = [t or "" for t in texts]
    with _lock:
        cache = _cache()
    res = {}
    todo = []
    fixes = _fixes()
    for t in dict.fromkeys(texts):
        if f"{to}|{t}" in fixes:
            res[t] = fixes[f"{to}|{t}"]
        elif not t.strip() or (looks_fr(t) == (to == "fr")):
            res[t] = t
        elif f"{to}|{t}" in cache:
            res[t] = cache[f"{to}|{t}"]
        else:
            todo.append(t)
    for i in range(0, len(todo), 12):
        part = todo[i:i + 12]
        try:
            out = _call(part, to)
        except Exception as e:
            print("translate failed:", type(e).__name__, flush=True)
            out = []
        if len(out) != len(part):            # the model merged or split lines: one at a time
            out = []
            for t in part:
                try:
                    out += (_call([t], to) or [""])[:1]
                except Exception:
                    out.append("")
        for j, t in enumerate(part):
            f = out[j] if j < len(out) else ""
            res[t] = f if f and _keep(t, f, names) else t
            if res[t] != t:
                cache[f"{to}|{t}"] = f
    if todo:
        with _lock:
            c = _cache()
            c.update({k: v for k, v in cache.items()})
            items = list(c.items())[-4000:]
            tmp = CACHE_F.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(items), ensure_ascii=False), encoding="utf-8")
            tmp.replace(CACHE_F)
    return [res[t] for t in texts]
