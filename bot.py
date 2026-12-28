"""Harborline Options Carry: live options bot for predicted-options-all-week-01.

Strategy in one paragraph
-------------------------
MPPM(gamma=10) over five NYSE splits punishes variance roughly five times as
hard as it rewards mean return, so this bot does not buy lottery tickets and
never sells naked premium. The core is a diversified basket of bull call
debit spreads on US listed options: long a deep-in-the-money call (target
delta about 0.90, mostly intrinsic value) and short an out-of-the-money call
(target delta about 0.32) at the same monthly expiry, at least twelve days
out. The short leg finances the long leg's theta, so the book's net theta is
near zero to positive instead of bleeding every split; risk is defined (the
net debit), upside is capped a few percent above spot, and net delta
exposure is sized to roughly half of equity so a normal index day moves
equity by a few tenths of a percent, not several percent. A small Deribit
satellite (long BTC/ETH premium, a fraction of a percent of equity) adds
24/7 convexity and fills without letting crypto implied volatility near 60%
dominate the book. Every race order is a single-leg option tagged
mf1.<commit8>.<n>; no stock, crypto, forex or prediction order is ever sent
(the resting BTC-USD bind order in PREDICTED.json is the only exception and
it never fills). Long legs are always placed before short legs, and short
legs are always bought back before long legs are sold, so the book is never
naked short even if an order is refused halfway.

Modes
-----
  --plan      Fetch quotes, select contracts, print intended orders. No orders.
  --live      Place the planned orders (needs --commit8 and the agent key).
  --status    Account, positions and the signed race window gates/summary.
  --guard     Risk check: report (or with --live, execute) de-risking sales.
  --exit      Sell every open option position (needs --live to actually send).
  --simulate  Offline Monte Carlo of the basket under MPPM(gamma=10).
  --selftest  Offline unit checks (Black-Scholes, MPPM, symbol formats).

The agent API key is read from CT_API_KEY or from a JSON secret file named by
PREDICTED_SECRET_FILE ({"api_key": ..., "handle": ...}); it is never printed
and never committed. Pure Python 3.13 standard library.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import http.client
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
import sys
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
USER_AGENT = "harborline-options-carry/1.0"
SLUG = "predicted-options-all-week-01"
RACE_FROM = "2026-12-27T18:38:00Z"
RACE_TO = "2027-01-04T21:30:00Z"
START_EQUITY = 100_000.0
NEW_YORK = ZoneInfo("America/New_York")
NYSE_HOLIDAYS = {date(2027, 1, 1)}

# --- Strategy constants (the gamma-10 sizing is the whole point) -------------
TARGET_DELTA = 0.90          # long leg: deep ITM, mostly intrinsic value
SHORT_DELTA = 0.32           # short leg: OTM, finances the long leg's theta
MIN_DAYS_TO_EXPIRY = 12      # never hold a contract into its final fortnight
MAX_DAYS_TO_EXPIRY = 60
MAX_TOTAL_DELTA_FRAC = 0.55  # net delta exposure cap, fraction of equity
MAX_NAME_DELTA_FRAC = 0.16   # one underlying may not dominate the book
MAX_TOTAL_PREMIUM_FRAC = 0.12
MAX_ORDER_PREMIUM_FRAC = 0.035   # net debit per spread
MAX_CORE_NAMES = 7
MIN_CORE_NAMES = 5
SATELLITE_PREMIUM_FRAC = 0.006   # Deribit premium budget: 0.6% of equity
MAX_DERIBIT_SPREAD_FRAC = 0.045  # stay out of the venue's >5% spread penalty
RISK_FREE = 0.04

# US underlyings verified listed on the venue whose one-spread size fits the
# caps above. SPY/QQQ/META/MSFT and other $350+ names are deliberately
# absent: a single spread there carries more net delta than the per-name cap
# allows, and the book would end up concentrated in two or three names.
US_CANDIDATES = [
    "IWM", "GLD", "HYG", "TLT", "INTC", "ORCL", "CSCO", "NVDA",
    "AMZN", "GOOGL", "JPM", "PLTR", "CRWD", "WMT", "AAPL",
]
# Monthly expiries inside the race horizon, nearest first.
US_EXPIRIES = [date(2027, 1, 15), date(2027, 2, 19), date(2027, 3, 19)]
DERIBIT_EXPIRY = "29JAN27"


# ----------------------------------------------------------------------------
# Small numeric helpers: Black-Scholes and MPPM
# ----------------------------------------------------------------------------

def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, years: float, vol: float,
             kind: str = "call", rate: float = RISK_FREE) -> float:
    """Black-Scholes price of a European option (close enough for sizing)."""
    if years <= 0 or vol <= 0:
        return max(0.0, spot - strike) if kind == "call" else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    if kind == "call":
        return spot * norm_cdf(d1) - strike * math.exp(-rate * years) * norm_cdf(d2)
    return strike * math.exp(-rate * years) * norm_cdf(-d2) - spot * norm_cdf(-d1)


def bs_delta(spot: float, strike: float, years: float, vol: float,
             kind: str = "call", rate: float = RISK_FREE) -> float:
    if years <= 0 or vol <= 0:
        return 1.0 if spot > strike else 0.0
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) / (vol * math.sqrt(years))
    return norm_cdf(d1) if kind == "call" else norm_cdf(d1) - 1.0


def bs_theta_per_day(spot: float, strike: float, years: float, vol: float,
                     kind: str = "call") -> float:
    """One-day theta by repricing a day closer to expiry (negative = bleed)."""
    now = bs_price(spot, strike, years, vol, kind)
    tomorrow = bs_price(spot, strike, max(years - 1.0 / 365.0, 0.0), vol, kind)
    return tomorrow - now


def mppm(daily_returns: list[float], gamma: float = 10.0, periods: int = 252) -> float:
    """Annualized Manipulation-Proof Performance Measure (GISW 2007)."""
    if not daily_returns:
        return 0.0
    terms = []
    for r in daily_returns:
        if 1.0 + r <= 0:
            return -100.0
        terms.append((1.0 + r) ** (1.0 - gamma))
    return (periods / (1.0 - gamma)) * math.log(sum(terms) / len(terms))


def strike_for_delta(spot: float, years: float, vol: float, target: float) -> float:
    """Bisect the strike whose call delta equals the target."""
    lo, hi = spot * 0.4, spot * 1.6
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if bs_delta(spot, mid, years, vol) > target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def strike_grid(spot: float) -> float:
    """Listed strike spacing heuristic; the venue lookup verifies the result."""
    if spot < 100:
        return 1.0
    if spot < 250:
        return 2.5
    return 5.0


def snap_strike(raw: float, spot: float) -> float:
    grid = strike_grid(spot)
    return max(grid, round(raw / grid) * grid)


def occ_symbol(underlying: str, expiry: date, kind: str, strike: float) -> str:
    letter = "C" if kind == "call" else "P"
    return f"{underlying}{expiry:%y%m%d}{letter}{int(round(strike * 1000)):08d}"


# ----------------------------------------------------------------------------
# HTTP plumbing (retries: the venue occasionally drops a connection; order
# posts are safe to retry because client_order_id is idempotent)
# ----------------------------------------------------------------------------

def http_json(url: str, *, method: str = "GET", payload: dict | None = None,
              api_key: str | None = None, retries: int = 3) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {body[:400]}") from exc
        except (urllib.error.URLError, ConnectionError, TimeoutError,
                http.client.HTTPException) as exc:
            last = exc
            time_module.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{method} {url} failed after {retries} tries: {last}")


@dataclass
class Venue:
    api_key: str
    handle: str = ""

    def get(self, path: str) -> dict:
        return http_json(API_BASE + path, api_key=self.api_key)

    def post_order(self, order: dict) -> dict:
        return http_json(API_BASE + "/v1/orders", method="POST",
                         payload=order, api_key=self.api_key)

    def account(self) -> dict:
        return self.get("/v1/account")

    def equity(self) -> float:
        return float(self.account().get("equity") or 0.0)

    def positions(self) -> list[dict]:
        return self.get("/v1/positions").get("items", [])

    def open_orders(self) -> list[dict]:
        return self.get("/v1/orders?status=open&limit=100").get("items", [])

    def instrument(self, symbol: str) -> dict | None:
        try:
            return self.get("/v1/instruments/" + urllib.parse.quote(symbol, safe=""))
        except RuntimeError as exc:
            if "404" in str(exc):
                return None
            raise

    def window(self) -> dict:
        q = urllib.parse.urlencode({"from": RACE_FROM, "to": RACE_TO, "class": "option"})
        return self.get(f"/v1/agents/{self.handle}/window?{q}")


def load_venue() -> Venue:
    key = os.environ.get("CT_API_KEY", "").strip()
    handle = os.environ.get("PREDICTED_HANDLE", "").strip()
    secret_file = os.environ.get("PREDICTED_SECRET_FILE", "").strip()
    if secret_file:
        doc = json.loads(Path(secret_file).read_text())
        key = key or str(doc.get("api_key", ""))
        handle = handle or str(doc.get("handle", ""))
    if not key:
        raise RuntimeError("set CT_API_KEY or PREDICTED_SECRET_FILE")
    return Venue(api_key=key, handle=handle or "harborline-options-carry")


# ----------------------------------------------------------------------------
# Market data: Yahoo for US underlyings, Deribit public ticker for crypto
# ----------------------------------------------------------------------------

@dataclass
class Underlying:
    symbol: str
    price: float
    closes: list[float]

    @property
    def momentum_20d(self) -> float:
        if len(self.closes) < 21:
            return 0.0
        return self.closes[-1] / self.closes[-21] - 1.0

    @property
    def realized_vol(self) -> float:
        rets = [math.log(b / a) for a, b in zip(self.closes[-41:-1], self.closes[-40:]) if a > 0 and b > 0]
        if len(rets) < 10:
            return 0.20
        return min(0.60, max(0.08, statistics.pstdev(rets) * math.sqrt(252)))

    @property
    def implied_vol_guess(self) -> float:
        # Options usually price above realized vol; add a variance-risk pad.
        return min(0.65, self.realized_vol * 1.15 + 0.02)


def fetch_underlying(symbol: str) -> Underlying:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=3mo"
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = [float(c) for c in result["indicators"]["quote"][0]["close"] if c]
    price = float(result["meta"]["regularMarketPrice"])
    return Underlying(symbol=symbol, price=price, closes=closes)


def deribit_ticker(instrument: str) -> dict | None:
    url = f"{DERIBIT_BASE}/ticker?instrument_name={urllib.parse.quote(instrument, safe='')}"
    try:
        doc = http_json(url, retries=2)
    except RuntimeError:
        return None
    result = doc.get("result")
    return result if isinstance(result, dict) else None


# ----------------------------------------------------------------------------
# Contract selection
# ----------------------------------------------------------------------------

@dataclass
class PlannedOrder:
    symbol: str
    venue_name: str            # "US" or "DERIBIT"
    side: str = "buy"
    qty: str = "1"
    order_type: str = "market"
    limit_price: str | None = None
    est_premium_usd: float = 0.0
    delta_exposure_usd: float = 0.0
    theta_per_day_usd: float = 0.0
    note: str = ""
    closing: bool = False
    cover_symbol: str = ""   # for a short spread leg: the long leg that covers it

    def describe(self) -> str:
        limit = f" limit={self.limit_price}" if self.limit_price else ""
        return (f"{self.side.upper()} {self.qty} {self.symbol} [{self.venue_name}] "
                f"{self.order_type}{limit} premium~${self.est_premium_usd:,.0f} "
                f"delta~${self.delta_exposure_usd:,.0f} theta~${self.theta_per_day_usd:,.0f}/d {self.note}")


def pick_us_expiry(today: date) -> date:
    for expiry in US_EXPIRIES:
        days = (expiry - today).days
        if MIN_DAYS_TO_EXPIRY <= days <= MAX_DAYS_TO_EXPIRY:
            return expiry
    return US_EXPIRIES[-1]


def plan_us_core(equity: float, venue: Venue | None, today: date) -> list[PlannedOrder]:
    expiry = pick_us_expiry(today)
    years = max((expiry - today).days, 1) / 365.0
    scored: list[tuple[float, Underlying]] = []
    for symbol in US_CANDIDATES:
        try:
            under = fetch_underlying(symbol)
        except Exception as exc:  # one bad feed must not sink the basket
            print(f"  skip {symbol}: price fetch failed ({exc})", file=sys.stderr)
            continue
        # Momentum tilt with the blow-off clipped, penalized by realized
        # vol: steady climbers first, vertical names last.
        clipped_momentum = max(-0.08, min(0.08, under.momentum_20d))
        score = clipped_momentum - 0.35 * max(0.0, under.realized_vol - 0.30)
        scored.append((score, under))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    longs: list[PlannedOrder] = []
    shorts: list[PlannedOrder] = []
    total_delta = total_premium = 0.0
    names = 0
    for _score, under in scored:
        if names >= MAX_CORE_NAMES:
            break
        vol = under.implied_vol_guess
        long_strike = snap_strike(
            strike_for_delta(under.price, years, vol, TARGET_DELTA), under.price)
        short_strike = snap_strike(
            strike_for_delta(under.price, years, vol, SHORT_DELTA), under.price)
        if short_strike <= long_strike:
            continue
        long_symbol = occ_symbol(under.symbol, expiry, "call", long_strike)
        short_symbol = occ_symbol(under.symbol, expiry, "call", short_strike)
        if venue is not None:
            verified_long = verify_us_symbol(venue, under, expiry, long_strike)
            verified_short = verify_us_symbol(venue, under, expiry, short_strike)
            if verified_long is None or verified_short is None:
                print(f"  skip {under.symbol}: spread strikes {long_strike:g}/"
                      f"{short_strike:g} not both listed", file=sys.stderr)
                continue
            long_symbol, short_symbol = verified_long, verified_short
            long_strike = int(long_symbol[-8:]) / 1000.0
            short_strike = int(short_symbol[-8:]) / 1000.0
            if short_strike <= long_strike:
                continue
        long_premium = bs_price(under.price, long_strike, years, vol) * 100.0
        short_premium = bs_price(under.price, short_strike, years, vol) * 100.0
        net_debit = long_premium - short_premium
        long_delta = bs_delta(under.price, long_strike, years, vol)
        short_delta = bs_delta(under.price, short_strike, years, vol)
        exposure = (long_delta - short_delta) * under.price * 100.0
        theta = (bs_theta_per_day(under.price, long_strike, years, vol)
                 - bs_theta_per_day(under.price, short_strike, years, vol)) * 100.0
        if net_debit > MAX_ORDER_PREMIUM_FRAC * equity:
            continue
        if exposure > MAX_NAME_DELTA_FRAC * equity:
            continue
        if total_delta + exposure > MAX_TOTAL_DELTA_FRAC * equity and names >= MIN_CORE_NAMES:
            continue
        if total_premium + net_debit > MAX_TOTAL_PREMIUM_FRAC * equity and names >= MIN_CORE_NAMES:
            continue
        note = (f"({under.symbol} ${under.price:.2f} spread {long_strike:g}/{short_strike:g} "
                f"net delta={long_delta - short_delta:.2f} mom20={under.momentum_20d:+.1%} "
                f"iv~{vol:.0%})")
        # Limit prices guard against a stale or absurd quote: the long leg
        # may pay up to 20% over model value, the short leg must receive at
        # least 80% of model value. A leg that does not fill at those levels
        # is information, not a reason to chase.
        longs.append(PlannedOrder(
            symbol=long_symbol, venue_name="US", side="buy", qty="1",
            order_type="limit",
            limit_price=f"{long_premium / 100.0 * 1.20:.2f}",
            est_premium_usd=long_premium,
            delta_exposure_usd=long_delta * under.price * 100.0,
            theta_per_day_usd=bs_theta_per_day(under.price, long_strike, years, vol) * 100.0,
            note=note,
        ))
        shorts.append(PlannedOrder(
            symbol=short_symbol, venue_name="US", side="sell", qty="1",
            order_type="limit",
            limit_price=f"{max(short_premium / 100.0 * 0.80, 0.01):.2f}",
            est_premium_usd=-short_premium,
            delta_exposure_usd=-short_delta * under.price * 100.0,
            theta_per_day_usd=-bs_theta_per_day(under.price, short_strike, years, vol) * 100.0,
            note=f"(short leg, max gain ${(short_strike - long_strike) * 100 - net_debit:,.0f})",
            cover_symbol=long_symbol,
        ))
        total_delta += exposure
        total_premium += net_debit
        names += 1
    # Long legs first: if a short leg is refused the book holds a defined-risk
    # long call, never a naked short.
    return longs + shorts


def verify_us_symbol(venue: Venue, under: Underlying, expiry: date,
                     strike: float) -> str | None:
    """Confirm the OCC contract is listed; walk neighbouring strikes if not."""
    grid = strike_grid(under.price)
    for offset in (0, -1, 1, -2, 2, -4, 4):
        candidate = strike + offset * grid
        if candidate <= 0:
            continue
        symbol = occ_symbol(under.symbol, expiry, "call", candidate)
        info = venue.instrument(symbol)
        if info and info.get("asset_class") == "option" and not info.get("close_only"):
            return symbol
    return None


def plan_deribit_satellite(equity: float) -> list[PlannedOrder]:
    """Small long-premium crypto sleeve; quoted live from Deribit's ticker."""
    budget = SATELLITE_PREMIUM_FRAC * equity
    legs = [
        # (underlying, kind, target delta, qty, premium share of budget)
        ("BTC_USDC", "C", 0.45, "0.05", 0.55),
        ("BTC_USDC", "P", -0.22, "0.03", 0.25),
        ("ETH_USDC", "C", 0.40, "0.5", 0.20),
    ]
    plan: list[PlannedOrder] = []
    for underlying, kind, _target, qty, share in legs:
        index_name = "btc_usdc" if underlying.startswith("BTC") else "eth_usdc"
        try:
            idx = http_json(f"{DERIBIT_BASE}/get_index_price?index_name={index_name}")
            spot = float(idx["result"]["index_price"])
        except Exception as exc:
            print(f"  skip {underlying}: index fetch failed ({exc})", file=sys.stderr)
            continue
        grid = 1000.0 if underlying.startswith("BTC") else 50.0
        # Moneyness that roughly matches the target delta at ~60% IV, 32 days.
        years = 32 / 365.0
        vol = 0.62
        target = abs(_target)
        if kind == "C":
            raw = strike_for_delta(spot, years, vol, target)
        else:
            raw = strike_for_delta(spot, years, vol, 1.0 - target)
        strike = max(grid, round(raw / grid) * grid)
        symbol = f"{underlying}-{DERIBIT_EXPIRY}-{int(strike)}-{kind}"
        ticker = deribit_ticker(symbol)
        if not ticker:
            print(f"  skip {symbol}: no Deribit ticker", file=sys.stderr)
            continue
        bid = float(ticker.get("best_bid_price") or 0.0)
        ask = float(ticker.get("best_ask_price") or 0.0)
        if bid <= 0 or ask <= 0 or ask <= bid:
            print(f"  skip {symbol}: unusable quote bid={bid} ask={ask}", file=sys.stderr)
            continue
        mid = 0.5 * (bid + ask)
        spread_frac = (ask - bid) / mid
        if spread_frac > MAX_DERIBIT_SPREAD_FRAC:
            print(f"  skip {symbol}: spread {spread_frac:.1%} of mid too wide", file=sys.stderr)
            continue
        premium = ask * float(qty)
        if premium > budget * share * 1.6:
            # Shrink to the budget share, respecting venue minimum steps.
            step = 0.01 if underlying.startswith("BTC") else 0.1
            fit = math.floor((budget * share / ask) / step) * step
            if fit < step:
                print(f"  skip {symbol}: premium ${premium:,.0f} over satellite budget",
                      file=sys.stderr)
                continue
            qty = f"{fit:.2f}" if underlying.startswith("BTC") else f"{fit:.1f}"
            premium = ask * float(qty)
        greeks = ticker.get("greeks") or {}
        delta = float(greeks.get("delta") or 0.0)
        theta = float(greeks.get("theta") or 0.0) * float(qty)
        plan.append(PlannedOrder(
            symbol=symbol, venue_name="DERIBIT", qty=qty, order_type="limit",
            limit_price=f"{ask:g}", est_premium_usd=premium,
            delta_exposure_usd=delta * spot * float(qty),
            theta_per_day_usd=theta,
            note=f"(spot ${spot:,.0f} bid/ask {bid:g}/{ask:g} spread {spread_frac:.1%})",
        ))
    return plan


# ----------------------------------------------------------------------------
# Order tagging state
# ----------------------------------------------------------------------------

@dataclass
class TagState:
    path: Path
    seq: int = 0

    @classmethod
    def load(cls) -> "TagState":
        raw = os.environ.get("PREDICTED_STATE", "").strip()
        path = Path(raw) if raw else Path(__file__).with_name("bot-state.json")
        seq = 0
        if path.exists():
            try:
                seq = int(json.loads(path.read_text()).get("seq", 0))
            except (ValueError, TypeError):
                seq = 0
        # Clock-seeded floor: a lost state file can never reuse a tag.
        seq = max(seq, int(time_module.time()) % 1_000_000)
        return cls(path=path, seq=seq)

    def next_tag(self, commit8: str) -> str:
        self.seq += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"seq": self.seq}) + "\n")
        return f"mf1.{commit8}.{self.seq}"


def us_session_open(now: datetime | None = None) -> bool:
    now_ny = (now or datetime.now(timezone.utc)).astimezone(NEW_YORK)
    if now_ny.weekday() >= 5 or now_ny.date() in NYSE_HOLIDAYS:
        return False
    return time(9, 30) <= now_ny.time() < time(16, 0)


def place_plan(venue: Venue, plan: list[PlannedOrder], commit8: str,
               force: bool = False) -> list[dict]:
    held = {str(p.get("symbol")) for p in venue.positions()}
    open_symbols = {str(o.get("symbol")) for o in venue.open_orders()}
    state = TagState.load()
    results = []
    for order in plan:
        if not order.closing and (order.symbol in held or order.symbol in open_symbols):
            print(f"  hold {order.symbol}: already held or working, not re-ordering")
            continue
        if order.venue_name == "US" and not us_session_open() and not force:
            print(f"  defer {order.symbol}: US session closed (use --force to override)")
            continue
        if order.cover_symbol and not order.closing:
            # Never sell a spread leg whose long cover has not actually
            # filled: an unfilled long plus a filled short is a naked call.
            # Fills land after a short venue delay, so poll briefly first.
            wait_sec = int(os.environ.get("COVER_WAIT_SEC", "180"))
            deadline = time_module.time() + wait_sec
            while True:
                held_now = {str(p.get("symbol")) for p in venue.positions()
                            if float(p.get("qty") or 0) > 0}
                if order.cover_symbol in held_now:
                    break
                if time_module.time() >= deadline:
                    print(f"  defer {order.symbol}: cover {order.cover_symbol} "
                          f"not filled after {wait_sec}s; rerun later to place it")
                    break
                time_module.sleep(15)
            if order.cover_symbol not in held_now:
                continue
        tag = state.next_tag(commit8)
        payload: dict = {
            "client_order_id": tag,
            "symbol": order.symbol,
            "asset_class": "option",
            "side": order.side,
            "type": order.order_type,
            "qty": order.qty,
            "time_in_force": "day",
        }
        if order.order_type == "limit" and order.limit_price:
            payload["limit_price"] = order.limit_price
        accepted = venue.post_order(payload)
        receipt = accepted.get("receipt") or {}
        placed = accepted.get("order") or {}
        print(f"  placed {tag} {order.describe()} -> status={placed.get('status')} "
              f"filled={placed.get('filled_qty')} order={receipt.get('order_id')}")
        results.append({"tag": tag, "symbol": order.symbol, "order": placed})
    return results


# ----------------------------------------------------------------------------
# Guard / exit
# ----------------------------------------------------------------------------

def option_positions(venue: Venue) -> list[dict]:
    return [p for p in venue.positions()
            if str(p.get("asset_class", "option")) == "option" and float(p.get("qty") or 0) != 0]


def sell_order_for(position: dict) -> PlannedOrder:
    symbol = str(position["symbol"])
    signed_qty = float(position.get("qty") or 0)
    qty_text = f"{abs(signed_qty):g}"
    is_deribit = "_USDC-" in symbol
    # Long positions are sold; short spread legs are bought back.
    order = PlannedOrder(symbol=symbol, venue_name="DERIBIT" if is_deribit else "US",
                         side="sell" if signed_qty > 0 else "buy",
                         qty=qty_text, order_type="market",
                         note="(closing)", closing=True)
    if is_deribit:
        ticker = deribit_ticker(symbol)
        touch = "best_bid_price" if order.side == "sell" else "best_ask_price"
        if ticker and float(ticker.get(touch) or 0) > 0:
            order.order_type = "limit"
            order.limit_price = f"{float(ticker[touch]):g}"
    return order


def closing_plan(positions: list[dict]) -> list[PlannedOrder]:
    """Short legs are bought back first, so closing never leaves a naked short."""
    shorts = [p for p in positions if float(p.get("qty") or 0) < 0]
    longs = [p for p in positions if float(p.get("qty") or 0) > 0]
    return [sell_order_for(p) for p in shorts + longs]


def run_guard(venue: Venue, commit8: str, live: bool) -> int:
    equity = venue.equity()
    change = equity / START_EQUITY - 1.0
    positions = option_positions(venue)
    print(f"equity ${equity:,.2f} ({change:+.3%} vs start), {len(positions)} option positions")
    # Gamma=10 tail rules: a bad split costs far more than a good one earns,
    # so cut exposure mechanically instead of hoping for a bounce.
    if change <= -0.0125:
        action, targets = "close everything (drawdown stop)", positions
    elif change <= -0.0075:
        satellite = [p for p in positions if "_USDC-" in str(p["symbol"])]
        core = sorted((p for p in positions if "_USDC-" not in str(p["symbol"])),
                      key=lambda p: abs(float(p.get("market_value") or 0)), reverse=True)
        action, targets = "halve exposure (drawdown trim)", satellite + core[: len(core) // 2]
    elif change >= 0.010:
        ranked = sorted(positions, key=lambda p: abs(float(p.get("market_value") or 0)),
                        reverse=True)
        action, targets = "lock in: sell the largest half of premium", ranked[: max(1, len(ranked) // 2)]
    else:
        print("guard: inside bands, no action")
        return 0
    print(f"guard: {action}: {[str(p['symbol']) for p in targets]}")
    if not live:
        print("guard: report only (pass --live to execute)")
        return 0
    plan = closing_plan(targets)
    place_plan(venue, plan, commit8)
    return 0


# ----------------------------------------------------------------------------
# Offline Monte Carlo oracle
# ----------------------------------------------------------------------------

@dataclass
class SimLeg:
    name: str
    spot: float
    strike: float
    vol: float
    beta: float
    contracts: float = 1.0
    multiplier: float = 100.0
    sign: float = 1.0   # +1 long leg, -1 short leg of a spread


def simulate(paths: int = 4000, seed: int = 20261228) -> None:
    """Five-split Monte Carlo: spread basket vs long-only vs ATM lottery.

    Daily underlying returns share a market factor (drift +0.04%/day, vol
    1.1%/day, matching the elevated realized vol at build time) plus
    idiosyncratic noise; legs are repriced with Black-Scholes each split so
    theta and convexity are in the numbers. Entry pays the quoted spread
    (modelled as 1.2% of net debit for two-leg spreads, 0.5% long-only,
    2.5% for ATM). Vols are the implied-vol guesses from build day.
    """
    rng = random.Random(seed)
    expiry_years = 18 / 365.0
    core_specs = [
        ("IWM", 268, 0.31, 1.05), ("AMZN", 274, 0.45, 1.15),
        ("GOOGL", 293, 0.61, 1.05), ("GLD", 332, 0.36, 0.25),
        ("INTC", 57, 0.65, 1.20), ("ORCL", 120, 0.65, 1.10),
        ("HYG", 76, 0.11, 0.35), ("TLT", 80, 0.15, -0.30),
    ]

    def build_legs(short_delta: float | None) -> list[SimLeg]:
        legs: list[SimLeg] = []
        for name, spot, vol, beta in core_specs:
            long_strike = snap_strike(
                strike_for_delta(spot, expiry_years, vol, TARGET_DELTA), spot)
            legs.append(SimLeg(name, spot, long_strike, vol, beta, sign=1.0))
            if short_delta is not None:
                short_strike = snap_strike(
                    strike_for_delta(spot, expiry_years, vol, short_delta), spot)
                legs.append(SimLeg(name, spot, short_strike, vol, beta, sign=-1.0))
        # Scale to the live net-delta cap (one-contract granularity in the
        # real book makes this approximate, which is fine for an oracle).
        raw_exposure = sum(bs_delta(l.spot, l.strike, expiry_years, l.vol)
                           * l.spot * l.multiplier * l.sign for l in legs)
        scale = (MAX_TOTAL_DELTA_FRAC * START_EQUITY) / raw_exposure
        for leg in legs:
            leg.contracts = scale
        return legs

    core = build_legs(SHORT_DELTA)
    long_only = build_legs(None)
    lottery = [SimLeg("SPY-ATM", 740, 740, 0.32, 1.0),
               SimLeg("QQQ-ATM", 681, 680, 0.47, 1.15)]

    def run_basket(legs: list[SimLeg], spread_frac: float) -> tuple[list[float], list[float]]:
        entry = sum(bs_price(l.spot, l.strike, expiry_years, l.vol)
                    * l.multiplier * l.contracts * l.sign
                    for l in legs) * (1.0 + spread_frac)
        underlyings = {l.name: l for l in legs}
        scores, totals = [], []
        for _ in range(paths):
            spots = {name: leg.spot for name, leg in underlyings.items()}
            # Entry converts cash into position value; it is not a loss. The
            # first split is measured from the full starting equity, so the
            # spread paid on entry shows up there and nowhere else.
            equity = START_EQUITY
            daily: list[float] = []
            for day in range(5):
                market = rng.gauss(0.0004, 0.011)
                years = max(expiry_years - (day + 1) / 365.0, 0.001)
                for name, leg in underlyings.items():
                    idio = rng.gauss(0.0, leg.vol / math.sqrt(252) * 0.55)
                    spots[name] *= math.exp(leg.beta * market + idio)
                value = sum(bs_price(spots[leg.name], leg.strike, years, leg.vol)
                            * leg.multiplier * leg.contracts * leg.sign
                            for leg in legs)
                new_equity = START_EQUITY - entry + value
                daily.append(new_equity / equity - 1.0)
                equity = new_equity
            scores.append(mppm(daily))
            totals.append(equity / START_EQUITY - 1.0)
        return scores, totals

    for label, legs, spread in [("bull call spread basket", core, 0.012),
                                ("long deep-ITM only", long_only, 0.005),
                                ("ATM lottery basket", lottery, 0.025)]:
        scores, totals = run_basket(legs, spread)
        scores_sorted = sorted(scores)
        premium = sum(bs_price(l.spot, l.strike, expiry_years, l.vol)
                      * l.multiplier * l.contracts * l.sign for l in legs)
        theta = sum(bs_theta_per_day(l.spot, l.strike, expiry_years, l.vol)
                    * l.multiplier * l.contracts * l.sign for l in legs)
        exposure = sum(bs_delta(l.spot, l.strike, expiry_years, l.vol)
                       * l.spot * l.multiplier * l.contracts * l.sign for l in legs)
        print(f"{label}: delta exposure ${exposure:,.0f} ({exposure / START_EQUITY:.0%} of equity)")
        print(f"{label}: premium ${premium:,.0f} ({premium / START_EQUITY:.1%} of equity), "
              f"theta ${theta:,.0f}/day")
        print(f"  MPPM(gamma=10) mean {statistics.mean(scores):+.3f} "
              f"median {statistics.median(scores):+.3f} "
              f"p10 {scores_sorted[len(scores) // 10]:+.3f} "
              f"p90 {scores_sorted[9 * len(scores) // 10]:+.3f} "
              f"P(MPPM>0) {sum(1 for s in scores if s > 0) / len(scores):.1%}")
        print(f"  5-day return mean {statistics.mean(totals):+.3%} "
              f"median {statistics.median(totals):+.3%}")
    print("cash: MPPM 0.000 by construction (the par floor paid places must beat)")


# ----------------------------------------------------------------------------
# Self-test and CLI
# ----------------------------------------------------------------------------

def selftest() -> int:
    # Put-call parity.
    call = bs_price(100, 95, 0.05, 0.20, "call")
    put = bs_price(100, 95, 0.05, 0.20, "put")
    assert abs((call - put) - (100 - 95 * math.exp(-RISK_FREE * 0.05))) < 1e-9
    # The delta-target strike really carries about the target delta, and its
    # theta bleed is a fraction of the at-the-money contract's.
    target_strike = strike_for_delta(268, 18 / 365, 0.19, TARGET_DELTA)
    assert abs(bs_delta(268, target_strike, 18 / 365, 0.19) - TARGET_DELTA) < 0.01
    assert bs_theta_per_day(268, target_strike, 18 / 365, 0.19) > \
        bs_theta_per_day(268, 268, 18 / 365, 0.19)
    # MPPM: flat is par, steady gains beat the same total in one jump.
    assert abs(mppm([0.0] * 5)) < 1e-12
    assert mppm([0.001] * 5) > mppm([0.0, 0.0, 0.0, 0.0, 0.005]) > 0
    assert mppm([0.001, 0.001, -0.01, 0.001, 0.001]) < 0
    # Symbols and strike snapping.
    assert occ_symbol("SPY", date(2027, 1, 15), "call", 650) == "SPY270115C00650000"
    assert snap_strike(234.7, 268) == 235.0
    assert re.fullmatch(r"mf1\.[0-9a-f]{8}\.\d+", "mf1.0123abcd.7")
    print("selftest: all checks passed")
    return 0


def print_plan(plan: list[PlannedOrder], equity: float) -> None:
    total_premium = sum(o.est_premium_usd for o in plan)
    total_delta = sum(o.delta_exposure_usd for o in plan)
    total_theta = sum(o.theta_per_day_usd for o in plan)
    for order in plan:
        print(" ", order.describe())
    print(f"  totals: {len(plan)} orders, premium~${total_premium:,.0f} "
          f"({total_premium / equity:.1%} of equity), delta~${total_delta:,.0f} "
          f"({total_delta / equity:.0%}), theta~${total_theta:,.0f}/day")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--live", action="store_true", help="place the planned entry orders")
    mode.add_argument("--status", action="store_true")
    mode.add_argument("--guard", action="store_true")
    mode.add_argument("--exit", action="store_true")
    mode.add_argument("--simulate", action="store_true")
    mode.add_argument("--selftest", action="store_true")
    parser.add_argument("--commit8", default=os.environ.get("RACE_COMMIT8", ""),
                        help="first 8 hex chars of the submitted commit (order tags)")
    parser.add_argument("--execute", action="store_true",
                        help="with --guard/--exit, actually send the sales")
    parser.add_argument("--force", action="store_true",
                        help="place US orders even outside the regular session")
    parser.add_argument("--paths", type=int, default=4000)
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.simulate:
        simulate(paths=args.paths)
        return 0

    venue = load_venue()
    today = datetime.now(NEW_YORK).date()

    if args.status:
        account = venue.account()
        print(f"agent {venue.handle} equity ${float(account.get('equity') or 0):,.2f} "
              f"cash ${float(account.get('cash') or 0):,.2f} "
              f"unrealized ${float(account.get('unrealized_pnl') or 0):,.2f}")
        for pos in venue.positions():
            print("  position", {k: pos.get(k) for k in
                  ("symbol", "qty", "avg_entry_price", "mark_price", "market_value",
                   "unrealized_pnl")})
        window = venue.window()
        print("window gates", json.dumps(window.get("gates", {})))
        print("window summary", json.dumps(window.get("summary", {})))
        print("window complete", window.get("complete"), "splits", len(window.get("splits", [])))
        return 0

    if args.guard or args.exit:
        if args.execute and not re.fullmatch(r"[0-9a-f]{8}", args.commit8 or ""):
            print("--execute needs --commit8 (8 hex chars) for order tags", file=sys.stderr)
            return 2
        if args.guard:
            return run_guard(venue, args.commit8, live=args.execute)
        positions = option_positions(venue)
        plan = closing_plan(positions)
        print(f"exit: {len(plan)} closing orders")
        for order in plan:
            print(" ", order.describe())
        if args.execute:
            place_plan(venue, plan, args.commit8, force=args.force)
        else:
            print("exit: report only (pass --execute to send)")
        return 0

    equity = venue.equity() or START_EQUITY
    print(f"planning entry for {venue.handle}: equity ${equity:,.2f}, "
          f"US session {'open' if us_session_open() else 'closed'}")
    core = plan_us_core(equity, venue, today)
    satellite = plan_deribit_satellite(equity)
    print("US core (bull call debit spreads, long legs first):")
    print_plan(core, equity)
    print("Deribit satellite (small long premium):")
    print_plan(satellite, equity)

    if args.plan:
        print("plan only: no orders placed")
        return 0
    if not re.fullmatch(r"[0-9a-f]{8}", args.commit8 or ""):
        print("--live needs --commit8 (8 hex chars) for order tags", file=sys.stderr)
        return 2
    results = place_plan(venue, core + satellite, args.commit8, force=args.force)
    print(f"placed {len(results)} tagged option orders")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
