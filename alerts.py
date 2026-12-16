"""Alerts on top of the live watchlist: noise filters, funder boost, Telegram push, paper-trading log, morning brief.

Runs after every live.refresh() (serve.py calls process(data)). Observe only: nothing here trades.

Filters (cut the noise the backtest controls showed):
  - noisy event: an event with >= NOISY_WALLETS long-shot buyers in 48h (Iran-style). There a wallet needs
    >= NOISY_MIN_USD of long-shot buys to count at all; smaller bets are dropped from alerts and the watchlist.
  - funder boost: wallets scoring >= TRACE_FROM get a one-hop funding trace (deposit receipts, public Polygon RPC).
    Two of them paid by the same personal wallet: +10 (+15 if in the same event). A funder already known from the
    backtest clusters (data/funding*.json, e.g. the Nobel pair's 0x36626bd8): +15.
Alerts:
  - wallet: adjusted score >= ALERT (70).
  - election rule (16 Dec 2026, after the first 4 resolved alerts were all election long shots, all lost): an
    election/leader market is a public-opinion market, so a big long-shot bet there is mostly conviction, not
    private information. A wallet alert there needs adj >= ELECTION_ALERT (90) AND a funding link (a boost);
    a surge there needs >= 2 * SURGE_WALLETS wallets. Otherwise the alert is MUTED.
  - one event, one alert: a second alert in the same event within EVENT_QUIET (72h) is MUTED.
  Muted alerts are not sent, but they are still written to the paper log with "muted": why, so the scorecard
  can show whether muting them was right (a shadow log, not a silent drop).
  - surge:  >= SURGE_WALLETS fresh wallets (< 7 days old) buying the same long shot within 48h, >= SURGE_USD together.
Each alert goes to Telegram (if TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID are set) and into the paper log, which
records the price at alert time and re-reads it at +1h, +6h, +24h, +72h and at resolution: how much move was left.

    python alerts.py                 # process data/live.json once (no Telegram unless the env is set)
    python alerts.py --chat-id       # after you message the bot: print the chat ids it has seen
    python alerts.py --test          # send a test message to Telegram
    python alerts.py --brief         # print the brief line
"""
import json
import os
import re
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).parent
DATA = ROOT / "data"
RUNTIME = Path(os.environ.get("DATA_DIR", DATA))
ALERT, WATCH = 70, 40
NOISY_WALLETS, NOISY_MIN_USD = 6, 7500
TRACE_FROM, TRACE_MAX = 55, 25          # funding traces per refresh (cached for a day)
SURGE_WALLETS, SURGE_USD, FRESH_DAYS = 3, 5000, 7
ELECTION_ALERT, EVENT_QUIET = 90, 3 * 86400
ELECTION_RE = re.compile(r"\b(elections?|elected|president(ial)?|prime minister|mayor|governor|senate|parliament|"
                         r"seats|nominee|nomination|primary|leader of|general secretary|chancellor|referendum)\b", re.I)


def is_election(question, event_slug=""):
    return bool(ELECTION_RE.search(question or "") or ELECTION_RE.search((event_slug or "").replace("-", " ")))


def mute_reason(kind, m, info, boosts, paper, now):
    """Why this alert should not be sent, or None. Pure: decided from the alert and the paper log."""
    for p in reversed(paper):
        if now - p["ts"] >= EVENT_QUIET:
            break
        if p["event_slug"] == m["event_slug"] and not p.get("muted"):
            return f"event already alerted {round((now - p['ts']) / 3600)}h ago"
    if is_election(m["question"], m["event_slug"]):
        if kind == "wallet" and (info["score"] < ELECTION_ALERT or not boosts):
            return f"election long shot: needs score >= {ELECTION_ALERT} and a funding link"
        if kind == "surge" and info["wallets"] < 2 * SURGE_WALLETS:
            return f"election surge: needs >= {2 * SURGE_WALLETS} fresh wallets"
    return None
CHECKS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "72h": 3 * 86400}
STATE_F, PAPER_F, FUND_F = RUNTIME / "alerts_state.json", RUNTIME / "paper.json", RUNTIME / "funder_cache.json"
SITE = "https://polymarket.com/event/"
STORY_BASE = os.environ.get("STORY_BASE", "https://homeserver.tail923c58.ts.net:8447")
_jobs = queue.Queue()
_worker = []


def _env(name):
    v = os.environ.get(name)
    if not v and (ROOT / ".env").exists():
        for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
            if line.startswith(name + "="):
                v = line.split("=", 1)[1].strip()
    return v or None


def _load(f, default):
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(f, obj):
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    tmp.replace(f)


# ---------------------------------------------------------------- telegram
def telegram(method, _timeout=20, **params):
    tok = _env("TELEGRAM_BOT_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/{method}",
                                 data=urllib.parse.urlencode(params).encode())
    try:
        return json.load(urllib.request.urlopen(req, timeout=_timeout))
    except Exception as e:                       # never print the URL: it holds the token
        print("telegram", method, "failed:", type(e).__name__, flush=True)
        return None


SENT_F, FEEDBACK_F, CHANNEL_F = RUNTIME / "sent.json", RUNTIME / "feedback.json", RUNTIME / "channel.json"
_log_lock = threading.Lock()
# The feed goes to a private channel once the bot is added to one as admin (it finds it by itself, see
# _connect_channel); the boss's private chat keeps the review notes. Readers open "Story so far" and ask questions
# in a private chat with the bot. Only the boss's taps steer the feed; readers' taps are logged as reader signal.
OWNER_KINDS = {"review", "hunt", "health"}
BUTTONS = {
    "chapter": {"en": [[("📖 Story so far", "more"), ("⭐ Follow", "follow")], [("🔕 Mute", "mute"), ("🚫 Off-topic", "off")]],
                "fr": [[("📖 L'histoire", "more"), ("⭐ Suivre", "follow")], [("🔕 Couper", "mute"), ("🚫 Hors sujet", "off")]]},
    "other": {"en": [[("👍 Useful", "up"), ("👎 Noise", "noise")]], "fr": [[("👍 Utile", "up"), ("👎 Bruit", "noise")]]},
}
TOGGLES = {"follow", "mute", "off", "up", "noise"}
SAID = {"en": {"follow": "Following this story: you'll get more of it", "mute": "Muted: no more posts on this story",
               "off": "Thanks, it will learn from this", "up": "Thanks",
               "noise": "Thanks, fewer like this", "reader": "Thanks, noted",
               "editor": "Only the editor can follow or mute stories for the channel"},
        "fr": {"follow": "Histoire suivie : vous en aurez plus", "mute": "Coupé : plus de posts sur cette histoire",
               "off": "Merci, il va en tenir compte", "up": "Merci",
               "noise": "Merci, moins de posts comme ça", "reader": "Merci, c'est noté",
               "editor": "Seul l'éditeur peut suivre ou couper une histoire pour le canal"}}
HELLO = {"en": "Hi! Tap <b>📖 Story so far</b> under any post in the channel and I'll tell you the whole story here. "
               "Then reply to it with any question.",
         "fr": "Bonjour ! Touchez <b>📖 L'histoire</b> sous un post du canal et je vous raconte toute l'histoire ici. "
               "Répondez-y ensuite avec vos questions."}
_bot_name = None


def owner():
    return str(_env("TELEGRAM_CHAT_ID") or "")


def channels():
    """{"en": chat id, "fr": chat id}: Poly Watch (English) and Poly Watch FR (French)."""
    c = _load(CHANNEL_F, {})
    if "id" in c:                                   # first format: one channel, English
        c = {"en": c}
    return {lg: str(v["id"]) for lg, v in c.items() if isinstance(v, dict) and v.get("id")}


def channel(lg="en"):
    return channels().get(lg, "")


def chan_lang(chat):
    return next((lg for lg, c in channels().items() if c == str(chat)), None)


def publish(build, meta):
    """A feed post: built in each channel's language (build(lg) -> text) and sent to every channel. Without
    channels it goes to the boss in the post's own language."""
    chans = channels()
    if not chans:
        return send(build(meta.get("lang", "en")), meta)
    ok = False
    for lg, cid in chans.items():
        try:
            txt = build(lg)
        except Exception as e:
            print("publish build failed:", lg, type(e).__name__, e, flush=True)
            continue
        ok = send(txt, {**meta, "lang": lg}, chat=cid) or ok
    return ok


def bot_name():
    global _bot_name
    if not _bot_name:
        r = telegram("getMe")
        _bot_name = (r or {}).get("result", {}).get("username")
    return _bot_name


def _keyboard(meta, chosen=(), chat=None):
    kind = "chapter" if (meta or {}).get("kind") == "chapter" else "other"
    lg = (meta or {}).get("lang", "en")
    rows = []
    for row in BUTTONS[kind][lg if lg in BUTTONS[kind] else "en"]:
        r = []
        for label, v in row:
            if v == "more" and chat and chan_lang(chat) and meta.get("_mid") and bot_name():
                # in a channel, the story opens in a private chat with the bot (deep link: s = EN, f = FR channel)
                pre = "f" if chan_lang(chat) == "fr" else "s"
                r.append({"text": label, "url": f"https://t.me/{bot_name()}?start={pre}{meta['_mid']}"})
            else:
                r.append({"text": ("✓ " if v in chosen else "") + label, "callback_data": v})
        rows.append(r)
    return json.dumps({"inline_keyboard": rows})


def send(text, meta=None, reply_to=None, chat=None):
    """Feed posts go to the channel (when connected), review notes and anything without meta to the boss.
    With meta (kind, ids), the message gets buttons and is logged in sent.json, so reviews read exactly what
    was sent and what readers did with it."""
    if not chat:
        public = meta and meta.get("kind") not in OWNER_KINDS
        chat = (channel(meta.get("lang", "en")) or channel() if public else "") or owner()
    if not chat:
        return False
    chat = str(chat)
    if len(text) > 4000:
        text = text[:3990].rsplit("\n", 1)[0] + "\n…"
    extra = {"reply_markup": _keyboard(meta, chat=None)} if meta else {}
    if reply_to:
        extra["reply_to_message_id"] = reply_to
    r = telegram("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview="true", **extra)
    ok = bool(r and r.get("ok"))
    if ok and meta:
        mid = r["result"]["message_id"]
        if chan_lang(chat) and meta.get("kind") == "chapter":     # now the deep link can name this post
            telegram("editMessageReplyMarkup", chat_id=chat, message_id=mid,
                     reply_markup=_keyboard({**meta, "_mid": mid}, chat=chat))
        with _log_lock:
            log = _load(SENT_F, [])
            log.append({"id": mid, "chat": chat, "ts": int(time.time()), "meta": meta, "text": text})
            _save(SENT_F, log[-800:])
    return ok


def poll_feedback():
    """Long-poll Telegram for button taps, replies, private chats with readers and the bot joining a channel."""
    if not owner() or not _env("TELEGRAM_BOT_TOKEN"):
        return
    offset = None
    while True:
        params = {"timeout": 50, "allowed_updates": json.dumps(["callback_query", "message", "my_chat_member"])}
        if offset:
            params["offset"] = offset
        r = telegram("getUpdates", _timeout=60, **params)
        if not r or not r.get("ok"):
            time.sleep(30)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            try:
                _feedback(u)
            except Exception as e:
                print("feedback failed:", type(e).__name__, e, flush=True)


def _sent_meta(mid, chat=None):
    chat = str(chat or owner())
    return next((s["meta"] for s in reversed(_load(SENT_F, []))
                 if s["id"] == mid and str(s.get("chat") or owner()) == chat), None)


def _line(meta):
    import storylines
    return storylines.load()["lines"].get((meta or {}).get("line")) if meta else None


def _connect_channel(m):
    """The bot was made admin of a channel: remember it, make an invite link, tell the boss."""
    ch, status = m["chat"], m["new_chat_member"]["status"]
    if ch.get("type") != "channel" or str(m.get("from", {}).get("id")) != owner():
        return
    c = _load(CHANNEL_F, {})
    if "id" in c:
        c = {"en": c}
    if status == "administrator":
        lg = "fr" if re.search(r"\bFR\b|fran[cç]", ch.get("title") or "", re.I) else "en"
        c[lg] = {"id": ch["id"], "title": ch.get("title"), "ts": int(time.time())}
        _save(CHANNEL_F, c)
        send(f"✅ Connected to <b>{_esc(ch.get('title'))}</b> ({'French' if lg == 'fr' else 'English'}). "
             "Stories, alerts and the morning digest now go there; your notes stay here.", chat=owner())
    elif status in ("left", "kicked"):
        c = {lg: v for lg, v in c.items() if str(v.get("id")) != str(ch["id"])}
        _save(CHANNEL_F, c)
        send(f"Removed from {_esc(ch.get('title'))}.", chat=owner())


def _private(msg, chat):
    """A reader (or the boss) in a private chat: /start s<post> opens that story, replies ask questions."""
    import storylines
    text = msg["text"].strip()
    lg = "fr" if (msg.get("from", {}).get("language_code") or "").startswith("fr") else "en"
    if text.startswith("/start"):
        arg = text.split(maxsplit=1)[1] if " " in text else ""
        cl = {"s": "en", "f": "fr"}.get(arg[:1])
        meta = _sent_meta(int(arg[1:]), channel(cl)) if cl and arg[1:].isdigit() else None
        line = _line(meta)
        if line:
            send(storylines.story_so_far(line, _load(RUNTIME / "live.json", {}), cl),
                 {"kind": "story", "line": line["id"], "lang": cl}, chat=chat)
        else:
            send(HELLO[lg], chat=chat)
        return
    rt = msg.get("reply_to_message")
    meta = _sent_meta(rt["message_id"], chat) if rt else None
    if not rt:                # no reply: the last story opened in this chat
        meta = next((s["meta"] for s in reversed(_load(SENT_F, [])) if str(s.get("chat")) == chat
                     and s["meta"].get("line")), None)
    line = _line(meta)
    _record({"msg": rt["message_id"] if rt else 0, "chat": chat, "comment": text[:1000],
             "by": "owner" if chat == owner() else "reader"})
    if line:
        threading.Thread(target=lambda: send(storylines.answer(line, text, _load(RUNTIME / "live.json", {}), meta.get("lang")),
                                             reply_to=msg["message_id"], chat=chat), daemon=True).start()
    elif rt:                  # a reply to a note or alert: logged for the review
        telegram("setMessageReaction", chat_id=chat, message_id=msg["message_id"],
                 reaction=json.dumps([{"type": "emoji", "emoji": "👀"}]))
    else:
        send(HELLO[lg], chat=chat)


def _feedback(u):
    import storylines
    cq, msg = u.get("callback_query"), u.get("message")
    if u.get("my_chat_member"):
        return _connect_channel(u["my_chat_member"])
    if cq:
        chat = str(cq["message"]["chat"]["id"])
        if chat != owner() and not chan_lang(chat) and cq["message"]["chat"].get("type") != "private":
            return
        mid, vote = cq["message"]["message_id"], cq.get("data")
        meta = _sent_meta(mid, chat) or {}
        lg = meta.get("lang", "en")
        boss = str(cq.get("from", {}).get("id")) == owner()
        _record({"msg": mid, "chat": chat, "vote": vote, "by": "owner" if boss else "reader"})
        if vote == "more":
            telegram("answerCallbackQuery", callback_query_id=cq["id"])
            line = _line(meta)
            if line:
                send(storylines.story_so_far(line, _load(RUNTIME / "live.json", {}), chan_lang(chat) or lg),
                     reply_to=mid, chat=chat)
            return
        if not boss:          # readers: counted as signal, never steer the feed or change the shared buttons
            say = "editor" if vote in ("follow", "mute") else "reader"
            telegram("answerCallbackQuery", callback_query_id=cq["id"], text=SAID.get(lg, SAID["en"])[say])
            return
        if meta.get("line") and vote in ("follow", "mute", "off"):
            storylines.queue_action({"line": meta["line"], "do": vote, "n": meta.get("n")})
        telegram("answerCallbackQuery", callback_query_id=cq["id"], text=SAID.get(lg, SAID["en"]).get(vote, "OK"))
        taps = Counter(f.get("vote") for f in _load(FEEDBACK_F, [])
                       if f.get("msg") == mid and str(f.get("chat") or owner()) == chat and f.get("by", "owner") == "owner")
        chosen = {v for v, n in taps.items() if n % 2 and v in TOGGLES}      # a second tap undoes
        telegram("editMessageReplyMarkup", chat_id=chat, message_id=mid,
                 reply_markup=_keyboard({**meta, "_mid": mid}, chosen, chat=chat))
    elif msg and msg.get("text") and msg["chat"].get("type") == "private":
        _private(msg, str(msg["chat"]["id"]))


def _record(fb):
    with _log_lock:
        meta = _sent_meta(fb["msg"], fb.get("chat"))
        log = _load(FEEDBACK_F, [])
        log.append({"ts": int(time.time()), **fb, "meta": meta})
        _save(FEEDBACK_F, log[-2000:])
    print("FEEDBACK", fb.get("by", ""), fb.get("vote") or "comment", meta, flush=True)


def start_feedback():
    threading.Thread(target=poll_feedback, daemon=True, name="tg-feedback").start()


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- funder boost
def known_funders():
    """Personal wallets that linked backtest wallets (same-owner clusters)."""
    out = set()
    for f in ("funding.json", "funding_deep.json"):
        d = _load(DATA / f, {})
        for l in d.get("links", []):
            if not l.get("weak") and l.get("via"):
                out.add(l["via"].lower())
    return out


def funders_of(w, cache):
    c = cache.get(w)
    if c and time.time() - c["at"] < 86400:
        return c["personal"]
    import funding                              # lazy: pulls in the RPC client
    personal = set()
    for d in funding.trace_wallet(w)[:8]:
        for a in d.get("direct", []) + d.get("upstream", []) + ([d["submitter"]] if d.get("submitter") else []):
            if a == w.lower() or int(a, 16) == 0:       # self, or a mint from the zero address
                continue
            k = cache.setdefault("_kind", {}).get(a) or funding.classify(a)["kind"]
            cache["_kind"][a] = k
            if k == "personal":
                personal.add(a)
    cache[w] = {"at": time.time(), "personal": sorted(personal)}
    return cache[w]["personal"]


# ---------------------------------------------------------------- scoring
def score(data):
    """Adds 'adj' (filtered + boosted score), 'noisy', 'boost' to each wallet; returns the kept wallets."""
    markets = data["markets"]
    per_event = defaultdict(set)
    for m in markets:
        for w in m["wallets"]:
            per_event[m["event_slug"]].add(w["wallet"])
    kept = []
    for m in markets:
        m["noisy"] = len(per_event[m["event_slug"]]) >= NOISY_WALLETS
        for w in m["wallets"]:
            w["adj"], w["boost"] = w["fingerprint"], []
            if m["noisy"] and w["spent"] < NOISY_MIN_USD:
                w["adj"], w["dropped"] = 0, f"small bet in a noisy event (< ${NOISY_MIN_USD:,})"
                continue
            kept.append((m, w))

    cache, known = _load(FUND_F, {}), known_funders()
    traced = 0
    by_funder = defaultdict(list)
    for m, w in sorted(kept, key=lambda x: -x[1]["fingerprint"]):
        if w["fingerprint"] < TRACE_FROM or traced >= TRACE_MAX:
            continue
        try:
            fs = funders_of(w["wallet"], cache)
        except Exception as e:
            print("funding trace failed", w["wallet"][:10], e, flush=True)
            continue
        traced += 1
        w["funders"] = fs
        for a in fs:
            by_funder[a].append((m, w))
            if a in known:
                w["boost"].append({"pts": 15, "why": f"funded by known cluster wallet {a[:10]}"})
    _save(FUND_F, cache)
    for a, group in by_funder.items():
        if len({w["wallet"] for _, w in group}) < 2 or len(group) > 4:   # > 4 = probably a hub we didn't spot
            continue
        for m, w in group:
            same = sum(1 for m2, w2 in group if w2["wallet"] != w["wallet"] and m2["event_slug"] == m["event_slug"])
            w["boost"].append({"pts": 15 if same else 10, "why": f"shares funder {a[:10]} with "
                               f"{len(group) - 1} other flagged wallet(s){' in the same event' if same else ''}"})
    for m, w in kept:
        seen = set()
        w["boost"] = [b for b in w["boost"] if not (b["why"] in seen or seen.add(b["why"]))]
        w["adj"] = min(100, w["fingerprint"] + sum(b["pts"] for b in w["boost"]))
    return kept


def surges(data):
    out = []
    for m in data["markets"]:
        by_out = defaultdict(list)
        for w in m["wallets"]:
            if w.get("dropped") or w["age_days"] is None or w["age_days"] >= FRESH_DAYS:
                continue
            by_out[w["outcome"]].append(w)
        for outcome, ws in by_out.items():
            usd = sum(w["spent"] for w in ws)
            if len(ws) >= SURGE_WALLETS and usd >= SURGE_USD:
                out.append({"m": m, "outcome": outcome, "wallets": ws, "usd": round(usd)})
    return out


def price_of(m, outcome):
    try:
        return m["prices"][m["outcomes"].index(outcome)]
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------- paper log
def _gamma_markets(conds):
    from scan import G, get
    res = {}
    for closed in ("false", "true"):
        todo = [c for c in conds if c not in res]
        for i in range(0, len(todo), 20):
            q = urllib.parse.urlencode([("condition_ids", c) for c in todo[i:i + 20]] + [("closed", closed)])
            try:
                for mk in get(G, "/markets?" + q):
                    res[mk["conditionId"]] = mk
            except Exception as e:
                print("gamma lookup failed:", e, flush=True)
    return res


def update_paper(paper, data, now):
    live = {m["cond"]: m for m in data["markets"]}
    open_ = [p for p in paper if not p.get("resolved")]
    missing = [p["cond"] for p in open_ if p["cond"] not in live]
    extra = _gamma_markets(sorted(set(missing))) if missing else {}
    for p in open_:
        if p["cond"] in live:
            px, closed = price_of(live[p["cond"]], p["outcome"]), False
        elif p["cond"] in extra:
            mk = extra[p["cond"]]
            outs = json.loads(mk["outcomes"]) if isinstance(mk["outcomes"], str) else mk["outcomes"]
            prices = [float(x) for x in (json.loads(mk["outcomePrices"]) if isinstance(mk["outcomePrices"], str) else mk["outcomePrices"])]
            px = prices[outs.index(p["outcome"])] if p["outcome"] in outs else None
            closed = bool(mk.get("closed"))
        else:
            continue
        if px is None:
            continue
        p["latest"], p["latest_ts"] = px, now
        p["peak"] = max(p.get("peak", px), px)
        for k, sec in CHECKS.items():
            if k not in p["checks"] and now - p["ts"] >= sec:
                p["checks"][k] = px
        if closed:
            p["resolved"] = {"ts": now, "price": px, "won": px >= 0.99}
    return paper


STAKE = 100


def _value(p):
    """What a STAKE bet at the alert price is worth now: resolved price if settled, else the latest price."""
    px = p["resolved"]["price"] if p.get("resolved") else p.get("latest")
    if px is None or not p.get("price"):
        return None
    return STAKE * px / p["price"]


def scorecard(paper):
    """The honest record: every alert, what a $100 paper bet at the alert price is worth now, grouped so the
    sent alerts, the muted (shadow) ones and the election/non-election split can be compared."""
    rows = []
    for p in paper:
        v = _value(p)
        r = p.get("resolved")
        rows.append({"ts": p["ts"], "question": p["question"], "outcome": p["outcome"], "type": p["type"],
                     "score": p.get("score"), "price": p["price"], "latest": p.get("latest"), "peak": p.get("peak"),
                     "status": ("won" if r["won"] else "lost") if r else "open", "value": None if v is None else round(v, 2),
                     "election": is_election(p["question"], p.get("event_slug")), "muted": p.get("muted"),
                     "telegram": p.get("telegram"),
                     "would_mute": "election rule" if is_election(p["question"], p.get("event_slug")) and not p.get("muted") else None})

    def group(rs):
        done = [r for r in rs if r["status"] != "open"]
        vals = [r["value"] for r in rs if r["value"] is not None]
        return {"n": len(rs), "resolved": len(done), "won": sum(1 for r in done if r["status"] == "won"),
                "staked": STAKE * len(vals), "worth_now": round(sum(vals), 2),
                "pnl": round(sum(vals) - STAKE * len(vals), 2)}

    sent = [r for r in rows if not r["muted"]]
    return {"stake": STAKE, "rows": rows[::-1],
            "groups": {"all": group(rows), "sent": group(sent), "muted": group([r for r in rows if r["muted"]]),
                       "election": group([r for r in rows if r["election"]]),
                       "other": group([r for r in rows if not r["election"]])},
            "rules": {"election_alert": ELECTION_ALERT, "event_quiet_h": EVENT_QUIET // 3600}}


def paper_stats(paper):
    """Move left after our alert: cents gained per $ of max upside, at each checkpoint and at resolution."""
    paper = [p for p in paper if not p.get("muted")]
    out = {"n": len(paper), "resolved": sum(1 for p in paper if p.get("resolved"))}
    for k in list(CHECKS) + ["resolved"]:
        moves = []
        for p in paper:
            v = (p["resolved"]["price"] if p.get("resolved") else None) if k == "resolved" else p["checks"].get(k)
            if v is not None and p["price"] < 1:
                moves.append((v - p["price"]) / (1 - p["price"]))
        if moves:
            out[k] = {"n": len(moves), "avg_share_of_upside": round(sum(moves) / len(moves), 3),
                      "up": sum(1 for x in moves if x > 0)}
    return out


# ---------------------------------------------------------------- messages
FP_WHY = {"en": {"fresh": "brand-new wallet", "conviction": "big bet", "single_theme": "only bets on this topic",
                 "long_shot": "long-shot price", "split_buys": "split into several buys",
                 "warm_up": "warmed up on the topic first"},
          "fr": {"fresh": "portefeuille tout neuf", "conviction": "grosse mise", "single_theme": "ne parie que sur ce sujet",
                 "long_shot": "pari à faible cote", "split_buys": "achats fractionnés",
                 "warm_up": "s'est échauffé sur le sujet avant"}}


def lang_of(m):
    return "fr" if m.get("place") == "France" else "en"


def _pct(p, lg="en"):
    s = f"{p * 100:.1f}" if p < 0.1 else f"{p * 100:.0f}"
    return s.replace(".", ",") + " %" if lg == "fr" else s + "%"


def _usd(x, lg="en"):
    return f"{x:,.0f} $".replace(",", " ") if lg == "fr" else f"${x:,.0f}"


def _age(d, lg):
    if d is None:
        return "d'âge inconnu" if lg == "fr" else "of unknown age"
    if d < 1:
        h = max(1, round(d * 24))
        return f"créé il y a {h} h" if lg == "fr" else f"{h} hours old"
    return f"créé il y a {d:.0f} jour{'s' if d >= 2 else ''}" if lg == "fr" else f"{d:.0f} day{'s' if d >= 2 else ''} old"


def wallet_msg(m, w, lg=None):
    lg = lg or lang_of(m)
    who = _esc(w["name"] or w["pseudonym"] or w["wallet"][:10])
    now_px = price_of(m, w["outcome"])
    why = ", ".join(FP_WHY[lg].get(k, k) for k, v in sorted(w["fp_parts"].items(), key=lambda x: -x[1]) if v)
    boost = "".join(f"\n{_esc(b['why'])}" for b in w.get("boost", []))
    n = w["buys"]
    if lg == "fr":
        head = "Un gros pari inhabituel vient de tomber"
        body = (f"<b>{who}</b>, un portefeuille {_age(w['age_days'], lg)}, a misé <b>{_usd(w['spent'], lg)}</b> sur "
                f"« {_esc(w['outcome'])} » à {_pct(w['avg_price'], lg)} ({n} achat{'s' if n > 1 else ''}). "
                f"Si ça passe, il touche {_usd(w['payout_if_right'], lg)}.")
        tail = (f"Ce qui attire l'œil : {_esc(why)}.{boost}\n"
                f"<i>Score {w['adj']}/100 · cote actuelle {_pct(now_px, lg) if now_px is not None else '?'}</i>\n"
                f'<a href="{SITE}{m["event_slug"]}">Marché</a> · <a href="https://polymarket.com/profile/{w["wallet"]}">'
                f"Portefeuille</a> · le récit suit dans 2 min")
    else:
        head = "Someone just placed an unusual bet"
        body = (f"<b>{who}</b>, a wallet {_age(w['age_days'], lg)}, put <b>{_usd(w['spent'])}</b> on "
                f"“{_esc(w['outcome'])}” at {_pct(w['avg_price'])} ({n} buy{'s' if n > 1 else ''}). "
                f"If it lands, it collects {_usd(w['payout_if_right'])}.")
        tail = (f"What stands out: {_esc(why)}.{boost}\n"
                f"<i>Score {w['adj']}/100 · now at {_pct(now_px) if now_px is not None else '?'}</i>\n"
                f'<a href="{SITE}{m["event_slug"]}">Market</a> · <a href="https://polymarket.com/profile/{w["wallet"]}">'
                f"Wallet</a> · the story follows in 2 min")
    return f"🚨 <b>{head}</b>\n<i>{_esc(m['question'])}</i>\n\n{body}\n\n{tail}"


def surge_msg(s, lg=None):
    m = s["m"]
    lg = lg or lang_of(m)
    k = len(s["wallets"])
    names = ", ".join(_esc(w["name"] or w["pseudonym"] or w["wallet"][:8]) for w in s["wallets"][:5])
    px = _pct(price_of(m, s["outcome"]) or 0, lg)
    if lg == "fr":
        return (f"🌊 <b>{k} nouveaux portefeuilles misent sur le même pari</b>\n<i>{_esc(m['question'])}</i>\n\n"
                f"En 48 h, {_usd(s['usd'], lg)} sur « {_esc(s['outcome'])} », tous depuis des portefeuilles de moins de "
                f"{FRESH_DAYS} jours. Cote actuelle : {px}.\n<i>{names}</i>\n"
                f'<a href="{SITE}{m["event_slug"]}">Marché</a> · le récit suit dans 2 min')
    return (f"🌊 <b>{k} new wallets piled into the same bet</b>\n<i>{_esc(m['question'])}</i>\n\n"
            f"{_usd(s['usd'])} on “{_esc(s['outcome'])}” in 48 hours, all from wallets under {FRESH_DAYS} days old. "
            f"Now at {px}.\n<i>{names}</i>\n"
            f'<a href="{SITE}{m["event_slug"]}">Market</a> · the story follows in 2 min')


# ---------------------------------------------------------------- briefs after alerts
VERDICT_LINE = {"en": {"money without news": "The money came with no news to explain it.",
                       "money ahead of news": "The money came before the news.",
                       "money followed news": "The money followed the news.", "mixed": "Some money came before the news, some after.",
                       "open": "The money came on a busy news day, so it may just be following the news.",
                       "unclear": "No clear pattern yet."},
                "fr": {"money without news": "L'argent est arrivé sans aucune nouvelle pour l'expliquer.",
                       "money ahead of news": "L'argent est arrivé avant la nouvelle.",
                       "money followed news": "L'argent a suivi la nouvelle.",
                       "mixed": "Une partie de l'argent avant la nouvelle, une partie après.",
                       "open": "L'argent est arrivé un jour chargé en nouvelles : il suit peut-être juste l'actualité.",
                       "unclear": "Pas de schéma clair pour l'instant."}}


def brief_msg(rep, url):
    lg = rep.get("lang", "en")
    v = rep["verdict"]
    lines = "".join(f"\n• {_esc(b['when'])} · {_esc(b['text'][:220])}" for b in rep["moments"][-6:])
    summary = "" if rep["summary"].strip() == v["why"].strip() else f"{_esc(rep['summary'])}\n"
    head = "Ce qui s'est passé (UTC)" if lg == "fr" else "What happened (UTC)"
    full = "Le récit complet" if lg == "fr" else "Full story"
    return (f"📰 <b>{_esc(rep['title'])}</b>\n{summary}\n"
            f"<b>{VERDICT_LINE[lg].get(v['label'], '')}</b> <i>{_esc(v['why'])}</i>\n"
            f"\n<b>{head}</b>{lines}\n\n"
            f'<a href="{url}">{full}</a>')


def make_brief(m, outcome, wallets, notify=True):
    import brief
    import story
    st = story.from_live(m, wallets, outcome)
    rep = brief.write(st, os.environ.get("STORY_WRITER", "local"), lang="en")
    name = f"{m['cond'][:12]}-{int(time.time())}"
    story.save(name, st, rep)
    url = f"{STORY_BASE}/stories/{name}.html"
    def build(lg):
        if lg == "en":
            return brief_msg(rep, url)
        import tr
        bs = rep["moments"][-6:]
        out = tr.translate([rep["title"], rep["summary"], rep["verdict"]["why"]] + [b["text"] for b in bs], lg)
        fr = {**rep, "lang": lg, "title": out[0], "summary": out[1], "verdict": {**rep["verdict"], "why": out[2]},
              "moments": [{**b, "text": t} for b, t in zip(bs, out[3:])]}
        return brief_msg(fr, url)
    sent = publish(build, {"kind": "brief", "cond": m["cond"], "story": name, "lang": lang_of(m)}) if notify else False
    print(f"BRIEF {m['question'][:60]} -> {url} telegram={sent}", flush=True)
    return url


def _brief_worker():
    while True:
        m, outcome, wallets = _jobs.get()
        try:
            make_brief(m, outcome, wallets)
        except Exception as e:
            print("brief failed:", m.get("question", "")[:60], e, flush=True)
        finally:
            _jobs.task_done()


def queue_brief(m, outcome, wallets):
    """One at a time in the background: the scan loop never waits for a brief."""
    if not _worker:
        _worker.append(threading.Thread(target=_brief_worker, daemon=True, name="briefs"))
        _worker[0].start()
    _jobs.put((m, outcome, wallets))


# ---------------------------------------------------------------- main hook
def process(data, notify=True):
    now = int(time.time())
    state = _load(STATE_F, {"sent": {}})
    paper = _load(PAPER_F, [])
    kept = score(data)
    new = []
    for m, w in kept:
        if w["adj"] < ALERT:
            continue
        key = f"w:{w['wallet']}:{m['cond']}"
        prev = state["sent"].get(key)
        if prev and w["spent"] < 2 * prev["spent"]:          # re-alert only if the position doubled
            continue
        state["sent"][key] = {"ts": now, "spent": w["spent"]}
        new.append(("wallet", m, w["outcome"], (lambda lg, m=m, w=w: wallet_msg(m, w, lg)),
                    {"wallet": w["wallet"], "score": w["adj"], "spent": w["spent"], "_wallets": [w],
                     "_boosts": w.get("boost") or []}))
    for s in surges(data):
        m = s["m"]
        key = f"s:{m['cond']}:{s['outcome']}"
        prev = state["sent"].get(key)
        if prev and len(s["wallets"]) < prev["n"] + 2:
            continue
        state["sent"][key] = {"ts": now, "n": len(s["wallets"])}
        new.append(("surge", m, s["outcome"], (lambda lg, s=s: surge_msg(s, lg)), {"wallets": len(s["wallets"]), "usd": s["usd"],
                                                              "_wallets": s["wallets"], "_boosts": []}))

    briefs = {}
    for kind, m, outcome, text, info in new:
        ws, boosts = info.pop("_wallets"), info.pop("_boosts")
        px = price_of(m, outcome)
        muted = mute_reason(kind, m, info, boosts, paper, now)
        if muted:
            sent = False
        else:
            b = briefs.setdefault((m["cond"], outcome), (m, outcome, {}))
            for w in ws:
                b[2][w["wallet"]] = w
            sent = publish(text, {"kind": kind, "cond": m["cond"], "lang": lang_of(m), **info}) if notify else False
        paper.append({"id": f"{kind}-{m['cond'][:10]}-{now}", "type": kind, "ts": now, "cond": m["cond"],
                      "question": m["question"], "event_slug": m["event_slug"], "place": m["place"], "outcome": outcome,
                      "price": px, "checks": {}, "telegram": sent, **info, **({"muted": muted} if muted else {})})
        print(f"{'MUTED' if muted else 'ALERT'} {kind} {m['question'][:60]} {outcome} @ {px} telegram={sent}"
              f"{' (' + muted + ')' if muted else ''}", flush=True)
    if notify and os.environ.get("STORY_WRITER", "local") != "off":
        for m, outcome, ws in briefs.values():
            queue_brief(m, outcome, list(ws.values()))
    paper = update_paper(paper, data, now)
    # forget dedupe keys after 14 days
    state["sent"] = {k: v for k, v in state["sent"].items() if now - v["ts"] < 14 * 86400}
    _save(STATE_F, state)
    _save(PAPER_F, paper)
    data["alerts_new"] = sum(1 for p in paper[-len(new):] if not p.get("muted")) if new else 0
    return new


def brief(data, paper=None):
    """Short morning brief: top 3 hot markets, wallets on watch, alerts of the last 24h."""
    paper = paper if paper is not None else _load(PAPER_F, [])
    now = int(time.time())
    ms = data.get("markets", [])
    hot, seen = [], set()
    for m in ms:                                   # top 3, one per place
        k = m["place"] or m["event_slug"]
        if k in seen:
            continue
        seen.add(k)
        hot.append({"question": m["question"], "place": m["place"], "heat": m["heat"], "slug": m["event_slug"],
                    "top": max([w.get("adj", w["fingerprint"]) for w in m["wallets"]] or [0])})
        if len(hot) == 3:
            break
    watch = sorted(({"wallet": w["wallet"], "name": w["name"] or w["pseudonym"], "score": w.get("adj", w["fingerprint"]),
                     "question": m["question"], "spent": w["spent"]}
                    for m in ms for w in m["wallets"] if WATCH <= w.get("adj", w["fingerprint"]) < ALERT),
                   key=lambda x: -x["score"])
    alerts = [p for p in paper if now - p["ts"] < 86400 and not p.get("muted")]

    def short(q):
        q = q.rstrip("?")
        return q if len(q) <= 60 else q[:57].rsplit(" ", 1)[0] + "…"

    places = []
    for h in hot:
        p = h["place"] or short(h["question"])
        if p not in places:
            places.append(p)
    line = "Polymarket: "
    if alerts:
        a = alerts[-1]
        line += (f"{len(alerts)} alert{'s' if len(alerts) > 1 else ''} in the last day, latest on "
                 f"{short(a['question'])}. ")
    else:
        line += "no alerts overnight. "
    if places:
        line += f"Hottest: {', '.join(places[:3])}. "
    line += f"{len(watch)} wallet{'s' if len(watch) != 1 else ''} on watch" + (
        f", top one scores {watch[0]['score']}." if watch else ".")
    return {"generated": data.get("generated"), "line": line, "hot": hot, "watch": watch[:10], "n_watch": len(watch),
            "alerts": alerts[-10:], "paper": paper_stats(paper)}


if __name__ == "__main__":
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if "--chat-id" in sys.argv:
        r = telegram("getUpdates")
        if not r:
            sys.exit("TELEGRAM_BOT_TOKEN missing or invalid")
        chats = {(u.get("message") or u.get("my_chat_member") or {}).get("chat", {}).get("id"): (u.get("message") or {}).get("chat", {}).get("first_name") for u in r.get("result", [])}
        print(chats or "no messages yet: send /start to your bot, then run this again")
    elif "--brief" in sys.argv and len(sys.argv) > 2 and sys.argv[2].startswith("0x"):
        # python alerts.py --brief <condition>  -> brief of a live market's top wallets, sent to Telegram
        d = _load(RUNTIME / "live.json", {"markets": []})
        m = next(x for x in d["markets"] if x["cond"].startswith(sys.argv[2]))
        ws = m["wallets"][:3]
        print(make_brief(m, ws[0]["outcome"] if ws else m["outcomes"][0], ws, notify="--no-send" not in sys.argv))
    elif "--say" in sys.argv:
        # python alerts.py --say note.txt  -> send that text (the weekly review's "what I changed" note)
        txt = Path(sys.argv[sys.argv.index("--say") + 1]).read_text(encoding="utf-8").strip()
        print("sent" if txt and send(txt, {"kind": "review"}) else "not sent")
    elif "--test" in sys.argv:
        print("sent" if send("✅ Polymarket Watch is connected. Alerts (score ≥ 70, fresh-money surges) will land here.") else "not sent (check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
    else:
        d = _load(RUNTIME / "live.json", None)
        if not d:
            sys.exit("no live.json yet: run python live.py")
        if "--brief" not in sys.argv:
            new = process(d, notify="--no-send" not in sys.argv)
            print(f"{len(new)} new alert(s)")
        print(brief(d)["line"])
