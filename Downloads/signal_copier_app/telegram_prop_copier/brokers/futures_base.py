"""Shared logic for futures platforms (Tradovate, ProjectX/TopstepX).

A futures account holds ONE net position per contract, but the copier works in legs: every TP split is its own
trade with its own stop and target. So this class keeps the legs itself. Each leg is an entry order plus its own
exit orders (a stop and, if it has a TP, a limit). Several legs on one contract add up to the broker's net
position; SL/TP moves and partial closes act on that leg's exit orders only. Legs are saved to disk, so they
survive an app restart.

Sizes are whole contracts. Prices are rounded to the contract's tick size."""
from __future__ import annotations

import json
import logging
import math
import re
import time
import zlib
from abc import abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .base import AccountInfo, Broker, Position, SymbolSpec

log = logging.getLogger("futures")

SYNC_SEC = 1.5          # one look at the broker's orders per this many seconds, shared by every call
CONTRACT_TTL = 3600     # re-pick the front month this often (rollover)
FLAT_GRACE_SEC = 10     # a just-filled leg can briefly miss from the position list - don't close it on that
MONTH_CODE = re.compile(r"^(.+?)([FGHJKMNQUVXZ])(\d{1,2})$")


def contract_root(name: str) -> str:
    """MGCZ6 -> MGC, ESH26 -> ES. Names without a month code are returned unchanged."""
    m = MONTH_CODE.match(name.upper())
    return m.group(1) if m else name.upper()


@dataclass
class Contract:
    id: object           # the platform's contract id
    name: str            # e.g. MGCZ6
    tick: float          # minimum price increment
    point_value: float   # account-currency P/L for a 1.0 price move on one contract

    @property
    def digits(self) -> int:
        s = f"{self.tick:.10f}".rstrip("0")
        return len(s.split(".")[1]) if "." in s else 0


@dataclass
class OrderState:
    status: str                       # working | filled | cancelled
    fill_price: Optional[float] = None
    filled_qty: int = 0


class FuturesBroker(Broker):
    platform = "futures"
    native_oco = False    # True when the platform cancels the other exit by itself (Tradovate OCO)

    def __init__(self, cfg: dict):
        self.name = cfg["name"]
        self.cfg = cfg
        self.max_contracts = int(cfg.get("max_contracts") or 20)
        self.currency = "USD"
        self.legs: dict[int, dict] = {}
        self._contracts: dict[str, tuple[float, Contract]] = {}
        self._by_id: dict[str, Contract] = {}
        self._synced = 0.0
        sd = cfg.get("_state_dir")
        safe = "".join(c if c.isalnum() else "_" for c in self.name)
        self.state_file = Path(sd) / f"{safe}.legs.json" if sd else None
        self._load()

    # ---------- platform primitives ----------
    @abstractmethod
    def _login(self) -> None: ...

    @abstractmethod
    def _find_contract(self, symbol: str) -> Contract:
        """Root (MGC) -> the front-month contract; a full name (MGCZ6) -> that contract."""

    @abstractmethod
    def _contract_by_id(self, cid) -> Contract: ...

    @abstractmethod
    def _quote(self, c: Contract) -> tuple[float, float]:
        """(bid, ask)"""

    @abstractmethod
    def _balance(self) -> tuple[float, Optional[float]]:
        """(cash balance, equity incl. open P/L - or None to compute it from positions)"""

    @abstractmethod
    def _net_positions(self) -> dict:
        """{contract id: (signed net contracts, average price)} for the whole account."""

    @abstractmethod
    def _order_states(self, ids: list[int]) -> dict[int, OrderState]:
        """States of these orders. Ids the platform doesn't list (yet) are left out."""

    @abstractmethod
    def _working_orders(self) -> list[dict]:
        """Working orders on the account: {id, cid, side, kind (limit|stop), price, qty}."""

    @abstractmethod
    def _place(self, c: Contract, side: str, qty: int, kind: str, price: Optional[float] = None) -> int: ...

    @abstractmethod
    def _modify(self, oid: int, c: Contract, side: str, qty: int, kind: str, price: float) -> None: ...

    @abstractmethod
    def _cancel(self, oid: int) -> None: ...

    def _place_exits(self, c: Contract, side: str, qty: int, sl: Optional[float], tp: Optional[float]):
        """Stop + target for a leg. `side` is the exit side. Returns (stop id, target id)."""
        sl_id = self._place(c, side, qty, "stop", sl) if sl else None
        try:
            tp_id = self._place(c, side, qty, "limit", tp) if tp else None
        except Exception:
            if sl_id:
                self._cancel(sl_id)
            raise
        return sl_id, tp_id

    # ---------- persistence ----------
    def _load(self):
        if self.state_file and self.state_file.exists():
            self.legs = {int(k): v for k, v in json.loads(self.state_file.read_text()).items()}

    def _save(self):
        if self.state_file:
            self.state_file.parent.mkdir(exist_ok=True)
            # drop legs that finished more than a week ago
            keep = {k: v for k, v in self.legs.items() if v["s"] != "closed" or time.time() - v.get("ts", 0) < 7 * 86400}
            self.legs = keep
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(keep))
            tmp.replace(self.state_file)

    # ---------- helpers ----------
    def connect(self) -> None:
        self._login()
        self._sync(force=True)

    def contract(self, symbol: str) -> Contract:
        hit = self._contracts.get(symbol)
        if hit and time.time() - hit[0] < CONTRACT_TTL:
            return hit[1]
        c = self._find_contract(symbol)
        self._contracts[symbol] = (time.time(), c)
        self._by_id[str(c.id)] = c
        return c

    def _leg_contract(self, leg: dict) -> Contract:
        """The contract a leg was opened on - kept even after the front month rolls."""
        c = self._by_id.get(str(leg["cid"]))
        if not c:
            c = self._by_id[str(leg["cid"])] = self._contract_by_id(leg["cid"])
        return c

    @staticmethod
    def _px(c: Contract, x: Optional[float]) -> Optional[float]:
        if x is None:
            return None
        return round(round(x / c.tick) * c.tick, c.digits)

    @staticmethod
    def _exit_side(side: str) -> str:
        return "sell" if side == "buy" else "buy"

    def _cancel_quiet(self, oid):
        if oid:
            try:
                self._cancel(oid)
            except Exception as e:
                log.info("[%s] cancel %s: %s", self.name, oid, e)

    # ---------- keeping legs in step with the broker ----------
    def _protect(self, leg: dict):
        """Place the exit orders of a leg that just filled."""
        c = self._leg_contract(leg)
        leg["exits"] = True
        if not (leg.get("sl") or leg.get("tp")):
            return
        try:
            leg["sl_id"], leg["tp_id"] = self._place_exits(c, self._exit_side(leg["side"]), leg["qty"], leg.get("sl"), leg.get("tp"))
        except Exception as e:
            # Usually the market is already through the stop - get out instead of sitting unprotected
            bid, ask = self._quote(c)
            px = bid if leg["side"] == "buy" else ask
            past = leg.get("sl") and ((px <= leg["sl"]) if leg["side"] == "buy" else (px >= leg["sl"]))
            log.warning("[%s] couldn't place the exits of leg %s: %s", self.name, leg["ref"], e)
            if past:
                self._place(c, self._exit_side(leg["side"]), leg["qty"], "market")
                leg["s"] = "closed"
            else:
                leg["exits"] = False      # try again on the next sync
                raise

    def _sync(self, force: bool = False):
        now = time.time()
        if not force and now - self._synced < SYNC_SEC:
            return
        self._synced = now
        live = [L for L in self.legs.values() if L["s"] != "closed"]
        if not live:
            return
        ids = [i for L in live for i in (L["ref"], L.get("sl_id"), L.get("tp_id")) if i]
        st = self._order_states(ids)
        changed = False
        for L in live:
            if L["s"] == "pending":
                o = st.get(L["ref"])
                if o is None:
                    continue
                if o.status == "filled":
                    L.update(s="open", fill=o.fill_price or L.get("price"), qty=o.filled_qty or L["qty"], filled_at=now)
                    changed = True
                elif o.status == "cancelled":
                    L["s"], changed = "closed", True
                    continue
                else:
                    continue
            if L["s"] != "open":
                continue
            if not L.get("exits"):
                try:
                    self._protect(L)
                except Exception:
                    pass
                changed = True
            s_sl, s_tp = st.get(L.get("sl_id")), st.get(L.get("tp_id"))
            hit = next((o for o in (s_sl, s_tp) if o and o.status == "filled"), None)
            if hit:
                if not self.native_oco:      # one exit filled - the other must go before it fills too
                    other = L.get("tp_id") if hit is s_sl else L.get("sl_id")
                    if other and st.get(other) and st[other].status == "working":
                        self._cancel_quiet(other)
                L["s"], changed = "closed", True
        # Flattened outside the copier (platform close button, prop auto-liquidation)
        open_legs = [L for L in live if L["s"] == "open" and now - L.get("filled_at", 0) > FLAT_GRACE_SEC]
        if open_legs:
            net = self._net_positions()
            for L in open_legs:
                q = net.get(str(L["cid"]), (0, 0.0))[0]
                if q == 0 or (q > 0) != (L["side"] == "buy"):
                    self._cancel_quiet(L.get("sl_id"))
                    self._cancel_quiet(L.get("tp_id"))
                    L["s"], changed = "closed", True
                    log.info("[%s] leg %s closed outside the copier (no %s position on %s)",
                             self.name, L["ref"], L["side"], L["sym"])
        if changed:
            self._save()

    # ---------- Broker interface ----------
    def account(self) -> AccountInfo:
        bal, eq = self._balance()
        if eq is None:
            eq = bal
            for cid, (q, avg) in self._net_positions().items():
                if q:
                    c = self._by_id.get(cid) or self._contract_by_id(cid)
                    self._by_id[cid] = c
                    bid, ask = self._quote(c)
                    eq += ((bid if q > 0 else ask) - avg) * q * c.point_value
        return AccountInfo(bal, eq, self.currency)

    def spec(self, symbol: str) -> SymbolSpec:
        c = self.contract(symbol)
        return SymbolSpec(symbol, 1.0, float(self.max_contracts), 1.0, c.point_value, c.digits)

    def price(self, symbol: str, side: str) -> float:
        bid, ask = self._quote(self.contract(symbol))
        return ask if side == "buy" else bid

    def open(self, symbol, side, volume, order_type, entry, sl, tp, comment) -> int:
        c = self.contract(symbol)
        qty = int(math.floor(float(volume) + 1e-9))
        if qty < 1:
            raise ValueError(f"[{self.name}] {volume} is less than one {c.name} contract")
        self._sync(force=True)
        other = [L for L in self.legs.values() if L["s"] != "closed" and str(L["cid"]) == str(c.id) and L["side"] != side]
        q = self._net_positions().get(str(c.id), (0, 0.0))[0]
        if other or (q and (q > 0) != (side == "buy")):
            raise RuntimeError(f"[{self.name}] there is already an opposite {c.name} position - a futures account nets "
                               f"them into one, so this {side.upper()} isn't placed")
        kind = order_type if order_type in ("limit", "stop") else "market"
        price = self._px(c, entry) if kind != "market" else None
        oid = int(self._place(c, side, qty, kind, price))
        self.legs[oid] = dict(ref=oid, sym=symbol, cid=c.id, side=side, qty=qty, kind=kind, price=price,
                              sl=self._px(c, sl), tp=self._px(c, tp), s="pending", ts=time.time(),
                              sl_id=None, tp_id=None, exits=False, note=comment)
        self._save()
        if kind == "market":            # protect it right away instead of waiting for the next poll
            for _ in range(8):
                time.sleep(0.4)
                self._sync(force=True)
                if self.legs[oid]["s"] != "pending":
                    break
        return oid

    def positions(self) -> list[Position]:
        self._sync()
        out, quotes = [], {}
        for L in self.legs.values():
            if L["s"] != "open":
                continue
            c = self._leg_contract(L)
            try:
                if c.name not in quotes:
                    quotes[c.name] = self._quote(c)
                bid, ask = quotes[c.name]
                px = bid if L["side"] == "buy" else ask
            except Exception:
                px = L.get("fill") or 0.0
            d = 1 if L["side"] == "buy" else -1
            fill = L.get("fill") or px
            out.append(Position(L["ref"], L["sym"], L["side"], float(L["qty"]), fill, L.get("sl"), L.get("tp"),
                                round((px - fill) * d * L["qty"] * c.point_value, 2), px))
        return out

    def all_positions(self) -> list[Position]:
        """The account's net positions (also manual ones) - used when this account is a mirroring source.
        The ticket is derived from the contract, so it stays the same while the position is open."""
        net = {k: v for k, v in self._net_positions().items() if v[0]}
        if not net:
            return []
        try:
            working = self._working_orders()
        except Exception as e:
            log.info("[%s] working orders lookup failed: %s", self.name, e)
            working = []
        out = []
        for cid, (q, avg) in net.items():
            c = self._by_id.get(cid) or self._contract_by_id(cid)
            self._by_id[cid] = c
            side = "buy" if q > 0 else "sell"
            ex = [o for o in working if str(o["cid"]) == cid and o["side"] == self._exit_side(side) and o.get("price")]
            d = 1 if side == "buy" else -1
            stops = [o["price"] for o in ex if o["kind"] == "stop"]
            limits = [o["price"] for o in ex if o["kind"] == "limit"]
            sl = max(stops, key=lambda p: p * d) if stops else None       # the nearest stop protects first
            tp = min(limits, key=lambda p: p * d) if limits else None
            out.append(Position(zlib.crc32(cid.encode()), contract_root(c.name), side, float(abs(q)), avg, sl, tp))
        return out

    def resolve(self, ref) -> Optional[int]:
        self._sync()
        L = self.legs.get(int(ref))
        return L["ref"] if L and L["s"] == "open" else None

    def is_pending(self, ref) -> bool:
        self._sync()
        L = self.legs.get(int(ref))
        return bool(L and L["s"] == "pending")

    def leg_states(self, refs: list[int]) -> dict:
        self._sync(force=True)
        out = {}
        for r in refs:
            L = self.legs.get(int(r))
            out[r] = None if not L or L["s"] == "closed" else "pending" if L["s"] == "pending" else L["ref"]
        return out

    def modify(self, ticket, sl=None, tp=None) -> bool:
        L = self.legs.get(int(ticket))
        if not L or L["s"] == "closed":
            return False
        c = self._leg_contract(L)
        sl, tp = self._px(c, sl), self._px(c, tp)
        if L["s"] == "pending" or not L.get("exits"):
            L["sl"], L["tp"] = sl if sl is not None else L.get("sl"), tp if tp is not None else L.get("tp")
            self._save()
            return True
        ex = self._exit_side(L["side"])
        for level, kind, key, idk in ((sl, "stop", "sl", "sl_id"), (tp, "limit", "tp", "tp_id")):
            if level is None:
                continue
            if L.get(idk):
                self._modify(L[idk], c, ex, L["qty"], kind, level)
            else:
                L[idk] = self._place(c, ex, L["qty"], kind, level)
            L[key] = level
        self._save()
        return True

    def close(self, ticket, volume=None) -> bool:
        self._sync(force=True)
        L = self.legs.get(int(ticket))
        if not L or L["s"] != "open":
            return False
        q = L["qty"] if volume is None else min(L["qty"], int(math.floor(float(volume) + 1e-9)))
        if q < 1:
            log.info("[%s] close %s of leg %s: less than one contract - kept", self.name, volume, ticket)
            return False
        c, ex = self._leg_contract(L), self._exit_side(L["side"])
        if q >= L["qty"]:
            # exits first, so a stop can't fill on top of the closing order
            self._cancel_quiet(L.get("sl_id"))
            self._cancel_quiet(L.get("tp_id"))
            self._place(c, ex, q, "market")
            L["s"] = "closed"
        else:
            self._place(c, ex, q, "market")
            L["qty"] -= q
            for idk, kind, key in (("sl_id", "stop", "sl"), ("tp_id", "limit", "tp")):
                if L.get(idk):
                    self._modify(L[idk], c, ex, L["qty"], kind, L[key])
        self._save()
        return True

    def cancel_pending(self, ref) -> bool:
        L = self.legs.get(int(ref))
        if not L or L["s"] != "pending":
            return False
        try:
            self._cancel(L["ref"])
        except Exception as e:
            log.info("[%s] cancel %s: %s", self.name, ref, e)
            self._sync(force=True)
            return False
        L["s"] = "closed"
        self._save()
        return True
