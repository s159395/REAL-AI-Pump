"""One-minute end-to-end check of order handling on a TopstepX account.

Run it on a PRACTICE account. It buys 1 contract at market with a 40-tick stop
and an 80-tick target, checks the bracket orders, moves the stop, then closes
the position and confirms nothing is left working. It answers the questions a
backtest can't: does the API accept our bracket orders, which tick-sign
convention does it use, and does closing out leave the account clean?
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from .backtest import instrument_from_config
from .broker.live import ProjectXBroker
from .broker.projectx import ProjectXClient, ProjectXError
from .models import Bracket, Instrument, Side, Signal

STOP_TICKS = 40
TARGET_TICKS = 80


class _Report:
    def __init__(self, out: Callable[[str], None]):
        self.out = out
        self.results: list[tuple[str, bool]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok))
        self.out(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
        return ok

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(ok for _, ok in self.results)


def _instrument(client: ProjectXClient, cfg: dict) -> Instrument:
    base = instrument_from_config(cfg)
    cid = cfg.get("instrument", {}).get("contract_id")
    c = client.contract_by_id(cid) if cid else client.resolve_contract(base.symbol)
    return Instrument(base.symbol, float(c.get("tickSize") or base.tick_size),
                      float(c.get("tickValue") or base.tick_value), str(c["id"]), base.mini_equivalent)


def run_selftest(
    cfg: dict,
    client: ProjectXClient,
    account_id: int,
    out: Callable[[str], None] = print,
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    rep = _Report(out)
    client.login()
    acct = next((a for a in client.search_accounts(only_active=True) if int(a.get("id")) == int(account_id)), None)
    if not rep.check("account found", acct is not None, f"id {account_id}"):
        return False
    out(f"  account: {acct.get('name')} | balance {acct.get('balance')} | canTrade {acct.get('canTrade')}")
    if not rep.check("account can trade", bool(acct.get("canTrade", True))):
        return False

    inst = _instrument(client, cfg)
    rep.check("contract resolved", True, f"{inst.contract_id} (tick {inst.tick_size} = ${inst.tick_value})")
    broker = ProjectXBroker(
        client, int(account_id), inst,
        bracket_mode="native",
        tick_sign=cfg.get("live", {}).get("bracket_tick_sign", "auto"),
        alert=lambda m: out(f"  ALERT: {m}"),
        sleep=sleep,
    )
    if not rep.check("no open position on the contract", broker._api_position() is None,
                     "" if broker._api_position() is None else "close it in TopstepX first"):
        return False

    now = now_fn()
    bars = client.retrieve_bars(inst.contract_id, now - timedelta(minutes=30), now + timedelta(minutes=1),
                                include_partial=True)
    price: Optional[float] = bars[-1].close if bars else None
    if not rep.check("live price available", price is not None,
                     f"last {price:.2f}" if price else "no recent bars - is the market open?"):
        return False

    tick = inst.tick_size
    sig = Signal(Side.LONG, price, price - STOP_TICKS * tick, price + TARGET_TICKS * tick,
                 "selftest", "API self-test", now)
    try:
        accepted = broker.submit_entry(sig, 1, Bracket(STOP_TICKS, TARGET_TICKS), now)
        if not rep.check("market order with bracket accepted", accepted,
                         "" if accepted else "rejected - market closed, or enable Auto OCO Brackets in TopstepX"):
            return False
        if broker.position is None and broker.pending is not None:
            for _ in range(20):
                broker.heartbeat(now_fn())
                if broker.position is not None:
                    break
                sleep(0.5)
        closed_early = broker.heartbeat(now_fn()) if broker.position is None else []
        native_ok = broker.position is not None and broker.mode == "native"
        rep.check("filled with server-side stop + target verified", native_ok and broker.target_order_id is not None,
                  f"tick convention '{broker.tick_sign}'" if native_ok else
                  "bracket check failed; the bot flattened and would fall back to manual brackets")
        if closed_early:
            out(f"  (safety flatten closed the test trade: net {closed_early[0].net_pnl:+.2f})")
        if not native_ok:
            return False

        pos = broker.position
        out(f"  position: LONG 1 @ {pos.entry_price:.2f} | stop {pos.stop_price:.2f} | target {pos.target_price:.2f}")
        rep.check("stop is below entry", pos.stop_price < pos.entry_price)
        rep.check("target is above entry", pos.target_price > pos.entry_price)

        new_stop = inst.round_to_tick(pos.stop_price + 4 * tick)
        moved = broker.modify_stop(new_stop)
        live_stop = next((float(o.get("stopPrice") or 0) for o in broker._open_orders()
                          if o.get("id") == broker.stop_order_id), None)
        rep.check("stop order can be moved (breakeven logic)", moved and live_stop == new_stop,
                  f"{pos.initial_stop:.2f} -> {live_stop}")
    finally:
        if broker.position is not None or broker._api_position() is not None:
            recs = broker.flatten("selftest close", price or 0.0, now_fn())
            if recs:
                out(f"  closed test trade: exit {recs[0].exit_price:.2f}, net {recs[0].net_pnl:+.2f} "
                    f"(fees {recs[0].fees:.2f})")
    rep.check("position closed", broker._api_position() is None)
    left = broker._open_orders()
    rep.check("no working orders left behind", not left, f"{len(left)} still open" if left else "")
    return rep.passed


def selftest_cli(cfg: dict, client: ProjectXClient, account_id: int) -> int:
    print("TopstepX API self-test: 1 MNQ-sized test trade, opened and closed within seconds.\n")
    try:
        ok = run_selftest(cfg, client, account_id)
    except ProjectXError as exc:
        print(f"\n  [FAIL] API error: {exc}")
        ok = False
    print()
    if ok:
        print("SELF-TEST PASSED. Order handling works on this account.")
    else:
        print("SELF-TEST FAILED. Don't run live until this passes. Check the account in TopstepX for any "
              "open position or working order.")
    return 0 if ok else 1
