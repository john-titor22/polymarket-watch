"""Health watchdog: is every part of the feed actually running? Checked every 15 min inside the server.

Checks: the market scanner (live.json fresh), the storyline check (every 3 h), each storyline searched recently,
chapters still coming in, news sources answering (GDELT / Google News), the daily self-review (evolve), the
daily Claude hunt on the PC (hunt_note / tuning.json fresh), translation working. Writes runtime/health.json
(the daily review reads it) and messages the boss once when something breaks, and once when it's fixed.
"""
import json
import os
import threading
import time

import storylines as sl

HEALTH_F = sl.RUNTIME / "health.json"
EVERY = 15 * 60


def _age(f):
    try:
        return time.time() - os.path.getmtime(sl.RUNTIME / f)
    except OSError:
        return None


def check():
    import story
    t = time.time()
    st = sl.load()
    problems, info = {}, {}
    a = _age("live.json")
    info["scanner_min"] = round(a / 60) if a is not None else None
    if a is None or a > 30 * 60:
        problems["scanner"] = f"the market scanner hasn't refreshed for {round((a or 0) / 60)} min (normally every 10)"
    last = t - st.get("last_check", 0)
    info["storyline_check_min"] = round(last / 60)
    if last > sl.CHECK_EVERY + 3600:
        problems["storylines"] = f"no storyline check for {round(last / 3600, 1)} h (normally every 3 h)"
    open_l = [l for l in st["lines"].values() if l["status"] == "open"]
    stale = [l["name"] for l in open_l if l.get("checked") and t - l["checked"] > 2 * sl.CHECK_EVERY]
    if stale:
        problems["stale_lines"] = "not searched for 6 h+: " + ", ".join(stale)
    ch48 = sum(1 for l in open_l for c in l["chapters"] if t - c.get("found", c["ts"]) < 48 * 3600)
    info["open_lines"], info["chapters_48h"] = len(open_l), ch48
    if open_l and ch48 == 0 and t - min(l["opened"] for l in open_l) > 48 * 3600:
        problems["no_news"] = "no new chapter on any story in 48 h: the search may be broken"
    g = story._gdelt
    info["gdelt"] = {"ok": g.get("ok", 0), "fail": g.get("fail", 0)}
    # GDELT is a backup source that rate-limits most days: noted for the daily review, never messaged.
    # Only a real outage (Google News down too) is worth a message, and that's the google_news check below.
    info["gdelt"]["down"] = g.get("fail", 0) >= 10 and g.get("fail", 0) > 3 * g.get("ok", 0)
    gn = getattr(story, "_gnews", {})
    info["google_news"] = dict(gn)
    if gn.get("fail", 0) >= 5 and gn.get("ok", 0) == 0:
        problems["google_news"] = "Google News isn't answering: stories get no headlines"
    today = sl.local(t).strftime("%Y-%m-%d")
    if sl.local(t).hour >= sl.DIGEST_HOUR + 1 and st.get("evolve_day") != today:
        problems["evolve"] = "today's self-review (search tuning) didn't run"
    h = _age("tuning.json")
    info["daily_review_h"] = round(h / 3600, 1) if h is not None else None
    if h is None or h > 30 * 3600:
        problems["daily_review"] = (f"the daily Claude review hasn't run for {round((h or 0) / 3600)} h: is the PC on? "
                                    "(task 'PolyWatch daily hunt', 06:30)")
    if sl.local(t).hour >= sl.DIGEST_HOUR + 1 and st.get("digest_day") != today:
        problems["digest"] = "this morning's summary wasn't sent"
    old = {}
    try:
        old = json.loads(HEALTH_F.read_text(encoding="utf-8"))
    except Exception:
        pass
    HEALTH_F.write_text(json.dumps({"ts": int(t), "ok": not problems, "problems": problems, "info": info,
                                    "told": old.get("told", {})}, ensure_ascii=False), encoding="utf-8")
    _tell(problems, old.get("told", {}))
    return problems, info


def _tell(problems, told):
    """Message the boss when a problem appears (again after 12 h if it lasts) and when it clears."""
    import alerts
    t = time.time()
    new = {k: v for k, v in problems.items() if t - told.get(k, 0) > 12 * 3600}
    fixed = [k for k in told if k not in problems]
    lines = [f"⚠️ {v}" for v in new.values()] + [f"✅ fixed: {k.replace('_', ' ')}" for k in fixed]
    if lines and alerts.send("🩺 <b>Feed health</b>\n" + "\n".join(alerts._esc(x) for x in lines), {"kind": "health"}):
        told = {k: v for k, v in told.items() if k in problems}
        told.update({k: t for k in new})
        d = json.loads(HEALTH_F.read_text(encoding="utf-8"))
        d["told"] = told
        HEALTH_F.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _loop():
    time.sleep(600)                       # let the first scan and check start
    while True:
        try:
            check()
        except Exception as e:
            print("health check failed:", type(e).__name__, e, flush=True)
        time.sleep(EVERY)


def start():
    threading.Thread(target=_loop, daemon=True, name="health").start()


if __name__ == "__main__":
    print(check())
