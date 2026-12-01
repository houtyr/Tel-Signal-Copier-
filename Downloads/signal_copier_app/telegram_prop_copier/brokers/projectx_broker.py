"""ProjectX Gateway API adapter - TopstepX and the other prop firms built on ProjectX.

Login is your platform username plus an API key (TopstepX: Settings -> API, needs the ProjectX API
subscription). Docs: https://gateway.docs.projectx.com"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from .futures_base import Contract, FuturesBroker, OrderState, contract_root

log = logging.getLogger("projectx")

TOKEN_TTL = 23 * 3600         # tokens last 24h
ORDER_TYPE = {"limit": 1, "market": 2, "stop": 4}
KIND = {1: "limit", 4: "stop"}
SIDE = {"buy": 0, "sell": 1}
FILLED, DONE = {2}, {3, 4, 5}           # filled / cancelled, expired, rejected
QUOTE_SEC = 2.0               # bars are limited to 50 requests per 30s - share one per contract per 2s
READ_SEC = 1.0
QUIET_SEC = 15.0


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class ProjectXBroker(FuturesBroker):
    platform = "projectx"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.base = (cfg.get("api_url") or "https://api.topstepx.com").rstrip("/")
        self.live_data = str(cfg.get("live_data") or "").lower() in ("1", "true", "yes")
        self.http = requests.Session()
        self.token, self.token_at = "", 0.0
        self.account_id: Optional[int] = None
        self._cache: dict[str, tuple[float, object]] = {}
        self._quiet_until = 0.0

    # ---------- transport ----------
    def _post(self, path: str, body: dict, auth: bool = True):
        if time.time() < self._quiet_until:
            raise RuntimeError("ProjectX rate limit (429) - waiting before the next request")
        if auth and time.time() - self.token_at > TOKEN_TTL:
            self._login()
        for attempt in (0, 1):
            h = {"Authorization": f"Bearer {self.token}"} if auth else {}
            r = self.http.post(self.base + path, json=body, headers=h, timeout=15)
            if r.status_code == 401 and auth and attempt == 0:
                self._login()
                continue
            if r.status_code == 429:
                self._quiet_until = time.time() + QUIET_SEC
                raise RuntimeError(f"ProjectX rate limit (429 Too Many Requests) - slowing down for {QUIET_SEC:.0f}s")
            r.raise_for_status()
            d = r.json()
            if not d.get("success", True):
                raise RuntimeError(f"ProjectX {path}: {d.get('errorMessage') or 'error code ' + str(d.get('errorCode'))}")
            return d
        raise RuntimeError(f"ProjectX {path}: not authorised - check the username and API key")

    def _read(self, key: str, fn, ttl: float = READ_SEC):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (time.time(), val)
        return val

    def _expire(self):
        """An order changed - the next read of orders/positions must come from the broker."""
        self._cache = {k: (t if k.startswith("quote:") else 0.0, v) for k, (t, v) in self._cache.items()}

    # ---------- login / account ----------
    def _login(self) -> None:
        user, key = self.cfg.get("username"), self.cfg.get("api_key")
        if not user or not key:
            raise RuntimeError(f"[{self.name}] ProjectX needs your username and API key")
        d = self._post("/api/Auth/loginKey", {"userName": user, "apiKey": key}, auth=False)
        if not d.get("token"):
            raise RuntimeError(f"[{self.name}] ProjectX login failed: {d.get('errorMessage') or d.get('errorCode')}")
        self.token, self.token_at = d["token"], time.time()
        if self.account_id is None:
            self.account_id = self._pick_account()

    def _accounts(self) -> list[dict]:
        return self._post("/api/Account/search", {"onlyActiveAccounts": True}).get("accounts") or []

    def _pick_account(self) -> int:
        want = str(self.cfg.get("account") or "").strip()
        accts = self._accounts()
        for a in accts:
            if want and want in (str(a.get("id")), str(a.get("name"))):
                return int(a["id"])
        if not want and len(accts) == 1:
            return int(accts[0]["id"])
        names = ", ".join(f"{a.get('name')} (id {a.get('id')})" for a in accts) or "none"
        raise RuntimeError(f"[{self.name}] {'account ' + want + ' not found' if want else 'several accounts on this login'}"
                           f" - put one of these in 'Account': {names}")

    def _balance(self):
        accts = self._read("accounts", self._accounts, 5.0)
        a = next((x for x in accts if int(x["id"]) == self.account_id), None)
        if a is None:
            raise RuntimeError(f"[{self.name}] account {self.account_id} is no longer active on ProjectX")
        return float(a.get("balance") or 0.0), None

    # ---------- contracts / prices ----------
    @staticmethod
    def _contract(d: dict) -> Contract:
        tick = float(d.get("tickSize") or 0.01)
        return Contract(str(d["id"]), str(d.get("name") or d["id"]), tick, float(d.get("tickValue") or 0) / tick)

    def _find_contract(self, symbol: str) -> Contract:
        sym = symbol.upper()
        found = self._post("/api/Contract/search", {"searchText": contract_root(sym), "live": self.live_data}).get("contracts") or []
        exact = [c for c in found if str(c.get("name", "")).upper() == sym]
        same_root = [c for c in found if contract_root(str(c.get("name", ""))) == sym]
        pick = exact or [c for c in same_root if c.get("activeContract")] or same_root
        if not pick:
            raise ValueError(f"[{self.name}] no ProjectX contract for {symbol} - map the signal symbol to a futures "
                             f"root like MGC, GC, MES or NQ")
        return self._contract(pick[0])

    def _contract_by_id(self, cid) -> Contract:
        d = self._post("/api/Contract/searchById", {"contractId": str(cid)}).get("contract")
        if not d:
            raise ValueError(f"[{self.name}] unknown contract {cid}")
        return self._contract(d)

    def _quote(self, c: Contract):
        def fetch():
            now = time.time()
            bars = self._post("/api/History/retrieveBars", {
                "contractId": c.id, "live": self.live_data, "startTime": _iso(now - 1800), "endTime": _iso(now + 60),
                "unit": 2, "unitNumber": 1, "limit": 2, "includePartialBar": True}).get("bars") or []
            if not bars:
                raise RuntimeError(f"[{self.name}] no recent price for {c.name} (market closed?)")
            last = float(max(bars, key=lambda b: b["t"])["c"])
            return last - c.tick / 2, last + c.tick / 2     # bars carry trades only - assume a one-tick spread
        return self._read(f"quote:{c.id}", fetch, QUOTE_SEC)

    # ---------- orders / positions ----------
    def _net_positions(self) -> dict:
        rows = self._read("positions", lambda: self._post("/api/Position/searchOpen",
                                                          {"accountId": self.account_id}).get("positions") or [])
        out = {}
        for p in rows:
            q = int(p.get("size") or 0) * (1 if int(p.get("type") or 1) == 1 else -1)    # type 1 long, 2 short
            out[str(p["contractId"])] = (q, float(p.get("averagePrice") or 0.0))
        return out

    def _order_states(self, ids: list[int]) -> dict[int, OrderState]:
        if not ids:
            return {}
        since = min((L["ts"] for L in self.legs.values() if L["s"] != "closed"), default=time.time()) - 3600
        rows = self._read("orders", lambda: self._post("/api/Order/search", {
            "accountId": self.account_id, "startTimestamp": _iso(since)}).get("orders") or [])
        want, out = set(int(i) for i in ids), {}
        for o in rows:
            oid = int(o["id"])
            if oid not in want:
                continue
            s = int(o.get("status") or 0)
            st = "filled" if s in FILLED else "cancelled" if s in DONE else "working"
            out[oid] = OrderState(st, float(o["filledPrice"]) if o.get("filledPrice") else None, int(o.get("fillVolume") or 0))
        return out

    def _working_orders(self) -> list[dict]:
        rows = self._read("open_orders", lambda: self._post("/api/Order/searchOpen",
                                                            {"accountId": self.account_id}).get("orders") or [])
        out = []
        for o in rows:
            kind = KIND.get(int(o.get("type") or 0))
            if kind:
                px = o.get("stopPrice") if kind == "stop" else o.get("limitPrice")
                out.append({"id": int(o["id"]), "cid": str(o["contractId"]), "side": "buy" if int(o.get("side") or 0) == 0 else "sell",
                            "kind": kind, "price": float(px) if px else None, "qty": int(o.get("size") or 0)})
        return out

    def _place(self, c: Contract, side: str, qty: int, kind: str, price: Optional[float] = None) -> int:
        body = {"accountId": self.account_id, "contractId": c.id, "type": ORDER_TYPE[kind], "side": SIDE[side],
                "size": int(qty), "customTag": f"tgc-{uuid.uuid4().hex[:16]}"}
        if kind == "limit":
            body["limitPrice"] = self._px(c, price)
        elif kind == "stop":
            body["stopPrice"] = self._px(c, price)
        d = self._post("/api/Order/place", body)
        self._expire()
        if not d.get("orderId"):
            raise RuntimeError(f"[{self.name}] ProjectX didn't accept the {side} {kind} order for {c.name}")
        return int(d["orderId"])

    def _modify(self, oid: int, c: Contract, side: str, qty: int, kind: str, price: float) -> None:
        body = {"accountId": self.account_id, "orderId": int(oid), "size": int(qty)}
        body["stopPrice" if kind == "stop" else "limitPrice"] = self._px(c, price)
        self._post("/api/Order/modify", body)
        self._expire()

    def _cancel(self, oid: int) -> None:
        self._post("/api/Order/cancel", {"accountId": self.account_id, "orderId": int(oid)})
        self._expire()
