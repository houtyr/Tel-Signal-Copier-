"""Tradovate adapter - also NinjaTrader prop accounts that run on Tradovate (Apex, Tradeify, Bulenox, ...).

Needs Tradovate API access on the login (the API add-on, then Settings -> API Access -> generate a key: that
gives the CID and secret). Prices come from Tradovate's market-data WebSocket, which needs a market data
subscription that allows API use."""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import requests

from .futures_base import Contract, FuturesBroker, OrderState, MONTH_CODE, contract_root

log = logging.getLogger("tradovate")

REST = {"demo": "https://demo.tradovateapi.com/v1", "live": "https://live.tradovateapi.com/v1"}
MD_WS = "wss://md.tradovateapi.com/v1/websocket"
RENEW_BEFORE_SEC = 15 * 60
READ_SEC = 1.0
ORDER_TYPE = {"market": "Market", "limit": "Limit", "stop": "Stop"}
ACTION = {"buy": "Buy", "sell": "Sell"}
DONE = {"Canceled", "Expired", "Rejected"}


class _Quotes(threading.Thread):
    """Keeps a market-data WebSocket open and the latest bid/ask of every contract asked for."""

    def __init__(self, token_fn, name: str):
        super().__init__(daemon=True, name=f"tradovate-md-{name}")
        self.token_fn = token_fn
        self.want: dict[str, int] = {}          # contract name -> contract id
        self.q: dict[int, tuple[float, float, float]] = {}   # contract id -> (bid, ask, time)
        self.error = ""
        self.lock = threading.Lock()

    def watch(self, name: str, cid: int):
        with self.lock:
            self.want[name] = int(cid)

    def run(self):
        from websockets.sync.client import connect
        while True:
            try:
                with connect(MD_WS, open_timeout=10, max_size=2 ** 22) as ws:
                    self._session(ws)
            except Exception as e:
                self.error = str(e)
                log.info("market data connection: %s - reconnecting", e)
            time.sleep(3)

    def _session(self, ws):
        rid, sent, beat = 1, set(), time.time()
        ws.send(f"authorize\n0\n\n{self.token_fn()}")
        while True:
            if time.time() - beat > 2.5:
                ws.send("[]")
                beat = time.time()
            with self.lock:
                new = [n for n in self.want if n not in sent]
            for n in new:
                ws.send(f"md/subscribequote\n{rid}\n\n{json.dumps({'symbol': n})}")
                rid += 1
                sent.add(n)
            try:
                frame = ws.recv(timeout=1)
            except TimeoutError:
                continue
            if not isinstance(frame, str) or not frame.startswith("a"):
                if isinstance(frame, str) and frame.startswith("c"):
                    raise RuntimeError("server closed the market data connection")
                continue
            data = json.loads(frame[1:])
            for m in data if isinstance(data, list) else [data]:
                if m.get("i") == 0 and m.get("s") not in (None, 200):
                    raise RuntimeError(f"market data login refused ({m.get('s')}: {m.get('d')})")
                if m.get("e") != "md":
                    continue
                for qt in (m.get("d") or {}).get("quotes") or []:
                    e = qt.get("entries") or {}
                    bid, ask = (e.get("Bid") or {}).get("price"), (e.get("Offer") or {}).get("price")
                    cid = int(qt.get("contractId") or 0)
                    old = self.q.get(cid, (None, None, 0))
                    bid, ask = bid if bid is not None else old[0], ask if ask is not None else old[1]
                    if bid is not None and ask is not None:
                        self.q[cid] = (float(bid), float(ask), time.time())
                        self.error = ""


class TradovateBroker(FuturesBroker):
    platform = "tradovate"
    native_oco = True

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.base = REST["live" if str(cfg.get("environment_tv") or "demo").lower() == "live" else "demo"]
        self.http = requests.Session()
        self.token = self.md_token = ""
        self.expires = 0.0
        self.account_id: Optional[int] = None
        self.account_spec = ""
        self._cache: dict[str, tuple[float, object]] = {}
        self._fills: dict[int, tuple[float, int]] = {}
        self._quotes: Optional[_Quotes] = None

    # ---------- transport ----------
    def _req(self, method: str, path: str, body: Optional[dict] = None, auth: bool = True, params: Optional[dict] = None):
        if auth and self.expires and time.time() > self.expires - RENEW_BEFORE_SEC:
            self._renew()
        body = dict(body or {}) if body is not None else None
        for _ in range(3):
            h = {"Authorization": f"Bearer {self.token}"} if auth else {}
            r = self.http.request(method, self.base + path, json=body, params=params, headers=h, timeout=15)
            if r.status_code == 429:
                raise RuntimeError("Tradovate rate limit (429 Too Many Requests)")
            if r.status_code == 401 and auth:
                self._login()
                continue
            r.raise_for_status()
            d = r.json() if r.content else {}
            if isinstance(d, dict) and d.get("p-ticket"):
                # Tradovate's time penalty: wait p-time seconds, then resend with the ticket
                if d.get("p-captcha"):
                    raise RuntimeError("Tradovate wants a captcha for this login - log in on the Tradovate website, "
                                       "then try again in an hour")
                time.sleep(min(float(d.get("p-time") or 1), 30))
                body = {**(body or {}), "p-ticket": d["p-ticket"]}
                continue
            return d
        raise RuntimeError(f"Tradovate {path}: request kept being refused")

    def _read(self, key: str, fn, ttl: float = READ_SEC):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (time.time(), val)
        return val

    def _expire(self):
        self._cache = {k: (0.0, v) for k, (_, v) in self._cache.items()}

    @staticmethod
    def _check(d: dict, what: str):
        if not isinstance(d, dict) or d.get("errorText") or d.get("failureReason") not in (None, "Success"):
            raise RuntimeError(f"Tradovate refused {what}: {d.get('failureText') or d.get('errorText') or d.get('failureReason')}")
        return d

    # ---------- login / account ----------
    def _login(self) -> None:
        c = self.cfg
        if not (c.get("username") and c.get("password") and c.get("cid") and c.get("sec")):
            raise RuntimeError(f"[{self.name}] Tradovate needs username, password, CID and secret (API key)")
        body = {"name": c["username"], "password": c["password"], "appId": c.get("app_id") or "tg-copier",
                "appVersion": "1.0", "cid": str(c["cid"]), "sec": c["sec"],
                "deviceId": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"tg-copier-{self.name}"))}
        d = self._req("POST", "/auth/accesstokenrequest", body, auth=False)
        if not d.get("accessToken"):
            raise RuntimeError(f"[{self.name}] Tradovate login failed: {d.get('errorText') or d}")
        self._set_token(d)
        if self.account_id is None:
            self._pick_account()

    def _renew(self):
        try:
            self.expires = 0.0                 # don't recurse into another renew
            self._set_token(self._req("GET", "/auth/renewaccesstoken"))
        except Exception as e:
            log.info("[%s] token renew failed (%s) - logging in again", self.name, e)
            self._login()

    def _set_token(self, d: dict):
        self.token = d["accessToken"]
        self.md_token = d.get("mdAccessToken") or d["accessToken"]
        try:
            self.expires = datetime.fromisoformat(d["expirationTime"].replace("Z", "+00:00")).timestamp()
        except Exception:
            self.expires = time.time() + 60 * 60

    def _pick_account(self):
        want = str(self.cfg.get("account") or "").strip()
        accts = [a for a in self._req("GET", "/account/list") or [] if a.get("active", True)]
        pick = [a for a in accts if want and want in (str(a.get("id")), str(a.get("name")))] or (accts if not want and len(accts) == 1 else [])
        if not pick:
            names = ", ".join(f"{a.get('name')} (id {a.get('id')})" for a in accts) or "none"
            raise RuntimeError(f"[{self.name}] {'account ' + want + ' not found' if want else 'several accounts on this login'}"
                               f" - put one of these in 'Account': {names}")
        self.account_id, self.account_spec = int(pick[0]["id"]), str(pick[0]["name"])

    def _balance(self):
        d = self._read("cash", lambda: self._req("POST", "/cashBalance/getcashbalancesnapshot", {"accountId": self.account_id}), 3.0)
        bal = float(d.get("totalCashValue") or 0.0)
        if d.get("netLiq"):
            return bal, float(d["netLiq"])
        return bal, bal + float(d.get("openPnL") or 0.0)

    # ---------- contracts / prices ----------
    def _with_product(self, con: dict) -> Contract:
        mat = self._req("GET", "/contractMaturity/item", params={"id": con["contractMaturityId"]})
        prod = self._req("GET", "/product/item", params={"id": mat["productId"]})
        return Contract(int(con["id"]), str(con["name"]), float(prod["tickSize"]), float(prod["valuePerPoint"]))

    def _find_contract(self, symbol: str) -> Contract:
        sym = symbol.upper()
        if MONTH_CODE.match(sym):
            con = self._req("GET", "/contract/find", params={"name": sym})
            if con and con.get("id"):
                return self._with_product(con)
        cands = [c for c in self._req("GET", "/contract/suggest", params={"t": sym, "l": 12}) or []
                 if contract_root(str(c.get("name", ""))) == sym]
        best = None
        for con in cands:
            mat = self._req("GET", "/contractMaturity/item", params={"id": con["contractMaturityId"]})
            if mat.get("isFront"):
                best = con
                break
            exp = str(mat.get("expirationDate") or "")
            if exp > datetime.now(timezone.utc).isoformat() and (best is None or exp < best["_exp"]):
                best = {**con, "_exp": exp}
        if not best:
            raise ValueError(f"[{self.name}] no Tradovate contract for {symbol} - map the signal symbol to a futures "
                             f"root like MGC, GC, MES or NQ")
        return self._with_product(best)

    def _contract_by_id(self, cid) -> Contract:
        return self._with_product(self._req("GET", "/contract/item", params={"id": int(cid)}))

    def _quote(self, c: Contract):
        if self._quotes is None:
            self._quotes = _Quotes(lambda: self.md_token, self.name)
            self._quotes.start()
        self._quotes.watch(c.name, c.id)
        for _ in range(30):                     # first quote of a new contract takes a moment
            q = self._quotes.q.get(int(c.id))
            if q and time.time() - q[2] < 120:
                return q[0], q[1]
            time.sleep(0.2)
        raise RuntimeError(f"[{self.name}] no live price for {c.name} from Tradovate market data"
                           f"{' (' + self._quotes.error + ')' if self._quotes.error else ''} - check the market data "
                           f"subscription allows API use, and that the market is open")

    # ---------- orders / positions ----------
    def _net_positions(self) -> dict:
        rows = self._read("positions", lambda: self._req("GET", "/position/list") or [])
        return {str(p["contractId"]): (int(p.get("netPos") or 0), float(p.get("netPrice") or 0.0))
                for p in rows if int(p.get("accountId") or 0) == self.account_id}

    def _orders(self) -> list[dict]:
        return self._read("orders", lambda: self._req("GET", "/order/list") or [])

    def _fill_price(self, oid: int) -> tuple[Optional[float], int]:
        if oid not in self._fills:
            rows = [f for f in self._read("fills", lambda: self._req("GET", "/fill/list") or [])
                    if int(f.get("orderId") or 0) == oid and f.get("active", True)]
            qty = sum(int(f.get("qty") or 0) for f in rows)
            if not qty:
                self._cache.pop("fills", None)
                return None, 0
            self._fills[oid] = (sum(float(f["price"]) * int(f["qty"]) for f in rows) / qty, qty)
        return self._fills[oid]

    def _order_states(self, ids: list[int]) -> dict[int, OrderState]:
        want, out = set(int(i) for i in ids), {}
        for o in self._orders():
            oid = int(o.get("id") or 0)
            if oid not in want:
                continue
            s = str(o.get("ordStatus"))
            if s in ("Filled", "Completed"):
                px, qty = self._fill_price(oid)
                out[oid] = OrderState("filled", px, qty)
            elif s in DONE:
                out[oid] = OrderState("cancelled")
            else:
                out[oid] = OrderState("working")
        return out

    def _working_orders(self) -> list[dict]:
        out = []
        for o in self._orders():
            if o.get("ordStatus") != "Working" or int(o.get("accountId") or 0) != self.account_id:
                continue
            try:
                vers = self._read(f"ver:{o['id']}", lambda: self._req("GET", "/orderVersion/deps", params={"masterid": o["id"]}), 5.0)
                v = vers[-1] if vers else {}
            except Exception:
                v = {}
            kind = {"Stop": "stop", "Limit": "limit"}.get(str(v.get("orderType")))
            if kind:
                px = v.get("stopPrice") if kind == "stop" else v.get("price")
                out.append({"id": int(o["id"]), "cid": str(o.get("contractId")), "side": str(o.get("action", "")).lower(),
                            "kind": kind, "price": float(px) if px else None, "qty": int(v.get("orderQty") or 0)})
        return out

    def _order_body(self, c: Contract, side: str, qty: int, kind: str, price: Optional[float]) -> dict:
        b = {"action": ACTION[side], "orderType": ORDER_TYPE[kind]}
        if kind == "limit":
            b["price"] = self._px(c, price)
        elif kind == "stop":
            b["stopPrice"] = self._px(c, price)
        if kind != "market":
            b["timeInForce"] = "GTC"
        return b

    def _place(self, c: Contract, side: str, qty: int, kind: str, price: Optional[float] = None) -> int:
        body = {"accountSpec": self.account_spec, "accountId": self.account_id, "symbol": c.name,
                "orderQty": int(qty), "isAutomated": True, **self._order_body(c, side, qty, kind, price)}
        d = self._check(self._req("POST", "/order/placeorder", body), f"the {side} {kind} order for {c.name}")
        self._expire()
        if not d.get("orderId"):
            raise RuntimeError(f"[{self.name}] Tradovate didn't return an order id for {side} {kind} {c.name}")
        return int(d["orderId"])

    def _place_exits(self, c: Contract, side: str, qty: int, sl: Optional[float], tp: Optional[float]):
        if not (sl and tp):
            return super()._place_exits(c, side, qty, sl, tp)
        # stop + target as one OCO pair: when one fills, Tradovate cancels the other
        body = {"accountSpec": self.account_spec, "accountId": self.account_id, "symbol": c.name, "orderQty": int(qty),
                "isAutomated": True, **self._order_body(c, side, qty, "stop", sl),
                "other": self._order_body(c, side, qty, "limit", tp)}
        d = self._check(self._req("POST", "/order/placeoco", body), f"the stop/target for {c.name}")
        self._expire()
        return int(d["orderId"]), int(d["ocoId"]) if d.get("ocoId") else None

    def _modify(self, oid: int, c: Contract, side: str, qty: int, kind: str, price: float) -> None:
        body = {"orderId": int(oid), "orderQty": int(qty), "isAutomated": True,
                **{k: v for k, v in self._order_body(c, side, qty, kind, price).items() if k != "action"}}
        self._check(self._req("POST", "/order/modifyorder", body), f"the change to order {oid}")
        self._expire()

    def _cancel(self, oid: int) -> None:
        self._check(self._req("POST", "/order/cancelorder", {"orderId": int(oid), "isAutomated": True}), f"cancelling order {oid}")
        self._expire()
