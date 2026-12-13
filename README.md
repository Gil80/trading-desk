# Trading Desk

A Home Assistant add-on that runs a full "trading firm" of AI agents on a stock and tells you **APPROVED** or **REJECTED**, with every argument behind it.

Engine: [TradingAgents](https://github.com/TauricResearch/TradingAgents) **v0.7.1**, pinned by commit. It is the last release of the analyst/debate/trader/risk pipeline. v1.0+ is a different product (a general research terminal with no debate), so this add-on never moves past 0.7.x.

## What one run does

1. **Research:** 3 analysts in parallel. Fundamentals (SEC filings, Yahoo), news (Yahoo) and market/technicals.
   - The social media analyst is off: Reddit and StockTwits block anonymous access, and Reddit's API has no route for individuals. Re-enable it in `ANALYSTS` (`app.py`) once there is a licensed source.
2. **Debate:** a bull and a bear argue for `debate_rounds` rounds. A research manager weighs it.
3. **Plan:** the trader proposes action, entry, stop and size. An aggressive, a conservative and a neutral risk analyst attack it for `risk_rounds` rounds.
4. **Decision:** the portfolio manager rates it Buy / Overweight / Hold / Underweight / Sell.
   - A plain-language summary (the call, if you own it, if you don't, key prices, what would change the call) is written for the run page and Telegram. One extra cheap model call. Tricky lines get a "?" button on the run page that opens a beginner explanation; Entry, Stop and Size have fixed ones. Telegram leaves these out to stay short.
   - Buy or Overweight = **APPROVED**. Hold, Underweight or Sell = **REJECTED** (the desk answers "buy now?").

Every decision is scored automatically after 5 trading days (return and alpha vs the market index). The **Track record** page shows whether approved calls actually beat the market. That is your evidence before putting real money or a bigger API budget behind it.

Research output from language models, not financial advice. Models can misquote numbers: check any figure you act on.

## Setup

### 1. Keys you create (only you can do these)

| What | Where | Needed? |
|---|---|---|
| Anthropic API key | console.anthropic.com > Billing (set a monthly spend limit first) > API keys | Yes |
| Telegram bot token | Telegram: message `@BotFather`, send `/newbot` | For Telegram reports |
| Telegram chat ID | Send your new bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id` | For Telegram reports |
| Gmail app password | myaccount.google.com/apppasswords (needs 2-step verification) | For email |
| FRED key | fred.stlouisfed.org (free) | Recommended: macro data (rates, inflation) |

A Claude Pro/Max subscription cannot be used here: Anthropic only allows subscription logins in its own apps.

### 2. Install the add-on

1. Home Assistant > Settings > Add-ons > Add-on store > menu (top right) > Repositories.
2. Add this repository's URL and close. "Trading Desk" appears in the store.
3. Install it. The first build takes several minutes on the NUC.

### 3. Configure

Add-on > Configuration. Fill in `api_key`, `public_url` (your `https://trading.<your-domain>`, used for links in Telegram), and the Telegram and email fields if you want them. Defaults:

- Models: `claude-sonnet-5` for the managers, `claude-haiku-4-5` for analysts and debaters.
- `debate_rounds: 3`, `risk_rounds: 2`.
- `run_times: ["14:30"]` Israel time, before the US open (16:30), so each run uses the previous full trading day. More runs a day add cost, not information.
- `run_days: [mon, tue, wed, thu, fri]`. Set to `[mon]` for one run a week, which suits the desk's weeks-long view; run a ticker by hand after big news.
- `telegram_auto: false`. Scheduled runs are not sent to Telegram. Manual runs have a "Send to Telegram when done" checkbox, and each run page has a Send button. Set to true to send every scheduled run.
- `email_auto: false`. Email on demand from each run's page. Set to true to also email every finished run.

Then Network: set port `8787` (needed for the Cloudflare route below). Start the add-on and check the Log tab.

### 4. Cloudflare: subdomain and login

Same pattern as an existing tunnel route (for example Immich).

1. Zero Trust > Networks > Tunnels > your tunnel > Public hostname > Add:
   `trading.<your-domain>` > HTTP > `<NUC LAN IP>:8787` (same IP your Immich route uses).
2. Zero Trust > Access > Applications > Add > Self-hosted: domain `trading.<your-domain>`, same "allow my email" policy as Immich.
3. Open the new application and copy its **Application Audience (AUD) Tag**. Your team domain is `<team-name>.cloudflareaccess.com`; the team name is shown in Zero Trust > Settings.
4. Put them in the add-on configuration as `access_aud` and `access_team_domain`, then restart.

With those two set, the app rejects any request that did not pass Cloudflare Access, including requests from your own LAN to port 8787. Without them, anyone on your LAN can use the desk and spend API credit.

### 5. Use it

Open `https://trading.<your-domain>` on your phone. Add tickers to the watchlist (US: `NVDA`; Tel Aviv: `TEVA.TA`; crypto: `BTC-USD`) or analyze one now. Not sure of the symbol? Type the company name (`jfrog`, `nvidia`) and pick from the matches Yahoo Finance finds. A run takes several minutes. Its page shows the verdict, the trader's levels, token usage and a link to the full report.

## Cost

Each run makes dozens of model calls. Its page shows the exact token counts: multiply by Anthropic's current prices for the cost. Watchlist size x runs per day x that cost is your daily spend. Cheaper: fewer rounds, or a smaller `deep_model`.

## Updating

Change `version` in `trading_desk/config.yaml`, push, and Home Assistant offers the update. Data (runs, track record, watchlist) lives in the add-on's `/data` and survives updates.

## Development

```bash
pip install https://github.com/TauricResearch/TradingAgents/archive/c4544913a14ed3df5f1ed7b9e8483270ce20682a.tar.gz pytest
cd trading_desk && python -m pytest -q test_app.py
```
