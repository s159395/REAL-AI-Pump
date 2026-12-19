"""Command line interface.

  python -m vest_scalper markets                               list Vest markets, decimals and fees
  python -m vest_scalper download --symbol BTC-PERP --days 30 --out data/btc_1m.csv
  python -m vest_scalper backtest --data BTC-PERP=data/btc_1m.csv --data ETH-PERP=data/eth_1m.csv
  python -m vest_scalper register                              create an API key + signing key
  python -m vest_scalper account                               balance, positions, open orders
  python -m vest_scalper paper                                 live data, simulated fills
  python -m vest_scalper selftest --symbol BTC-PERP --confirm  one real minimum-size test trade
  python -m vest_scalper live --confirm                        REAL orders
  python -m vest_scalper status                                saved prop state
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .config import config_warnings, credentials, load_config, load_dotenv


def _setup_logging(log_file: str | None, verbose: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    root.addHandler(console)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    for noisy in ("urllib3", "websocket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _public_client(cfg):
    from .broker.vest_client import VestClient

    return VestClient(cfg["live"]["rest_url"], recv_window_ms=int(cfg["live"].get("recv_window_ms", 10000)))


def _trading_client(cfg):
    from .broker.vest_client import VestClient

    key, signer, group = credentials()
    return VestClient(cfg["live"]["rest_url"], api_key=key, account_group=group, signing_key=signer,
                      recv_window_ms=int(cfg["live"].get("recv_window_ms", 10000)))


def _parse_data_args(items: list[str], default_symbol: str) -> dict[str, str]:
    out = {}
    for it in items:
        if "=" in it:
            sym, path = it.split("=", 1)
            out[sym.strip()] = path.strip()
        else:
            out[default_symbol] = it
    return out


def cmd_markets(args, cfg) -> int:
    client = _public_client(cfg)
    rows = client.exchange_info()
    if not args.all:
        rows = [r for r in rows if str(r.get("tradingStatus", r.get("status", "TRADING"))) == "TRADING"]
    print(f"{'symbol':18s} {'asset':7s} {'price dp':>8s} {'size dp':>7s} {'taker fee':>9s} {'max lev':>7s}")
    for r in sorted(rows, key=lambda r: (str(r.get("asset", "")), r.get("symbol", ""))):
        imr = float(r.get("initMarginRatio") or 0)
        fee = float(r.get("takerFee") or 0)
        print(f"{r.get('symbol', ''):18s} {str(r.get('asset', '')):7s} {r.get('priceDecimals', ''):>8} "
              f"{r.get('sizeDecimals', ''):>7} {fee:>9.3%} {(1 / imr if imr else 0):>6.0f}x")
    return 0


def cmd_download(args, cfg) -> int:
    from .data import save_csv

    client = _public_client(cfg)
    start = datetime.now(timezone.utc) - timedelta(days=args.days)
    bars = client.klines_range(args.symbol, int(start.timestamp() * 1000), interval="1m")
    now = datetime.now(timezone.utc)
    bars = [b for b in bars if b.ts + timedelta(minutes=1) <= now]
    n = save_csv(bars, args.out)
    print(f"Wrote {n:,} one-minute bars for {args.symbol} to {args.out}")
    if n and bars[0].ts - start > timedelta(hours=1):
        print(f"Note: data starts at {bars[0].ts:%Y-%m-%d %H:%M} UTC; the API served no older history. "
              "Run download regularly and append, or backtest on what you have.")
    return 0


def cmd_synthetic(args, cfg) -> int:
    from .data import generate_synthetic, save_csv

    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    bars = generate_synthetic(start, args.days, price=args.price, seed=args.seed)
    n = save_csv(bars, args.out)
    print(f"Wrote {n:,} SYNTHETIC bars to {args.out} (random walk: tests the software, says nothing about edge)")
    return 0


def cmd_backtest(args, cfg) -> int:
    from .backtest import (format_prop, format_stats, market_from_config, run_continuous,
                           run_prop_simulation, write_trades_csv)
    from .data import load_csv

    files = _parse_data_args(args.data, cfg["markets"]["symbols"][0])
    streams = {}
    for sym, path in files.items():
        bars = load_csv(path)
        if not bars:
            print(f"No bars loaded from {path}")
            return 1
        streams[sym] = bars
        print(f"{sym}: {len(bars):,} bars {bars[0].ts:%Y-%m-%d %H:%M} -> {bars[-1].ts:%Y-%m-%d %H:%M} UTC")
    markets = {sym: market_from_config(cfg, sym) for sym in streams}
    for w in config_warnings(cfg):
        print(f"WARNING: {w}")
    for sym, m in markets.items():
        print(f"  {sym}: taker fee {m.taker_fee:.3%} per fill, {m.price_decimals} price / "
              f"{m.size_decimals} size decimals")
    print(f"Strategies: {', '.join(cfg['strategies']['enabled'])}")
    res = run_continuous(cfg, streams, markets)
    print()
    print(format_stats(res.stats))
    if args.trades_out:
        write_trades_csv(res.trades, args.trades_out)
        print(f"\nTrades written to {args.trades_out}")
    if args.verbose:
        print("\nEvent log:")
        for ev in res.engine.events:
            if ev.kind != "skip":
                print(f"  {ev.ts:%Y-%m-%d %H:%M} {ev.kind:7s} {ev.message}")
    if not args.no_prop:
        max_days = int(cfg["backtest"].get("prop_max_days", 30))

        def progress(i, n):
            if sys.stdout.isatty():
                sys.stdout.write(f"\r  simulating evaluations... {i}/{n}")
                sys.stdout.flush()

        results = run_prop_simulation(cfg, streams, markets, step=args.prop_step, max_days=max_days,
                                      progress=progress)
        if sys.stdout.isatty():
            print("\r" + " " * 60 + "\r", end="")
        print()
        print(format_prop(results, max_days))
    print("\nReminder: past results don't guarantee future ones. Tune on one period, confirm on another, "
          "then paper trade before going live.")
    return 0


def cmd_register(args, cfg) -> int:
    from eth_account import Account

    from .broker.vest_client import address_of

    primary = os.environ.get("VEST_PRIMARY_PRIVATE_KEY", "").strip()
    if not primary:
        print("Set VEST_PRIMARY_PRIVATE_KEY (the private key of the wallet you use on Vest) in .env, run this "
              "once, then delete it from .env. It is only used to sign the approval of a signing key.")
        return 2
    signer = os.environ.get("VEST_SIGNING_PRIVATE_KEY", "").strip()
    generated = False
    if not signer:
        signer = Account.create().key.hex()
        signer = signer if signer.startswith("0x") else "0x" + signer
        generated = True
    client = _public_client(cfg)
    res = client.register(primary, address_of(signer), router=cfg["live"]["router_address"],
                          expiry_days=args.days)
    print(f"Registered signing key {address_of(signer)} for wallet {address_of(primary)}.")
    print("Put these lines in .env (and remove VEST_PRIMARY_PRIVATE_KEY):\n")
    print(f"VEST_API_KEY={res['apiKey']}")
    print(f"VEST_ACCOUNT_GROUP={res.get('accGroup', 0)}")
    if generated:
        print(f"VEST_SIGNING_PRIVATE_KEY={signer}")
    expiry = datetime.fromtimestamp(int(res["expiryTime"]) / 1000, tz=timezone.utc)
    print(f"\nThe signing key expires {expiry:%Y-%m-%d}; run register again before then.")
    return 0


def cmd_account(args, cfg) -> int:
    from .broker.vest_client import account_equity, account_positions

    client = _trading_client(cfg)
    acct = client.account()
    print(f"Address : {acct.get('address')}")
    print(f"Equity  : {account_equity(acct):,.2f} USDC")
    for b in acct.get("balances", []):
        print(f"Balance : {b.get('asset')} total {b.get('total')} locked {b.get('locked')}")
    pos = account_positions(acct)
    print("Positions:" if pos else "Positions: none")
    for sym, p in pos.items():
        print(f"  {sym} {'LONG' if p['is_long'] else 'SHORT'} {p['size']} @ {p['entry']} mark {p['mark']} "
              f"uPnL {p['unrealized']:+.2f}")
    orders = client.open_orders()
    print("Open orders:" if orders else "Open orders: none")
    for o in orders:
        print(f"  {o.get('symbol')} {o.get('orderType')} {'BUY' if o.get('isBuy') else 'SELL'} {o.get('size')} "
              f"@ {o.get('limitPrice')} reduceOnly={o.get('reduceOnly')} id={o.get('id')}")
    return 0


def cmd_run(args, cfg, mode: str) -> int:
    from .broker.vest_ws import DepthFeed
    from .live import Runner

    if mode == "live" and not args.confirm:
        print("Live mode places REAL orders on your Vest account.\n"
              "Run it again with --confirm once you have backtested, paper traded and run the self-test.")
        return 2
    client = _trading_client(cfg) if mode == "live" else _public_client(cfg)
    feed = DepthFeed(cfg["live"]["ws_url"], cfg["markets"]["symbols"]) if cfg["live"].get("use_websocket", True) \
        else None
    Runner(cfg, client, mode=mode, flatten_on_exit=not args.keep_position_on_exit, feed=feed).run()
    return 0


def cmd_selftest(args, cfg) -> int:
    from .selftest import run_selftest

    if not args.confirm:
        print(f"The self-test opens and closes one REAL minimum-size {args.symbol} trade on your Vest account.\n"
              "Re-run with --confirm to go ahead.")
        return 2
    return 0 if run_selftest(_trading_client(cfg), args.symbol, size=args.size) else 1


def cmd_status(args, cfg) -> int:
    from .risk import PropTracker

    base = Path(cfg["live"].get("state_file", "state/vest_prop_state.json"))
    paths = sorted(base.parent.glob(f"{base.stem}_*{base.suffix}")) if base.parent.exists() else []
    if not paths:
        print(f"No saved state yet in {base.parent}/ (it appears after the bot first runs).")
        return 1
    for path in paths:
        st = PropTracker.load_state(path)
        if st is None:
            continue
        t = PropTracker(cfg["prop"], st)
        print(f"== {path}")
        print(f"Status    : {t.status.upper()} {t.s.status_reason}")
        print(f"Balance   : {t.balance:,.2f} (profit {t.total_profit:+,.2f} / target {t.target:,.2f}, "
              f"started at {t.start:,.2f})")
        if t.equity_floor > -1e300:
            print(f"Floor     : {t.equity_floor:,.2f} (room {t.balance - t.equity_floor:,.2f})")
        print(f"Best day  : {t.best_day:+,.2f}  consistency ok: {t.consistency_ok()}  days traded: {t.trading_days}")
        for d, p in sorted(t.s.daily_pnl.items()):
            print(f"  {d}: {p:+,.2f}")
        print()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="vest_scalper", description="Scalping bot for Vest Markets perpetuals")
    ap.add_argument("--config", default="vest_config.yaml", help="YAML config (default: vest_config.yaml)")
    ap.add_argument("--env", default=".env", help="file with the VEST_* keys")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    mk = sub.add_parser("markets", help="list Vest markets with decimals, fees and leverage")
    mk.add_argument("--all", action="store_true", help="include halted markets")

    d = sub.add_parser("download", help="download 1-minute klines from Vest to CSV")
    d.add_argument("--symbol", required=True)
    d.add_argument("--days", type=int, default=30)
    d.add_argument("--out", required=True)

    s = sub.add_parser("synthetic", help="write random-walk test data (NOT market data)")
    s.add_argument("--out", default="data/synthetic_btc_1m.csv")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--start", default="2026-09-01")
    s.add_argument("--price", type=float, default=60000.0)
    s.add_argument("--seed", type=int, default=7)

    b = sub.add_parser("backtest", help="backtest + prop evaluation simulation on 1-minute CSVs")
    b.add_argument("--data", action="append", required=True,
                   help="SYMBOL=path.csv (repeat for several markets); a bare path uses the first configured symbol")
    b.add_argument("--prop-step", type=int, default=0,
                   help="start a simulated evaluation every N days (default: about 60 starts in total)")
    b.add_argument("--no-prop", action="store_true", help="skip the prop evaluation simulation")
    b.add_argument("--trades-out", default=None, help="write every trade to this CSV")

    r = sub.add_parser("register", help="approve a signing key with your wallet and get an API key")
    r.add_argument("--days", type=int, default=30, help="how long the signing key stays valid")

    sub.add_parser("account", help="show balance, positions and open orders")

    for name, helptext in (("paper", "live data, simulated fills (no orders, no keys needed)"),
                           ("live", "live data, REAL orders on your account")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--keep-position-on-exit", action="store_true",
                       help="don't flatten on Ctrl+C (the stop and target orders stay on Vest)")
        if name == "live":
            p.add_argument("--confirm", action="store_true", help="required: confirms you want real orders")

    t = sub.add_parser("selftest", help="open and close one real minimum-size trade to check order handling")
    t.add_argument("--symbol", default="BTC-PERP")
    t.add_argument("--size", type=float, default=None, help="test size in base units (default: minimum lot)")
    t.add_argument("--confirm", action="store_true", help="required: the test trade is a real order")

    sub.add_parser("status", help="show the saved prop state for each account")

    args = ap.parse_args(argv)
    load_dotenv(args.env)
    cfg_path = args.config if Path(args.config).exists() else None
    if cfg_path is None and args.config != "vest_config.yaml":
        print(f"config file not found: {args.config}")
        return 1
    cfg = load_config(cfg_path)
    log_file = cfg["live"].get("log_file") if args.cmd in ("paper", "live") else None
    _setup_logging(log_file, args.verbose)

    handlers = {
        "markets": cmd_markets, "download": cmd_download, "synthetic": cmd_synthetic,
        "backtest": cmd_backtest, "register": cmd_register, "account": cmd_account,
        "selftest": cmd_selftest, "status": cmd_status,
    }
    if args.cmd in ("paper", "live"):
        return cmd_run(args, cfg, args.cmd)
    return handlers[args.cmd](args, cfg)


def _entry() -> int:
    import requests

    from .broker.vest_client import VestError

    try:
        return main()
    except (RuntimeError, FileNotFoundError, ValueError, VestError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except requests.RequestException as exc:
        host = getattr(getattr(exc, "request", None), "url", None) or "the Vest API"
        print(f"Network error reaching {host}: {exc.__class__.__name__}.\n"
              "Check your internet connection and live.rest_url in the config. Vest blocks some\n"
              "regions and cloud/VPN IPs; if the host never answers, that may be why.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(_entry())
