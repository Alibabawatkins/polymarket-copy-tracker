#!/usr/bin/env python3
"""Polymarket copy tracker: watch top traders' wallets and email their new moves.

Each run (GitHub Actions) it:
  1. picks the wallets to follow (top of the leaderboard, or config.json "wallets"),
  2. pulls each wallet's trades since the last run from Polymarket's public data API,
  3. labels them OPEN / ADD / TRIM / EXIT and emails one digest if there are any.
A wallet seen for the first time is only recorded (no alerts), so a new list
doesn't flood the inbox with old positions.

Usage:
    python tracker.py              # check and email
    python tracker.py --dry-run    # check and print, no email, state still saved
Emailing needs two environment variables (GitHub secrets): ALERT_EMAIL (the Gmail
address that sends and receives) and GMAIL_APP_PASSWORD. Standard library only.
"""
from __future__ import annotations

import argparse
import collections
import html
import json
import os
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import paper

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
STATE = ROOT / "state" / "state.json"
PAPER = ROOT / "state" / "paper.json"
SITE = ROOT / "_site"  # built each run, not committed
API = "https://data-api.polymarket.com/v2"  # v1 retired 2026-11-02
GAMMA = "https://gamma-api.polymarket.com"  # market categories
FOOTER = "Research only, not financial advice. Copying a trade later than the trader may get a worse price."


def get(path: str, **params) -> object:
    """One GET against Data API v2; returns the `data` payload."""
    return fetch(path, **params)["data"]


def get_all(path: str, stop=None, max_pages: int = 10, **params) -> list:
    """Follow v2 cursors until done, `stop(row)` is true, or max_pages."""
    rows, cursor = [], None
    for _ in range(max_pages):
        body = fetch(path, **params, **({"cursor": cursor} if cursor else {}))
        page = body.get("data") or []
        for r in page:
            if stop and stop(r):
                return rows
            rows.append(r)
        cursor = (body.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    return rows


def fetch(path: str, **params) -> dict:
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "copy-tracker/0.1", "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:  # network blip or rate limit: back off and retry
            if attempt == 2 or "HTTP Error 4" in str(e) and "429" not in str(e):  # 4xx won't fix itself
                raise RuntimeError(f"{path}: {e}") from e
            time.sleep(3 * (attempt + 1))


def load(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def pick_wallets(cfg: dict, state: dict) -> dict[str, str]:
    """Return {address: display name}."""
    if cfg.get("mode") == "wallets":
        return {w.lower(): w[:6] + "…" + w[-4:] for w in cfg.get("wallets", [])}
    lb = cfg["leaderboard"]
    cached = state.get("leaderboard", {})
    age_days = (time.time() - cached.get("fetched", 0)) / 86400
    cap = cfg.get("max_month_volume")
    if cached.get("wallets") and cached.get("cap") == cap and age_days < lb.get("refresh_days", 7):
        return cached["wallets"]
    rows = get("/leaderboard", category="OVERALL", timePeriod=lb["timePeriod"],
               orderBy=lb["orderBy"], limit=lb["limit"]) or []
    wallets = {}
    for r in rows[: lb["limit"]]:
        if cap and float(r.get("volume") or 0) > cap:
            continue  # very high volume: likely a bot
        addr = (r.get("user_id") or r.get("proxy_wallet") or "").lower()
        if addr.startswith("0x"):
            nm = r.get("user_name") or ""
            wallets[addr] = nm if nm and not nm.lower().startswith("0x") else addr[:6] + "…" + addr[-4:]
    if not wallets:
        raise RuntimeError("leaderboard returned no wallets")
    state["leaderboard"] = {"cap": cap, "fetched": int(time.time()), "wallets": wallets}
    return wallets


def positions(addr: str, conditions: list[str]) -> dict[str, float]:
    """Open shares per token_id, only in the given markets (API takes 20 per call)."""
    out: dict[str, float] = {}
    for i in range(0, len(conditions), 20):
        rows = get_all("/positions", user=addr, condition=",".join(conditions[i:i + 20]), limit=500)
        out.update({p["token_id"]: float(p.get("current_size") or 0) for p in rows if p.get("token_id")})
    return out


def new_trades(addr: str, since: int) -> list[dict]:
    """Trades newer than `since` (unix seconds), newest first."""
    return get_all("/activity", stop=lambda t: int(t.get("timestamp", 0)) <= since,
                   user=addr, type="TRADE", limit=500, sortBy="TIMESTAMP", sortDirection="DESC")


def group_trades(trades: list[dict]) -> dict[tuple, dict]:
    """Sum a wallet's new trades per (token_id, side)."""
    groups: dict[tuple, dict] = {}
    for t in trades:
        key = (t.get("token_id"), t.get("side"))
        g = groups.setdefault(key, {"usd": 0.0, "shares": 0.0, "t": t, "last": 0})
        g["usd"] += float(t.get("usdc_size") or 0)
        g["shares"] += float(t.get("size") or 0)
        g["last"] = max(g["last"], int(t.get("timestamp", 0)))
    return groups


_tags: dict[str, set] = {}


def event_tags(slug: str) -> set:
    """Polymarket's category tags for an event, e.g. {"sports", "soccer"}."""
    if slug not in _tags:
        req = urllib.request.Request(f"{GAMMA}/events?{urllib.parse.urlencode({'slug': slug})}",
                                     headers={"User-Agent": "copy-tracker/0.1"})
        with urllib.request.urlopen(req, timeout=30) as r:  # a failure skips the wallet, so it's retried next run
            events = json.load(r)
        _tags[slug] = {t.get("slug") for e in events for t in e.get("tags") or []}
    return _tags[slug]


def in_category(trade: dict, wanted: list[str]) -> bool:
    return not wanted or bool(event_tags(trade.get("event_slug") or "") & set(wanted))


def candidates(addr: str, name: str, trades: list[dict], cfg: dict) -> list[dict]:
    """This trader's new sports buys worth at least min_usd (net of anything sold again)."""
    groups = group_trades(trades)
    out = []
    for (token, side), g in groups.items():
        sold = groups.get((token, "SELL"), {}).get("shares", 0)
        if side != "BUY" or g["usd"] < cfg.get("min_usd", 0) or g["shares"] <= sold:
            continue
        t = g["t"]
        if not (t.get("condition_id") and in_category(t, cfg.get("tags", []))):
            continue
        out.append({"wallet": addr, "name": name, "token": token, "condition": t["condition_id"],
                    "usd": g["usd"], "price": g["usd"] / g["shares"], "when": g["last"],
                    "market": t.get("title", "?"), "outcome": t.get("outcome", "?"),
                    "link": f"https://polymarket.com/event/{t['event_slug']}" if t.get("event_slug") else ""})
    return out


def clock(t: float) -> str:
    return datetime.fromtimestamp(t, ZoneInfo("America/New_York")).strftime("%a %b %-d, %-I:%M %p ET")


def times(p: dict, sold_at: int | None = None) -> str:
    """'Game starts ... · They bet ... · They sold ...', leaving out what we don't know."""
    out = []
    if p.get("starts"):
        start = datetime.fromisoformat(p["starts"].replace("Z", "+00:00")).timestamp()
        out.append(("Game started " if start < time.time() else "Game starts ") + clock(start))
    if p.get("bet_at"):
        out.append("They bet " + clock(p["bet_at"]))
    if sold_at:
        out.append("They sold " + clock(sold_at))
    return " · ".join(out)


def last_sale(p: dict) -> int | None:
    """Time of the most recent sell of this side by a trader we copied."""
    found = []
    for wallet in p["traders"]:
        try:
            rows = get("/activity", user=wallet, type="TRADE", limit=100,
                       sortBy="TIMESTAMP", sortDirection="DESC") or []
        except Exception:
            continue
        found += [int(t["timestamp"]) for t in rows
                  if t.get("side") == "SELL" and t.get("token_id") == p["token"]
                  and int(t["timestamp"]) >= p["opened"] - 3600]
    return max(found, default=None)


def line(kind: str, p: dict, detail: str, sold_at: int | None = None) -> dict:
    return {"times": times(p, sold_at), "kind": kind, "market": p["market"], "outcome": p["outcome"], "link": p["link"], "detail": detail}


def who(p: dict) -> str:
    return ", ".join(t["name"] for t in p["traders"].values())


def settle(book: dict, events: list) -> None:
    for key, p in list(book["positions"].items()):
        try:
            value = paper.settlement(p["condition"], p["token"])
        except Exception as e:
            print(f"result check failed {p['market']}: {e}", file=sys.stderr)
            continue
        if value is None:
            continue
        show = paper.real(p)
        profit = paper.sell(book, key, value, 1.0)
        if show:
            events.append(line("WON" if value == 1 else "LOST" if value == 0 else "VOID", p, f"{profit:+,.2f}"))


def mirror(book: dict, holdings: dict, cfg: dict, events: list) -> None:
    """Sell or add in step with the traders we copied."""
    for key, p in list(book["positions"].items()):
        if any((w, p["condition"]) not in holdings for w in p["traders"]):
            continue  # lookup failed; try again next run
        now = sum(holdings[(w, p["condition"])].get(p["token"], 0) for w in p["traders"])
        change = (now - p["held"]) / p["held"]
        if abs(change) < 0.02:
            continue
        try:
            bid, ask = paper.quote(p["token"])
            if change < 0:
                if bid is None:
                    continue
                fraction = 1.0 if now < p["held"] * 0.02 else -change
                profit = paper.sell(book, key, bid, fraction)
                text = (f"{who(p)} got out; sold all at {bid * 100:.0f}¢ ({profit:+,.2f})" if fraction == 1
                        else f"{who(p)} sold {fraction:.0%}; we did too at {bid * 100:.0f}¢")
                if paper.real(p):
                    events.append(line("SELL", p, text, last_sale(p)))
            elif ask is not None:
                size = cfg["stake"][p["tier"]]
                spent = paper.buy(book, p, min(size * change, 2 * size - p["invested"]), ask)
                if spent and paper.real(p):
                    events.append(line("ADD", p, f"{who(p)} added; {units(spent, cfg['unit'])} more at {ask * 100:.0f}¢"))
            p["held"] = now
        except Exception as e:
            print(f"mirror failed {p['market']}: {e}", file=sys.stderr)


def pick(book: dict, cands: list, holdings: dict, history: dict, cfg: dict, events: list) -> None:
    """Filter the new buys, rank them and paper-buy them."""
    skipped: collections.Counter = collections.Counter()
    by_market: dict[str, dict] = {}
    for c in cands:
        by_market.setdefault(c["condition"], {}).setdefault(c["token"], []).append(c)
    for condition, sides in by_market.items():
        held_sides = {p["token"] for p in book["positions"].values() if p["condition"] == condition}
        if len(set(sides) | held_sides) > 1:
            skipped["traders disagree"] += 1
            continue
        token, buys = next(iter(sides.items()))
        old = book["positions"].get(token)
        traders = dict(old["traders"]) if old else {}
        fresh = [c for c in buys if c["wallet"] not in traders]
        if not fresh:
            continue  # more from a trader we already copy: mirror() handles it
        added = 0.0
        hedged = False
        for c in fresh:
            owns = holdings.get((c["wallet"], condition), {})
            hedged = hedged or len([t for t, n in owns.items() if n > 1]) > 1
            added += owns.get(token, 0)
            traders[c["wallet"]] = {"name": c["name"]}
        if hedged or added <= 0:
            skipped["holds both sides" if hedged else "already sold out"] += 1
            continue
        try:
            if paper.settlement(condition, token) is not None:
                skipped["market already over"] += 1
                continue
            ask = paper.quote(token)[1]
            c = max(fresh, key=lambda x: x["usd"])
            if ask is None or ask < cfg["min_price"]:
                skipped["longshot or no sellers"] += 1
                continue
            if not old and ask - c["price"] > cfg["max_chase"]:
                skipped["price ran away"] += 1
                continue
            usual = paper.typical_bet(history.get(c["wallet"], []))
            tier, why = paper.rank(len(traders), c["usd"] / usual if usual else 0,
                                   [paper.record(book, w) for w in traders])
            if old and (paper.real(old) or tier == "OTHER"):
                old["traders"], old["held"] = traders, old["held"] + added
                if paper.real(old) and tier == "STRONG" and old["tier"] != "STRONG":
                    old["tier"] = "STRONG"
                    paper.buy(book, old, cfg["stake"]["STRONG"] - old["invested"], ask)
                    events.append(line("STRONG", old, f"{why} ({who(old)}); topped up at {ask * 100:.0f}¢"))
                continue
            p = {"token": token, "condition": condition, "market": c["market"], "outcome": c["outcome"],
                 "link": c["link"], "tier": tier, "traders": traders, "shares": 0.0, "invested": 0.0,
                 "proceeds": 0.0, "entry": ask, "held": added + (old["held"] if old else 0),
                 "opened": int(time.time()), "bet_at": c["when"], "starts": paper.start_time(condition)}
            spent = paper.buy(book, p, cfg["stake"][tier], ask)
            if not spent:
                print(f"no cash left for {tier}: {c['market']}")
                continue
            if old:  # a side-test pick that just became stronger
                del book["positions"][token]
            book["positions"][token] = p
            if paper.real(p):
                events.append(line(tier, p, f"{units(spent, cfg['unit'])} at {ask * 100:.0f}¢ (they paid "
                                            f"{c['price'] * 100:.0f}¢) · {why} · {who(p)}"))
        except Exception as e:
            print(f"pick failed {buys[0]['market']}: {e}", file=sys.stderr)
    if skipped:
        print("skipped:", dict(skipped))


def units(usd: float, unit: float) -> str:
    n = round(usd / unit, 1)
    return f"{n:g} unit{'' if n == 1 else 's'} (${usd:,.0f})"


def write_page(book: dict, value: float, unit: float) -> None:
    """The phone page: web/index.html plus this run's data, published by the workflow."""
    order = {"STRONG": 0, "GOOD": 1}
    rows = sorted((p for p in book["positions"].values() if paper.real(p)),
                  key=lambda p: (order[p["tier"]], -p["opened"]))
    data = {"value": value, "start": book["start"], "unit": unit, "updated": clock(time.time()),
            "open": [{"tier": p["tier"], "market": p["market"], "outcome": p["outcome"], "link": p["link"],
                      "detail": f"{units(p['invested'], unit)} at {p['entry'] * 100:.0f}¢ · {who(p)}",
                      "times": times(p)} for p in rows],
            "log": book.get("log", [])[:40]}
    SITE.mkdir(exist_ok=True)
    (SITE / "data.json").write_text(json.dumps(data))
    (SITE / "index.html").write_text((ROOT / "web" / "index.html").read_text())


def email_body(events: list, footer_lines: list) -> tuple[str, str]:
    color = {"STRONG": "#0a7d32", "GOOD": "#0b57d0", "ADD": "#0a7d32", "SELL": "#b26a00",
             "WON": "#0a7d32", "LOST": "#b3261e", "VOID": "#777"}
    order = list(color)
    rows, text = [], []
    for e in sorted(events, key=lambda e: order.index(e["kind"])):
        market = html.escape(e["market"])
        if e["link"]:
            market = f'<a href="{e["link"]}" style="color:#0b57d0;">{market}</a>'
        rows.append(f'<div style="padding:10px 0;border-bottom:1px solid #e3e3e3;">'
                    f'<b style="color:{color[e["kind"]]};">{e["kind"]}</b> · {market}<br>'
                    f'<b>{html.escape(e["outcome"])}</b> · {html.escape(e["detail"])}<br>'
                    f'<span style="color:#777;font-size:12px;">{html.escape(e["times"])}</span></div>')
        text.append(f'{e["kind"]} {e["market"]} / {e["outcome"]}: {e["detail"]}. {e["times"]}')
    foot = "".join(f"<br>{html.escape(x)}" for x in footer_lines)
    page = ('<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px;max-width:640px;">'
            + "".join(rows) + f'<p>{foot}</p><p style="color:#777;font-size:12px;">{FOOTER}</p></div>')
    return "\n".join(text + footer_lines), page


def send(subject: str, text: str, page: str) -> None:
    to, pw = os.environ.get("ALERT_EMAIL"), os.environ.get("GMAIL_APP_PASSWORD")
    if not (to and pw):
        raise RuntimeError("ALERT_EMAIL and GMAIL_APP_PASSWORD must both be set")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(page, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(to, pw)
        s.send_message(msg)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print only; nothing saved or emailed")
    ap.add_argument("--test-email", action="store_true")
    ap.add_argument("--report", action="store_true", help="send the results summary now")
    args = ap.parse_args()
    if args.test_email:  # checks the Gmail login; state is untouched
        send("Polymarket: test email", "Test from your bet copier", "<p>Test from your bet copier</p>")
        print("test email sent")
        return 0
    cfg = load(CONFIG, {})
    state = load(STATE, {})
    pcfg = cfg["paper"]
    book = load(PAPER, {}) or paper.new_book(pcfg)
    seen = state.setdefault("wallets", {})
    wallets = pick_wallets(cfg, state)
    copied = {w: t["name"] for p in book["positions"].values() for w, t in p["traders"].items()}
    cands, history, events, failed = [], {}, [], 0
    settle(book, events)
    for addr, name in wallets.items():
        try:
            w = seen.get(addr)
            if w is None:  # first sighting: record only
                last = get("/activity", user=addr, type="TRADE", limit=1, sortBy="TIMESTAMP", sortDirection="DESC") or []
                seen[addr] = {"name": name, "last_ts": int(last[0]["timestamp"]) if last else int(time.time())}
                continue
            trades = new_trades(addr, w["last_ts"])
            found = candidates(addr, name, trades, cfg)
            if found:
                history[addr] = get("/activity", user=addr, type="TRADE", limit=500,
                                    sortBy="TIMESTAMP", sortDirection="DESC") or []
                cands += found
            if trades:
                w["last_ts"] = max(int(t["timestamp"]) for t in trades)
            w["name"] = name
        except Exception as e:  # one bad wallet must not stop the rest
            failed += 1
            print(f"skip {name}: {e}", file=sys.stderr)

    # What each relevant trader holds right now, in the markets we care about.
    wanted: dict[str, set] = {}
    for c in cands:
        wanted.setdefault(c["wallet"], set()).add(c["condition"])
    for p in book["positions"].values():
        for w in p["traders"]:  # includes traders who have since left the leaderboard
            wanted.setdefault(w, set()).add(p["condition"])
    holdings: dict[tuple, dict] = {}
    for addr, conds in wanted.items():
        try:
            conds = sorted(conds)
            rows = []
            for i in range(0, len(conds), 20):
                rows += get_all("/positions", user=addr, condition=",".join(conds[i:i + 20]), limit=500)
            for cond in conds:
                holdings[(addr, cond)] = {}
            for r in rows:
                cond = r.get("condition_id")
                if (addr, cond) in holdings:
                    holdings[(addr, cond)][r.get("token_id")] = float(r.get("current_size") or 0)
        except Exception as e:
            print(f"holdings failed {copied.get(addr, addr[:8])}: {e}", file=sys.stderr)

    mirror(book, holdings, pcfg, events)
    pick(book, cands, holdings, history, pcfg, events)

    ny = datetime.now(ZoneInfo("America/New_York"))
    due = args.report or (ny.hour >= 20 and book["report_day"] != ny.date().isoformat())
    head, lines, value = paper.summary(book)
    print(f"{len(wallets)} wallets, {failed} failed, {len(cands)} buys seen, {len(book['positions'])} open, "
          f"{len(book['closed'])} finished, {len(events)} updates")
    for e in events:
        print(f"  {e['kind']:6} {e['market']} / {e['outcome']}: {e['detail']}")
    print(head)
    if args.dry_run:
        return 1 if failed == len(wallets) else 0
    if due:
        book["report_day"] = ny.date().isoformat()
    book["log"] = (events + book.get("log", []))[:100]
    write_page(book, value, pcfg["unit"])
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True))
    PAPER.write_text(json.dumps(book, indent=1, sort_keys=True))
    if events or due:
        strong = sum(1 for e in events if e["kind"] == "STRONG")
        subject = (f"Polymarket daily results: {head}" if due else
                   f"Polymarket paper test: {len(events)} update(s)" + (f", {strong} STRONG" if strong else ""))
        send(subject, *email_body(events, [head] + (lines if due else [])))
        print("emailed")
    return 1 if failed == len(wallets) else 0


if __name__ == "__main__":
    sys.exit(main())
