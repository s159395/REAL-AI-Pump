# Vest Scalper: a scalping bot for Vest Markets perpetuals

An automated intraday scalper for [Vest Markets](https://trade.vestmarkets.com)
perpetual futures (crypto, stock and FX perps, margined in USDC). It trades
several markets at once and protects every trade with exchange-side stop-loss
and take-profit orders. Its risk manager mirrors a prop evaluation's rules
(profit target, drawdown floor, daily loss limit, consistency), so you can
point it at a Vest Capital evaluation or at your own account.

It lives in `vest_scalper/` next to the Topstep bot and uses the same design:
backtests, paper trading and live trading all run the same engine.

> **Read this first.** No strategy can promise profits or a passed
> evaluation, and nothing here is financial advice. Leveraged perpetuals can
> lose money fast. Scalping is hard on a venue that charges a taker fee on
> every fill: costs eat a large share of each small target. The defaults are a
> starting point. **Backtest on real Vest data, paper trade, run the
> self-test, then go live small.**

---

## What still needs checking before real money

I built this without access to Vest's docs site or its API. The build
environment's network blocked them at first. Once both API hosts were allowed,
neither one answered from that cloud network, which is consistent with Vest
blocking data-center or some regional IPs (not confirmed). Everything that
depends on the API comes from public client code that trades on Vest, and the
tests run against fake exchanges. Check these before you go live:

| Item | Where it comes from | How to check |
|---|---|---|
| REST host `server-prod.hz.vestmarkets.com/v2` and WebSocket `ws-prod.hz.vestmarkets.com/ws` | A public October 2026 project built against Vest's live API (the older `*.vest.exchange` hosts are gone) | `python -m vest_scalper markets` and `paper` work |
| Order signing, `/register`, `X-API-KEY` + `xrestservermm` headers, router `0x9193…1a23` | Two public Vest API clients (Python and TypeScript) | `register`, `account` and `selftest` succeed |
| `STOP_LOSS` / `TAKE_PROFIT` are reduce-only trigger orders that execute at market | The same clients | `selftest` shows both orders working, and the stop moving |
| `/klines/history` for paging older candles | The October 2026 project mentions it; its parameters are a best guess | `download` prints where its data starts |
| **Whether Vest Capital evaluation accounts can trade through the API at all** | Unknown | Ask Vest support, or check their terms, before you buy an evaluation for this |
| Prop rules (target, drawdown, daily limit, reset time) | Third-party review sites disagree with each other | Your evaluation's own rules page. The bot refuses live trading until you set `prop.rules_verified: true` |

If the host never answers you either (`Network error reaching ...`), try from a
normal home connection without a VPN before suspecting the bot.

If Vest's API differs, the client fails loudly. Every call raises an error
that includes the exchange's message. The places to adjust are
`vest_scalper/broker/vest_client.py` (endpoints and fields) and the `live:`
section of the config (hosts, router address).

---

## How it trades

Signals come from completed 3- and 5-minute bars, built from Vest's 1-minute
klines. Every signal must clear the same gates:

1. **The target must pay for the trade.** It must be at least
   `min_reward_cost_ratio` (3x) the estimated round-trip cost: two taker fees
   plus spread and slippage. This filter turns away most noise scalps, which is
   intended.
2. **Spread guard.** No entry while the live order book is wider than
   `max_spread_bps`.
3. **Risk gates.** Daily loss and profit limits, the trades-per-day cap,
   consecutive losses, the cool-down after a loss, entry windows, news
   blackouts, and the open-position limit across all markets.

### Strategies (`strategies.enabled`, in priority order)

| Strategy | Market regime | Entry | Stop / target |
|---|---|---|---|
| `ema_pullback` (on) | Trending | 3m: fast EMA above slow EMA, slow EMA rising, price above the day's VWAP but not stretched. A bar dips into the fast EMA and closes back above it, green, with RSI not overbought. Shorts mirror this. | Beyond the 3-bar swing plus 0.2 ATR. Target 1.5R |
| `bb_reversion` (on) | Ranging only (flat trend EMA) | 3m: the previous bar pierced the 2.2σ Bollinger band with RSI(7) at an extreme. This bar closes back inside the band. | Beyond the two-bar extreme plus 0.3 ATR. Target the middle band, 1.0R to 2.5R |
| `squeeze_breakout` (off) | Volatility squeeze | 5m: band width in its lowest 15% for 3+ bars, then a close beyond the 12-bar range on 1.5x volume, with the trend EMA | The tighter of the range midpoint and 1.2 ATR. Target 2R |

**Trade management.** Stop and target distances are re-applied to the actual
fill price. At +1R the stop moves to break-even plus round-trip fees, so a
"break-even" exit really is break-even after fees. A 45-minute time stop closes
scalps that go nowhere.

### Risk, sizing and prop rules

* **Sizing.** Size = risk budget ÷ (stop distance + estimated round-trip
  costs), rounded down to the market's size decimals. A full stop-out loses
  about `risk_per_trade` *including* fees, and that loss is 1R in every report.
  Total notional is capped at `max_leverage` × equity.
* **Prop tracker.**
  * Drawdown floor: static or trailing (with lock-at-start), checked against
    equity *including* unrealized P&L.
  * Daily loss limit: measured from the higher of balance and equity at the
    daily reset (configurable). A breach either fails the account or locks the
    day (`daily_loss_breach`).
  * Profit target and optional consistency rule. Trading stops once the
    target is reached.
* **Bot limits stay inside the prop limits.**
  * The risk budget shrinks so a stop-out can't land within `floor_buffer` of
    the floor or within `dll_buffer` of the daily limit.
  * It also shrinks while you are in drawdown, and near the target (it risks
    only what is needed to finish).
  * Everything is flattened if equity comes within `emergency_buffer` of either
    limit.
  * A kill-switch fires at 1.5x the bot's daily loss.
* **Sanity warnings.** At start-up the bot warns about settings that would
  stop it from trading (for example `floor_buffer` ≥ `max_drawdown`), or that
  would let one bad day breach the account.

---

## Setup

Python 3.10+.

```bash
pip install -r requirements.txt
cp vest_config.example.yaml vest_config.yaml
cp .env.example .env
```

### API key (one time)

Vest authenticates with two keys: your **wallet** (primary) key approves a
separate **signing** key, which signs every order.

1. Put your Vest wallet's private key in `.env` as `VEST_PRIMARY_PRIVATE_KEY`.
2. Run `python -m vest_scalper register`. It creates a fresh signing key, asks
   Vest to approve it, and prints `VEST_API_KEY`, `VEST_ACCOUNT_GROUP` and
   `VEST_SIGNING_PRIVATE_KEY`.
3. Copy those three lines into `.env` and **delete `VEST_PRIMARY_PRIVATE_KEY`**.
   The bot never needs your wallet key again.
4. The signing key expires (30 days by default, set with `--days`). Run
   `register` again before it does.

Never commit `.env`. It is in `.gitignore`.

---

## The workflow: data → backtest → paper → self-test → live

```bash
# 1. See what's tradable, with the real decimals and taker fee per market.
#    Copy the fee into markets.specs in vest_config.yaml.
python -m vest_scalper markets

# 2. Download real 1-minute data (as much history as Vest serves)
python -m vest_scalper download --symbol BTC-PERP --days 30 --out data/btc_1m.csv
python -m vest_scalper download --symbol ETH-PERP --days 30 --out data/eth_1m.csv

# 3. Backtest both markets together, plus the prop evaluation simulation
python -m vest_scalper backtest --data BTC-PERP=data/btc_1m.csv --data ETH-PERP=data/eth_1m.csv \
    --trades-out results/trades.csv

# 4. Paper trade: live Vest data, simulated fills, no keys needed. Run it for days.
python -m vest_scalper paper

# 5. One real minimum-size trade to prove order handling works on your account
python -m vest_scalper account
python -m vest_scalper selftest --symbol BTC-PERP --confirm

# 6. Live (real orders). Prop accounts need prop.rules_verified: true first.
python -m vest_scalper live --confirm

python -m vest_scalper status     # the bot's saved view of each account
```

The backtest prints two reports:

* **Continuous backtest.** Win rate, profit factor, expectancy in $ and R, fees
  paid, max drawdown, average hold time. It breaks results down per strategy,
  per symbol and per exit type, so you can switch off whatever doesn't pay.
* **Prop evaluation simulation.** It starts a fresh evaluation on each day of
  the data (about 60 starts by default, set with `--prop-step`). Each one runs
  until it **passes, fails or runs out of days** (`backtest.prop_max_days`).
  The pass rate is the number to optimise.

For honest results:

* **The fill model is pessimistic on purpose.**
  * Entries fill at the next bar's open.
  * Every fill pays half the spread, slippage and the taker fee.
  * If one bar touches both stop and target, the stop is assumed first.
  * Funding is ignored, since scalps last minutes.
* **On random-walk data the bot loses about 0.2R per trade to costs.** Any edge
  a backtest shows has to come from the market. `python -m vest_scalper
  synthetic` exists only to test the software.
* **Tune on one period and confirm on another.**
* **Check `fees` in the report.** If fees are close to your gross profit, widen
  the targets (`target_r`, longer timeframes) rather than trading more.

---

## Running live: what to expect

* **Polling.** Every 2 seconds the bot reads the order book (WebSocket, with
  a REST fallback) and feeds each newly completed 1-minute bar to the engine.
* **Entries.**
  * A market order with a worst-acceptable price (`max_slippage_bps`).
  * Then reduce-only `STOP_LOSS` and `TAKE_PROFIT` orders.
  * The stop is read back. **If it can't be confirmed, the bot flattens
    immediately.**
* **Moving the stop.** It places the new stop, then cancels the old one, so
  the position is never without a stop.
* **Exits.** When a position disappears, the bot works out whether the stop or
  the target filled, books the trade and cancels the other order.
* **Start-up.**
  * It refuses to start if a traded market already has an open position.
  * It cancels leftover orders on those markets.
  * It sets leverage (`live.leverage`).
  * It never touches a position it didn't open.
* **State and logs.**
  * Prop state (balance, floor, daily P&L, today's counters) is saved per
    account in `state/vest_prop_state_<address>.json`. Keep it between runs.
  * Trades go to `logs/vest_trades_<address>.csv`, and everything else to
    `logs/vest_bot.log`.
* **Balance reconciliation.** Whenever it is flat, the bot adopts Vest's
  account value, which picks up funding and fee rounding. **Vest's dashboard is
  the source of truth**: compare it with `status` daily.
* **Ctrl+C** flattens and exits. `--keep-position-on-exit` leaves the position
  open with its stop and target on Vest. The next start then refuses until you
  close it.
* **News.** Add high-impact events (CPI, FOMC, NFP) to `session.blackouts`,
  with `flatten: true` to be flat through them.

---

## Layout

```
vest_scalper/
  strategies/ema_pullback.py, bb_reversion.py, squeeze_breakout.py
  risk.py            prop rules (floor, daily limit, target, consistency) + sizing and risk gates
  engine.py          multi-market trading loop shared by backtest, paper and live
  sessions.py        daily reset, entry windows, news blackouts
  broker/sim.py      simulated fills (backtest + paper)
  broker/vest_client.py  Vest REST client + order signing
  broker/vest_ws.py  public order-book WebSocket feed
  broker/vest_live.py    live execution: bracket orders, stop verification, exit detection
  live.py            paper/live runner (polling loop, state, journal, reconciliation)
  selftest.py        one-trade order-handling check
  backtest.py        continuous backtest + rolling prop evaluation simulation
tests/test_vest_*.py unit + end-to-end tests against fake Vest APIs
```

Run the tests with `python -m pytest`.
