"""Paper test: pretend-copies the followed traders with a $1,000 bankroll. No real money.

STRONG and GOOD picks use the bankroll. OTHER picks are tracked on the side with a
small pretend stake, so the test can show whether the ranking is worth anything.
We then mirror what those traders do: sell when they sell, add when they add,
otherwise hold until the market settles.
"""
from __future__ import annotations

import json
import statistics
import time
import urllib.parse
import urllib.request

CLOB = "https://clob.polymarket.com"  # order book and results


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "copy-tracker/0.2"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def quote(token: str) -> tuple[float | None, float | None]:
    """(price we could sell at, price we could buy at) right now."""
    b = _get(f"{CLOB}/book?{urllib.parse.urlencode({'token_id': token})}")
    bids = [float(x["price"]) for x in b.get("bids") or []]
    asks = [float(x["price"]) for x in b.get("asks") or []]
    return (max(bids) if bids else None), (min(asks) if asks else None)


def settlement(condition: str, token: str) -> float | None:
    """1.0 won, 0.0 lost, 0.5 voided, None while still open."""
    m = _get(f"{CLOB}/markets/{condition}")
    if not m.get("closed"):
        return None
    tokens = m.get("tokens") or []
    if any(t.get("winner") for t in tokens):
        return 1.0 if any(t.get("winner") and t.get("token_id") == token for t in tokens) else 0.0
    if tokens and all(abs(float(t.get("price") or 0) - 0.5) < 0.01 for t in tokens):
        return 0.5
    return None


def start_time(condition: str) -> str | None:
    """When the game starts (ISO, UTC), if Polymarket lists it."""
    return _get(f"{CLOB}/markets/{condition}").get("game_start_time")


def new_book(cfg: dict) -> dict:
    return {"start": cfg["bankroll"], "cash": cfg["bankroll"], "positions": {}, "closed": [],
            "since": int(time.time()), "report_day": ""}


def real(pos: dict) -> bool:
    return pos["tier"] != "OTHER"


def sell(book: dict, key: str, price: float, fraction: float) -> float:
    """Sell part (or all) of a paper position. Returns total profit if that closed it, else 0."""
    p = book["positions"][key]
    shares = p["shares"] * fraction
    p["shares"] -= shares
    p["proceeds"] += shares * price
    if real(p):
        book["cash"] += shares * price
    if fraction < 1:
        return 0.0
    p["profit"] = round(p["proceeds"] - p["invested"], 2)
    p["closed_at"] = int(time.time())
    book["closed"].append(book["positions"].pop(key))
    return p["profit"]


def buy(book: dict, pos: dict, usd: float, price: float) -> float:
    """Buy up to `usd` worth; bankroll picks are limited by the cash left. Returns dollars spent."""
    if real(pos):
        usd = min(usd, book["cash"])
    if usd < 1:
        return 0.0
    if real(pos):
        book["cash"] -= usd
    pos["shares"] += usd / price
    pos["invested"] += usd
    return usd


def record(book: dict, wallet: str) -> float | None:
    """This trader's return on our settled copies; None until there are 10."""
    done = [c for c in book["closed"] if wallet in c["traders"]]
    if len(done) < 10:
        return None
    return sum(c["profit"] for c in done) / sum(c["invested"] for c in done)


def typical_bet(trades: list[dict]) -> float:
    """Median dollars this trader puts into one side of one market."""
    totals: dict[str, float] = {}
    for t in trades:
        if t.get("side") == "BUY":
            totals[t.get("token_id")] = totals.get(t.get("token_id"), 0) + float(t.get("usdc_size") or 0)
    return statistics.median(totals.values()) if totals else 0.0


def rank(traders: int, conviction: float, records: list) -> tuple[str, str]:
    score, why = 0, []
    if traders >= 2:
        score += 3
        why.append(f"{traders} traders agree")
    if conviction >= 3:
        score += 1
        why.append(f"{conviction:.0f}x their usual size")
    known = [r for r in records if r is not None]
    if known:
        avg = sum(known) / len(known)
        score += 1 if avg > 0 else -1
        why.append(f"track record {avg:+.0%}")
    tier = "STRONG" if score >= 3 else "GOOD" if score >= 1 else "OTHER"
    return tier, ", ".join(why) or "single trader, normal size"


def summary(book: dict) -> tuple[str, list[str], float]:
    """(headline, lines, bankroll value) for the daily results email and the phone page."""
    value = book["cash"]
    for p in book["positions"].values():
        if real(p):
            try:
                bid = quote(p["token"])[0]
            except Exception:
                bid = None
            value += p["shares"] * bid if bid is not None else p["invested"] - p["proceeds"]
    head = f"Paper bankroll ${value:,.2f} ({value - book['start']:+,.2f} from ${book['start']:,.0f})"
    lines = [f"Cash not in bets: ${book['cash']:,.2f}"]
    for tier in ("STRONG", "GOOD", "OTHER"):
        done = [c for c in book["closed"] if c["tier"] == tier]
        live = sum(1 for p in book["positions"].values() if p["tier"] == tier)
        won = sum(1 for c in done if c["profit"] > 0)
        profit = sum(c["profit"] for c in done)
        spent = sum(c["invested"] for c in done)
        note = " (side test, not in bankroll)" if tier == "OTHER" else ""
        lines.append(f"{tier}{note}: {len(done)} finished, {won} made money, "
                     f"{profit:+,.2f} on ${spent:,.0f}; {live} still open")
    return head, lines, round(value, 2)
