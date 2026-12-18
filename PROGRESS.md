# Bet Copy Tracker (polymarket-copy-tracker): progress

Follows top Polymarket traders and emails when they open, add to, trim or exit a position.
Runs on GitHub Actions (Mac not needed). Kalshi left out: it doesn't show other users' positions.

## Done
- 2026-12-18: `tracker.py` (stdlib only), `config.json` (top 20 by monthly profit, trades under $1,000 hidden, list refreshed weekly), workflow `watch.yml` (manual run + dry-run switch, commits `state/state.json`). Logic tested offline with fake data. First sighting of a wallet records it without alerting.
- 2026-12-18: private repo griffinfoster11/polymarket-copy-tracker.
- 2026-12-18: moved to Polymarket Data API **v2** (v1 retired 2026-11-02: everything under `/v2`, results wrapped in `data`, snake_case fields, cursor paging). Positions are looked up only for markets a trader just traded (OPEN vs ADD = shares now minus shares just bought), so state is just last-trade time per wallet (~4 KB).
- 2026-12-18: live dry runs on GitHub pass: 20 wallets recorded, then 2 real ADD moves caught (Flaznorp, two soccer markets). A run takes ~11 s.

- 2026-12-18: schedule on (Griffin's pick): private repo, hourly at :07, 8 AM–11 PM New York, off midnight–8 AM (17 runs/day incl. one skipped DST-cover hour ≈ 520 Actions min/month of 2,000 free). The 8 AM run emails anything traded overnight. Can switch to public + every 15 min later (free).

## In progress
- Paper-money test started 2026-12-18 (`paper.py`, `state/paper.json`): $1,000, STRONG $50 / GOOD $25, OTHER $10 side test. Emails only picks, copied sells and results; daily summary about 8 PM New York. Run for a few days, then judge (through about Dec 21-22).
- Rules (config.json): sports, buys of $1,000+, skip traders over $100M monthly volume, skip if traders disagree or one holds both sides, no price under 20¢, no chasing more than 5¢, in-progress games and near-certain prices allowed. Sells/adds mirrored; else held to settlement.
- Limits: checks hourly, so fills can lag; fees ignored; prices are Polymarket's, a US exchange may differ. Old "alert every move" emails are gone.

## Next
- Emails now show game start, their bet time and sell time (Eastern).
- 2026-12-18: repo public (history squashed; original in ~/Developer/polymarket-copy-tracker-private.bundle), phone page https://alibabawatkins.github.io/polymarket-copy-tracker/, checks every 10 min 8 AM-midnight, 1 unit = $10 (GOOD 1, STRONG 2). Move back to private before any real-money trading.
- 2026-12-18: emails live, sports only (`tags` in config.json, esports included). First real email: 167 moves. Test for a few days (through about Dec 21); Griffin may raise min_usd. Hourly schedule first fired at 21:03 UTC.
- 2026-12-18: Griffin keeps the automatic monthly-profit top 20 as is (no all-time ranking or bot filter).
- Open question: Kalshi paper test (non-sports, no money) or alerts only? Don't build until picked.
- Watch a few days of alerts and tune min_usd / trader count.
- Note: several top-PnL wallets look like bots/market makers (hundreds to thousands of open positions, no username). Consider filtering them out after seeing real alerts.

## Parked
- Kalshi (no public per-user positions).
