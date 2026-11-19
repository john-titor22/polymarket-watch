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


def _keep(src, out):
    """Numbers and proper names of the source must all be in the translation."""
    nums = re.findall(r"\d+(?:[.,]\d+)?", src)
    if any(n.replace(",", ".") not in out.replace(",", ".") and n not in out for n in nums):
        return False
    names = [w for w in re.findall(r"\b[A-Z][\w'’-]{3,}", src) if not re.match(
        r"(The|This|That|With|After|Before|From|Will|What|When|Says|Said|Les|Une|Pour|Dans|Avec|Après|Avant|Selon)$", w)]
    missing = [w for w in names if w.lower()[:5] not in out.lower()]
    return len(missing) <= max(0, len(names) // 4)       # a country can become its adjective (France -> française)


def _call(texts, to):
    p = (f"Translate each line into natural {LANG[to]} (news style, short). Keep names, numbers, dates and outlet "
         "names exactly. Same order, same count.\n\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
         + '\n\nAnswer JSON only: {"lines": ["...", ...]}')
    body = json.dumps({"model": MODEL, "stream": False, "format": {"type": "object", "properties": {
        "lines": {"type": "array", "items": {"type": "string"}}}, "required": ["lines"]},
        "messages": [{"role": "user", "content": p}],
        "options": {"temperature": 0.1, "num_ctx": 4096, "num_thread": 3}}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(
        OLLAMA + "/api/chat", data=body, headers={"Content-Type": "application/json"}), timeout=900))
    out = json.loads(r["message"]["content"]).get("lines") or []
    return [re.sub(r"^\d+\.\s*", "", str(x)).strip() for x in out]


def translate(texts, to):
    """texts in any language -> `to`. Lines already in `to` come back unchanged."""
    texts = [t or "" for t in texts]
    with _lock:
        cache = _cache()
    res = {}
    todo = []
    for t in dict.fromkeys(texts):
        if not t.strip() or (looks_fr(t) == (to == "fr")):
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
        for j, t in enumerate(part):
            f = out[j] if j < len(out) and len(out) == len(part) else ""
            res[t] = f if f and _keep(t, f) else t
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
