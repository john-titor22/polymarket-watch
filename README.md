# Polymarket Watch

An investigator for insider-looking bets on Polymarket. It scores the wallets that buy long shots on world-event markets, traces where their money came from on Polygon, and writes up what it finds. A local model writes the sentences; code decides every fact.

Observe only: nothing here trades. Everything it reads is public (Polymarket Data API, Gamma, CLOB price history, public Polygon RPC, Etherscan V2 free tier).

**Track record (updated hourly):** https://homeserver.tail923c58.ts.net/pilot/record/: every alert it has raised, as a $100 paper bet at the alert price, wins and losses.

## What it found

- **Backtest on solved cases.** It ranks the Maduro-raid wallet (later charged by the DOJ) first, at 95/100. A replica of an open-source tracker's rules, run on the same trades, missed it.
- **Funding links.** Two wallets that bet on a Nobel Prize leak were paid by the same personal wallet two hops up. On the Iran strike (28 Feb 2026) it flagged 5 wallets, matching the fresh-wallet cluster Bubblemaps reported.
- **Live (since mid-November 2026).** The first 4 alerts that resolved were all election long shots, and all lost. That changed the rules: an election alert now needs a score of 90+ and a funding link, one event gets one alert per 72 h, and muted alerts are still logged so the track record shows whether muting them was right. The rule was written after seeing those losses, so it is untested on new data until new alerts resolve.

## How it works

```
markets (Gamma)  ->  trades >= $50 (Data API v2)  ->  wallet profiles  ->  fingerprint score
                                                                      ->  funding trace (Polygon, up to 3 hops)
score >= 70 or a fresh-money surge  ->  filters (noisy event, election rule, one alert per event)
                                    ->  Telegram alert + paper log  ->  re-priced at +1h, +6h, +24h, +72h, resolution
                                    ->  brief: code picks the 5-8 key moments, the local model writes them up
```

**Fingerprint** (`live.py`, `scan.py`): brand-new wallet, one theme only, long-shot price, big bet for its size, buys split into pieces, warm-up bets on the topic first. Each trait is readable, so every score can be explained.

**Funding** (`funding.py`, `deep.py`, `chain.py`): decodes each deposit on Polygon to find who paid for the wallet and how long before the bet. Exchanges, relayers and hub wallets are recognised and not followed.

**Writing** (`brief.py`, `story.py`, `local_writer.py`): code builds the timeline (news, price moves, flagged buys, the event) and picks the moments. A small local model (Qwen 2.5 7B on Ollama, CPU only) writes the sentences. Any sentence with a number or name that isn't in the data is rejected and rewritten.

**News storylines** (`storylines.py`, `newsq.py`, `evolve.py`): follows the news behind the hottest markets, posts only real new chapters (max 3 a day plus a morning digest, English and French), and adjusts its own search terms every day from the chapters readers kept.

**Self-review** (`review.py`, `weekly_review.py`, `health.py`): readers' 👍/👎 taps and replies are logged. A weekly review reads them and proposes rule changes, which are validated before they ship. A watchdog checks every part every 15 minutes and messages when one stops.

**Server** (`serve.py`): a 3D globe of live markets and bets (`web/globe.html`), `/record` (track record), and JSON at `/api/live`, `/api/paper`, `/api/scorecard`, `/api/brief`.

## Run it

```sh
docker compose up -d --build        # http://127.0.0.1:4370
python scan.py                      # the backtest on the solved cases
python alerts.py --test             # needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env
```

Optional `.env` (see the compose file): `ETHERSCAN_API_KEY` for the deep funding traces, `TELEGRAM_*` for alerts, `STORY_WRITER=off|local`.

## On naming people

Wallets are shown by address and score only. Nothing here says who owns a wallet; a high score means "this pattern looks like the solved cases", not "this person traded on secret information".

Built by Youssef Benghazala, directing Claude Code, and checking its work.
