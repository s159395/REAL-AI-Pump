"""One-trade order-handling check on a real Vest account.

Opens the smallest position the market allows, places a reduce-only stop and
take-profit, reads both back, moves the stop the way break-even does, then
closes everything and checks nothing is left working. Run it with a small
balance before trusting the bot with real money.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from .broker.vest_client import OPEN_STATUSES, VestClient, VestError, account_positions
from .broker.vest_live import AccountCache, VestBroker
from .models import Bracket, Side, Signal

log = logging.getLogger("vest_scalper.selftest")


def run_selftest(client: VestClient, symbol: str, size: float | None = None, stop_pct: float = 1.0,
                 out=print, sleep=time.sleep) -> bool:
    m = client.markets([symbol])[symbol]
    acct = AccountCache(client, ttl=0.0)
    if symbol in account_positions(acct.get(0)):
        out(f"FAIL: {symbol} already has an open position. Close it first.")
        return False
    tickers = {t["symbol"]: t for t in client.ticker_latest([symbol])}
    mark = float(tickers[symbol]["markPrice"])
    qty = m.floor_size(size if size else m.lot)
    out(f"{symbol}: mark {m.fmt_price(mark)}, test size {m.fmt_size(qty)} (notional ${qty * mark:,.2f}), "
        f"taker fee {m.taker_fee:.3%}")
    broker = VestBroker(client, m, acct, price_source=lambda s: mark, sleep=sleep)
    stop_dist, target_dist = mark * stop_pct / 100, mark * stop_pct / 100 * 2
    now = datetime.now(timezone.utc)
    sig = Signal(symbol, Side.LONG, mark, mark - stop_dist, mark + target_dist, "selftest", "self-test", now)
    ok = True

    out("1. Market buy ...")
    if not broker.submit_entry(sig, qty, Bracket(stop_dist, target_dist), now):
        out("FAIL: entry was not filled. See the log for the exchange's reason.")
        return False
    if broker.position is None:
        out("FAIL: the stop could not be confirmed, so the bot flattened at once (this is the safety net working).")
        return False
    pos = broker.position
    out(f"   filled {m.fmt_size(pos.size)} @ {m.fmt_price(pos.entry_price)}")

    out("2. Protective orders ...")
    for name, oid, want in (("stop", broker.stop_id, "STOP_LOSS"), ("target", broker.target_id, "TAKE_PROFIT")):
        o = client.order(oid) if oid else None
        good = bool(o) and o.get("status") in OPEN_STATUSES and o.get("orderType") in (want, None)
        out(f"   {name:6s} id={oid} status={(o or {}).get('status')} price={(o or {}).get('limitPrice')} "
            f"-> {'ok' if good else 'PROBLEM'}")
        ok = ok and (good or name == "target")

    out("3. Move the stop up (as break-even does) ...")
    new_stop = m.round_price(pos.entry_price - stop_dist / 2)
    old_id = broker.stop_id
    if broker.modify_stop(new_stop):
        o_new, o_old = client.order(broker.stop_id), client.order(old_id)
        moved = (o_new or {}).get("status") in OPEN_STATUSES
        out(f"   new stop {m.fmt_price(new_stop)} status={(o_new or {}).get('status')}, "
            f"old stop status={(o_old or {}).get('status')} -> {'ok' if moved else 'PROBLEM'}")
        ok = ok and moved
    else:
        out("   PROBLEM: the stop could not be moved")
        ok = False

    out("4. Close everything ...")
    trades = broker.flatten("self-test done", mark, datetime.now(timezone.utc))
    for t in trades:
        out(f"   closed @ {m.fmt_price(t.exit_price)}: gross {t.gross_pnl:+.4f}, fees {t.fees:.4f}")
    sleep(1.0)
    still = account_positions(acct.get(0)).get(symbol)
    try:
        left = client.open_orders(symbol)
    except VestError as exc:
        left = []
        out(f"   could not list open orders: {exc}")
    if still:
        out(f"FAIL: a {symbol} position is still open: {still}. CLOSE IT ON VEST NOW.")
        return False
    if left:
        out(f"   PROBLEM: {len(left)} order(s) still working; cancelling them")
        for o in left:
            try:
                client.cancel_order(str(o.get("id")))
            except VestError:
                pass
        ok = False
    out("SELF-TEST PASSED" if ok else "SELF-TEST FINISHED WITH PROBLEMS (see above)")
    return ok
