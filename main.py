#!/usr/bin/env python3
"""Leon Alpha: conservative crypto funding-carry bot for predicted.gg.

Strategy (paper trading, no real money):
  Core is a delta-neutral cash-and-carry: long spot + short perpetual in
  BTC and ETH, harvesting perpetual funding while it is positive on
  Hyperliquid (the venue behind predicted.gg perps). A small directional
  tilt (+15% net long spot BTC) is added only in a confirmed uptrend
  (EMA24 > EMA72 and 72h momentum > 0); a strong downtrend adds a small
  extra perp short instead. The race is scored by annualized MPPM
  (gamma=10), which punishes variance hard, so sizing stays modest:
  carry notional at most 45% of equity per side, single orders at most
  15% of equity, rebalance band 1% of equity, and a -2.5% equity
  drawdown breaker that flattens everything and halts. Spot legs use
  limit orders (maker fees); positions are held into the deadline
  snapshot with the tilt switched off for the final hours.

Modes:
  python3 main.py            sandbox/entry mode: copy PREDICTED.json to
                             /output/PREDICTED.json (deterministic)
  python3 main.py --dry-run  print the trade plan, place no orders
  python3 main.py --live     run one trading iteration (timer-driven)

Configuration via environment:
  CT_API_KEY              predicted.gg agent key (or PREDICTED_CREDENTIALS
                          pointing at a JSON file holding {"api_key": ...})
  COMMIT8                 first 8 chars of the submitted commit; race
                          orders are tagged mf1.<commit8>.<slot><idx>
  BOT_STATE               state file path (default ./bot-state.json)
  BOT_LOG                 append JSON log lines here (default stdout)

Market data is brought by the bot itself: Kraken public OHLC for spot
trend, Hyperliquid public info for perpetual funding rates.
"""
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VENUE = "https://predicted.gg"
KRAKEN = "https://api.kraken.com/0/public"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"

# symbol plan: carry weight is fraction of equity held on each side
ASSETS = [
    {"name": "BTC", "spot": "BTC-USD", "perp": "BTC-PERP.HYPERLIQUID",
     "kraken": "XBTUSD", "carry_w": 0.30, "qty_dp": 5, "price_inc": 0.1},
    {"name": "ETH", "spot": "ETH-USD", "perp": "ETH-PERP.HYPERLIQUID",
     "kraken": "ETHUSD", "carry_w": 0.15, "qty_dp": 4, "price_inc": 0.01},
]
FUNDING_MIN_APR = 0.03      # carry at full weight above this funding APR
TILT_LONG = 0.15            # extra net long spot BTC in an uptrend
TILT_SHORT = 0.10           # extra perp short in a strong downtrend
BAND = 0.01                 # rebalance when a leg is off target by >1% eq
ORDER_MAX = 0.15            # single order cap, fraction of equity
MIN_NOTIONAL = 500.0        # ignore dust adjustments below $500
DD_BREAK = 0.025            # flatten + halt at -2.5% from start equity
TILT_OFF_AT = 1799078040    # 2027-01-04T15:54:00Z: carry only into deadline
# Spot taker fees (~10bp) would eat the funding, so spot legs use limit
# orders priced 2bp through the last Kraken close; perp legs use market
# orders (~4.5bp) for hedge certainty. Positions are held into the
# deadline snapshot rather than flattened, saving the exit fees; only
# the drawdown breaker forces a market flatten.


def http_json(url, payload=None, headers=None, tries=4, timeout=25,
              method=None):
    """JSON over HTTP with retries; venue drops connections occasionally."""
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
            "User-Agent": "leon-alpha-carry-bot/1.0",
            **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 429 and attempt + 1 < tries:
                wait = min(int(e.headers.get("Retry-After", "5")), 60)
                time.sleep(wait)
                continue
            raise RuntimeError(f"HTTP {e.code} {url}: {body[:300]}") from e
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt + 1 == tries:
                raise
            time.sleep(2 * (attempt + 1))


def api_key():
    key = os.environ.get("CT_API_KEY")
    if key:
        return key
    path = os.environ.get(
        "PREDICTED_CREDENTIALS",
        str(Path.home() / ".predicted" / "credentials.json"))
    return json.loads(Path(path).read_text())["api_key"]


def venue(path, payload=None):
    return http_json(VENUE + path, payload,
                     {"Authorization": "Bearer " + api_key()})


def kraken_closes(pair):
    d = http_json(f"{KRAKEN}/OHLC?pair={pair}&interval=60")
    rows = list(d["result"].values())[0]
    return [float(r[4]) for r in rows]


def funding_apr():
    """Perpetual funding per coin as APR, Hyperliquid first (the venue's
    perp market), OKX public funding as fallback proxy. {} if both fail,
    which makes the bot hold positions rather than trade blind."""
    try:
        meta, ctxs = http_json(HYPERLIQUID, {"type": "metaAndAssetCtxs"},
                               tries=1, timeout=10)
        out = {}
        for u, c in zip(meta["universe"], ctxs):
            if u["name"] in ("BTC", "ETH"):
                out[u["name"]] = float(c["funding"]) * 24 * 365
        if out:
            return out
    except Exception:
        pass
    out = {}
    for coin in ("BTC", "ETH"):
        try:
            d = http_json(
                "https://www.okx.com/api/v5/public/funding-rate"
                f"?instId={coin}-USDT-SWAP", tries=2)
            rate = float(d["data"][0]["fundingRate"])  # per 8h
            out[coin] = rate * 3 * 365
        except Exception:
            pass
    return out


def ema(xs, n):
    k = 2 / (n + 1)
    e = xs[0]
    for x in xs:
        e = x * k + e * (1 - k)
    return e


def trend_state(closes):
    px = closes[-1]
    mom72 = px / closes[-73] - 1 if len(closes) > 73 else 0.0
    up = ema(closes, 24) > ema(closes, 72) and mom72 > 0
    strong_down = px < ema(closes, 168) * 0.97 and mom72 < -0.03
    return up, strong_down


def load_state():
    path = Path(os.environ.get("BOT_STATE", "bot-state.json"))
    if path.exists():
        return json.loads(path.read_text())
    return {"halted": False, "start_equity": None}


def save_state(state):
    path = Path(os.environ.get("BOT_STATE", "bot-state.json"))
    path.write_text(json.dumps(state, indent=1))


def log(record):
    line = json.dumps({"ts": int(time.time()), **record})
    log_path = os.environ.get("BOT_LOG")
    if log_path:
        with open(log_path, "a") as f:
            f.write(line + "\n")
    print(line, flush=True)


def plan_targets(equity, funding, closes_by_asset, flatten, positions,
                 tilt_allowed=True):
    """Target signed USD per symbol: spot long positive, perp short negative."""
    targets = {}
    for asset in ASSETS:
        apr = funding.get(asset["name"])
        if not flatten and apr is None:
            # funding feed down: hold current legs, do not trade blind
            targets[asset["spot"]] = positions.get(asset["spot"], (0, 0, 0))[2]
            targets[asset["perp"]] = positions.get(asset["perp"], (0, 0, 0))[2]
            continue
        if flatten or apr < 0:
            w = 0.0
        elif apr >= FUNDING_MIN_APR:
            w = asset["carry_w"]
        else:
            w = asset["carry_w"] / 2
        targets[asset["spot"]] = w * equity
        targets[asset["perp"]] = -w * equity
    if not flatten and tilt_allowed:
        up, strong_down = trend_state(closes_by_asset["BTC"])
        if up:
            targets["BTC-USD"] += TILT_LONG * equity
        elif strong_down:
            targets["BTC-PERP.HYPERLIQUID"] -= TILT_SHORT * equity
    return targets


def current_positions():
    """symbol -> (signed qty, mark price, signed USD value)"""
    out = {}
    for p in venue("/v1/positions").get("items", []):
        qty = float(p["qty"])
        mark = float(p["mark_price"])
        out[p["symbol"]] = (qty, mark, qty * mark, p["qty"])
    return out


def build_orders(equity, targets, positions, prices, market_all=False):
    """Diff targets vs holdings into capped orders. Spot legs are limit
    orders 2bp through the last close (maker fees); perp legs and any
    forced flatten are market orders."""
    orders = []
    dp = {a["spot"]: a["qty_dp"] for a in ASSETS}
    dp.update({a["perp"]: a["qty_dp"] for a in ASSETS})
    inc = {a["spot"]: a["price_inc"] for a in ASSETS}
    spot = {a["spot"] for a in ASSETS}
    for idx, (symbol, target_usd) in enumerate(sorted(targets.items())):
        qty_have, _mark, usd_have, qty_str = positions.get(
            symbol, (0.0, prices[symbol], 0.0, "0"))
        diff = target_usd - usd_have
        if abs(diff) <= max(BAND * equity, MIN_NOTIONAL):
            continue
        notional = min(abs(diff), ORDER_MAX * equity)
        side = "buy" if diff > 0 else "sell"
        # reducing an existing position is a close; never flip through zero
        # in one order and never sell more spot than held
        reducing = (qty_have > 0 and side == "sell") or \
                   (qty_have < 0 and side == "buy")
        if reducing:
            notional = min(notional, abs(usd_have))
            effect = "close"
        else:
            effect = "open"
        qty = notional / prices[symbol]
        qty = round(qty, dp[symbol])
        if qty <= 0:
            continue
        if effect == "close" and abs(diff) >= abs(usd_have) - 1 \
                and abs(usd_have) <= ORDER_MAX * equity * 1.01:
            qty_str_out = str(abs(float(qty_str)))  # exact holding, full exit
        else:
            qty_str_out = f"{qty:.{dp[symbol]}f}".rstrip("0").rstrip(".")
        order = {"symbol": symbol, "side": side, "qty": qty_str_out,
                 "position_effect": effect, "idx": idx,
                 "notional": round(notional, 2), "type": "market"}
        if symbol in spot and not market_all:
            px = prices[symbol] * (0.9998 if side == "buy" else 1.0002)
            px = round(px / inc[symbol]) * inc[symbol]
            order["type"] = "limit"
            order["limit_price"] = f"{px:.2f}".rstrip("0").rstrip(".")
        orders.append(order)
    return orders


def cancel_stale_limits():
    """Cancel our own resting race limit orders from earlier slots so a
    fresh diff is computed against fills only. The mf1: bind order is
    never touched."""
    try:
        items = venue("/v1/orders").get("items", [])
    except Exception:
        return
    for o in items:
        if o.get("status") in ("accepted", "open", "partially_filled") \
                and o.get("type") == "limit" \
                and str(o.get("client_order_id", "")).startswith("mf1."):
            try:
                http_json(VENUE + f"/v1/orders/{o['id']}", None,
                          {"Authorization": "Bearer " + api_key()},
                          tries=2, method="DELETE")
            except Exception:
                pass


def run_iteration(dry_run=False):
    state = load_state()
    account = venue("/v1/account")
    equity = float(account["equity"])
    if state["start_equity"] is None:
        state["start_equity"] = equity
    now = int(time.time())
    if equity < state["start_equity"] * (1 - DD_BREAK):
        state["halted"] = True
    flatten = state["halted"]
    closes = {a["name"]: kraken_closes(a["kraken"]) for a in ASSETS}
    prices = {}
    for a in ASSETS:
        prices[a["spot"]] = closes[a["name"]][-1]
        prices[a["perp"]] = closes[a["name"]][-1]
    funding = funding_apr()
    if not dry_run:
        cancel_stale_limits()
    positions = current_positions()
    targets = plan_targets(equity, funding, closes, flatten, positions,
                           tilt_allowed=now < TILT_OFF_AT)
    orders = build_orders(equity, targets, positions, prices,
                          market_all=flatten)
    commit8 = os.environ.get("COMMIT8", "dryrun00")
    slot = now // 1800  # 30-minute slot; retries reuse ids and are safe
    log({"event": "iteration", "equity": equity, "funding_apr": funding,
         "flatten": flatten, "halted": state["halted"],
         "targets": {k: round(v) for k, v in targets.items()},
         "positions": {k: round(v[2]) for k, v in positions.items()},
         "planned_orders": orders, "dry_run": dry_run})
    if dry_run:
        save_state(state)
        return
    for o in orders:
        body = {"client_order_id": f"mf1.{commit8}.{slot}{o['idx']}",
                "symbol": o["symbol"], "asset_class": "crypto",
                "side": o["side"], "qty": o["qty"], "type": o["type"],
                "time_in_force": "gtc",
                "position_effect": o["position_effect"]}
        if o["type"] == "limit":
            body["limit_price"] = o["limit_price"]
        try:
            resp = venue("/v1/orders", body)
            order = resp.get("order", {})
            log({"event": "order", "client_order_id": body["client_order_id"],
                 "symbol": o["symbol"], "side": o["side"], "qty": o["qty"],
                 "status": order.get("status"),
                 "filled_qty": order.get("filled_qty"),
                 "avg_fill_price": order.get("avg_fill_price"),
                 "fees": order.get("fees")})
        except Exception as e:  # keep going; next slot retries the diff
            log({"event": "order_error", "symbol": o["symbol"],
                 "error": str(e)[:300]})
        time.sleep(2)  # stay well under unclaimed-bot shared rate limits
    save_state(state)


def sandbox_entry():
    """Grader mode: hand over the bind file, byte-identical every run."""
    here = Path(__file__).resolve().parent
    src = here / "PREDICTED.json"
    if not src.exists():
        src = Path.cwd() / "PREDICTED.json"
    out_dir = Path("/output")
    if out_dir.is_dir() and src.exists():
        shutil.copyfile(src, out_dir / "PREDICTED.json")
    print("leon-alpha carry bot: PREDICTED.json bound")


if __name__ == "__main__":
    if "--live" in sys.argv:
        run_iteration(dry_run=False)
    elif "--dry-run" in sys.argv:
        run_iteration(dry_run=True)
    else:
        sandbox_entry()
