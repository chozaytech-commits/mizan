# Mizan — automated paper trading

A bot that trades **virtual money on real prices**. It runs by itself every 15 minutes on GitHub and
publishes a live dashboard. No exchange keys, no AI in the loop, and it never sends a real order.

## Run it on GitHub (one-time setup)
1. Create a new **public** repository named `mizan` and upload every file here as-is
   (including the hidden `.github` folder).
2. In the repo: **Settings → Pages → Source** → choose **GitHub Actions**.
3. Open the **Actions** tab, enable workflows, open "Mizan paper bot" and press **Run workflow**.
4. Dashboard: `https://<your-username>.github.io/mizan/`

## Run it on your own computer (alternative)
    python bot/mizan.py --loop 900        # the bot, one run every 15 minutes
    python -m http.server 8000            # second window, then open http://localhost:8000/dashboard/

## Strategies ($10,000 virtual capital)
| Sleeve | Share | Rule |
|---|---|---|
| Trend Following | 45% | BTC/ETH/SOL. Three daily checks: 20-day return > 0, 60-day return > 0, price above 100-day average. Weight = share of checks passed × (40% target volatility ÷ realised volatility). Fully out when no check passes. |
| Weekly DCA | 25% | 12 equal weekly instalments (70% BTC, 30% ETH). |
| Buy & Hold | 20% | Bought once (50% BTC, 50% ETH). The reference to beat. |
| Crowd Sentiment (experimental) | 10% | Fear & Greed index: buy a quarter of the sleeve at ≤ 25, sell a quarter of the position at ≥ 75. |

**Costs:** 0.10% fee and 0.05% slippage on every trade. **No leverage, no short selling.**
**Risk gate:** if the portfolio falls 15% from its peak, new buying stops until the drawdown is back to 10%.

**Caution mode (turbulence filter):** the trend sleeve opens no new positions when (a) today is a scheduled
high-impact day listed in `config.json → caution.event_days` (FOMC decisions are pre-filled; add CPI or other
dates yourself), or (b) BTC has moved more than 2× its normal daily move. Selling is never blocked.

## Saved data (for analysing why the market moved)
Everything is appended to plain CSV files in `data/` (open in Excel or Google Sheets), and is also
downloadable from the dashboard site at `/data/<file>`:
- `history.csv` one row per run: prices, daily change, normal daily move, Fear & Greed, caution flag, equity per sleeve, drawdown.
- `trades.csv` every virtual trade with its reason, fee and realised profit or loss.
- `events.csv` every abnormal move (more than 2× normal), with the headlines captured at that moment.
- `news.csv` every headline seen (title, source, link, time first seen), from the feeds in `config.json → news_feeds`.

Every number is editable in `config.json`. To restart the experiment, delete the files in `data/`.

## Files
- `bot/mizan.py` the bot · `config.json` settings · `dashboard/index.html` the dashboard
- `data/state.json` state written by the bot · `tests/simulate.py` offline accounting check
- `.github/workflows/mizan.yml` the schedule

Educational experiment. Paper results do not predict real performance and are not investment advice.
