"""
MT5 Bridge (Linux/Wine) — runs Windows Python under Wine, reads the Wine MT5
terminal via the official MetaTrader5 Python API, and streams broker data to a
local Linux HTTP receiver while polling an order execution command queue.

Cadence (tuned to avoid Wine hangs):
  - tick (bid/ask) + forming bar of every configured TF every ~1s
  - full bar history every 60s
  - account & terminal snapshot every 60s, open positions every 15s
  - command poll every ~1.2s: open / close / close_all / modify_sl / deals
  - automatic filling-mode fallback (IOC -> FOK -> RETURN)
  - post-fill SL/TP re-anchoring relative to actual fill price
  - self-exit when MT5 API returns empty consecutively (systemd restarts)
"""
import os
import sys
import time

import requests

API_URL = os.getenv("MT5_API_URL", "http://127.0.0.1:7860").rstrip("/")
TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "")
TERMINAL = os.getenv("MT5_TERMINAL_PATH", r"C:\Program Files\MetaTrader 5\terminal64.exe")
ORDER_COMMENT = os.getenv("MT5_ORDER_COMMENT", "mt5-auto")

# Optional credentials: leave empty to attach to the active logged-in MT5 session
MT5_LOGIN = os.getenv("MT5_LOGIN", "").strip()
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "").strip()
MT5_SERVER = os.getenv("MT5_SERVER", "").strip()

ALL_TFS = ["1m", "5m", "10m", "15m", "30m", "1h", "4h", "1d", "1w", "1mo"]
FEEDS = {
    "XAUUSD": {
        "cands": ["XAUUSD", "XAUUSDm", "XAUUSD.a", "XAUUSD.pro", "GOLD"],
        "scan": ("XAU", ("XAUUSD", "GOLD", "XAU"), ("BTC", "XAG", "SILVER")),
        "tfs": ALL_TFS,
        "hist": 2000,
    },
    "BTCUSD": {
        "cands": ["BTCUSDm", "BTCUSD", "BTCUSD.a", "BTCUSD.pro", "BTCUSDT"],
        "scan": ("BTC", ("BTCUSD",), ("USDT",)),
        "tfs": ALL_TFS,
        "hist": 1500,
    },
}

TICK_EVERY = 1.0
BARS_EVERY = 1.0
HISTORY_EVERY = 60.0
SOURCE_EVERY = 60.0
POSITIONS_EVERY = 15.0
CMD_EVERY = 1.2
EMPTY_LIMIT = 20  # consecutive empty API results -> exit so systemd restarts bridge

LOG_PATH = os.getenv("MT5_BRIDGE_LOG", r"C:\mt5-bridge.log")
MT5_TFS = {}


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def init_mt5():
    import MetaTrader5 as mt5

    for name, tf in (
        ("1m", mt5.TIMEFRAME_M1),
        ("5m", mt5.TIMEFRAME_M5),
        ("10m", mt5.TIMEFRAME_M10),
        ("15m", mt5.TIMEFRAME_M15),
        ("30m", mt5.TIMEFRAME_M30),
        ("1h", mt5.TIMEFRAME_H1),
        ("4h", mt5.TIMEFRAME_H4),
        ("1d", mt5.TIMEFRAME_D1),
        ("1w", mt5.TIMEFRAME_W1),
        ("1mo", mt5.TIMEFRAME_MN1),
    ):
        MT5_TFS[name] = tf

    init_kwargs = {"path": TERMINAL}
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        init_kwargs.update(login=int(MT5_LOGIN), password=MT5_PASSWORD, server=MT5_SERVER)

    if not mt5.initialize(**init_kwargs):
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    return mt5


def find_symbol(mt5, feed):
    for cand in feed["cands"]:
        try:
            if mt5.symbol_info(cand) is not None:
                mt5.symbol_select(cand, True)
                return cand
        except Exception:
            continue
    key, wants, excludes = feed["scan"]
    for s in (mt5.symbols_get() or []):
        n = s.name.upper()
        if any(x in n for x in excludes):
            continue
        if any(n.startswith(w) for w in wants) or n.startswith(key):
            mt5.symbol_select(s.name, True)
            return s.name
    return None


def push(payload):
    try:
        r = requests.post(
            f"{API_URL}/api/mt5/push",
            params={"token": TOKEN},
            json=payload,
            timeout=6,
        )
        return r.status_code == 200
    except Exception:
        return False


def bars_to_list(rates):
    out = []
    for r in (rates if rates is not None else []):
        out.append({
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["tick_volume"]),
        })
    return out


def last_bar(mt5, sym, tf):
    bl = bars_to_list(mt5.copy_rates_from_pos(sym, MT5_TFS[tf], 0, 1))
    return bl[0] if bl else None


# ---------------- autotrading: command channel ----------------
def get_cmd():
    try:
        r = requests.get(f"{API_URL}/api/mt5/cmd", params={"token": TOKEN}, timeout=5)
        if r.status_code == 200:
            return r.json().get("cmd")
    except Exception:
        pass
    return None


def send_result(payload):
    try:
        requests.post(
            f"{API_URL}/api/mt5/result",
            params={"token": TOKEN},
            json=payload,
            timeout=5,
        )
    except Exception:
        pass


def push_positions(mt5):
    try:
        rows = []
        for p in (mt5.positions_get() or []):
            rows.append({
                "ticket": int(p.ticket),
                "symbol": p.symbol,
                "type": int(p.type),
                "volume": float(p.volume),
                "price_open": float(p.price_open),
                "sl": float(p.sl),
                "tp": float(p.tp),
                "profit": float(p.profit),
                "price_current": float(p.price_current),
                "magic": int(p.magic),
                "time": int(p.time),
            })
        push({"positions": rows})
    except Exception:
        pass


def _fillings(mt5):
    return [
        getattr(mt5, "ORDER_FILLING_IOC", 1),
        getattr(mt5, "ORDER_FILLING_FOK", 0),
        getattr(mt5, "ORDER_FILLING_RETURN", 2),
    ]


def _pos_ticket_by_magic(mt5, sym, magic):
    """Ground truth: the position opened under our magic on this symbol."""
    for _ in range(4):
        for p in (mt5.positions_get(symbol=sym) or []):
            if int(p.magic) == int(magic):
                return int(p.ticket)
        time.sleep(0.5)
    return None


def _ticket_gone(mt5, ticket):
    for _ in range(4):
        if not mt5.positions_get(ticket=int(ticket)):
            return True
        time.sleep(0.5)
    return False


def _order_send_fill_fallback(mt5, base, ref, cid):
    for f in _fillings(mt5):
        r = mt5.order_send(dict(base, type_filling=f))
        if r is None:
            return {
                "id": cid,
                "ref": ref,
                "ok": False,
                "retcode": -1,
                "comment": f"order_send None: {mt5.last_error()}",
            }
        if r.retcode == 10030:  # unsupported filling mode -> try next
            continue
        return {
            "id": cid,
            "ref": ref,
            "ok": r.retcode == 10009,
            "retcode": r.retcode,
            "ticket": r.order,
            "price": r.price,
            "volume": r.volume,
            "comment": r.comment,
        }
    return {
        "id": cid,
        "ref": ref,
        "ok": False,
        "retcode": 10030,
        "comment": "no supported filling mode",
    }


def _anchor_sl_tp(side, ref_px, sl_pts, tp_pts, digits, fallback_sl=None, fallback_tp=None):
    """Compute SL/TP relative to ref_px when point distances are supplied."""
    sl = float(fallback_sl) if fallback_sl else 0.0
    tp = float(fallback_tp) if fallback_tp else 0.0
    if sl_pts > 0:
        sl = round(ref_px - sl_pts if side == "buy" else ref_px + sl_pts, digits)
    if tp_pts > 0:
        tp = round(ref_px + tp_pts if side == "buy" else ref_px - tp_pts, digits)
    return sl, tp


def exec_open(mt5, cmd):
    cid, ref = cmd.get("id"), cmd.get("ref")
    feed = FEEDS.get(cmd.get("sym"))
    if not feed or not feed.get("mt5"):
        return {"id": cid, "ref": ref, "ok": False, "retcode": -1, "comment": "symbol not mapped"}
    sym = feed["mt5"]
    tick = mt5.symbol_info_tick(sym)
    if tick is None:
        return {"id": cid, "ref": ref, "ok": False, "retcode": -1, "comment": "no tick"}

    side = (cmd.get("side") or "buy").lower()
    otype = mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL
    ref_px = float(tick.ask if side == "buy" else tick.bid)
    info = mt5.symbol_info(sym) if hasattr(mt5, "symbol_info") else None
    digits = int(getattr(info, "digits", 2) or 2) if info is not None else 2
    point = float(getattr(info, "point", 0.01) or 0.01) if info is not None else 0.01
    stops_pts = float(getattr(info, "trade_stops_level", 0) or 0) * point if info is not None else 0.0

    sl_pts = float(cmd.get("sl_pts") or 0.0)
    tp_pts = float(cmd.get("tp_pts") or 0.0)
    sl, tp = _anchor_sl_tp(side, ref_px, sl_pts, tp_pts, digits, cmd.get("sl"), cmd.get("tp"))
    base = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": sym,
        "volume": float(cmd.get("lot") or 0.01),
        "type": otype,
        "price": ref_px,
        "deviation": 30,
        "magic": int(cmd.get("magic") or 0),
        "comment": ORDER_COMMENT,
    }
    if sl > 0:
        base["sl"] = sl
    if tp > 0:
        base["tp"] = tp

    if (sl_pts > 0 or tp_pts > 0) and cmd.get("tp") and abs(tp - float(cmd.get("tp"))) >= 0.05:
        log(f"anchor {sym} {side}: ref_px={ref_px} sl={cmd.get('sl')}->{sl} tp={cmd.get('tp')}->{tp}")

    res = _order_send_fill_fallback(mt5, base, ref, cid)
    # Verify the actual position ticket (on hedging accounts r.order matches position ticket)
    if res.get("retcode") in (0, 10009):
        ord_t = res.get("ticket")
        verified = None
        if ord_t:
            for _ in range(5):
                poss = mt5.positions_get(ticket=int(ord_t))
                if poss:
                    verified = int(ord_t)
                    break
                time.sleep(0.2)
        if verified:
            res.update(ok=True, ticket=verified)
        else:
            pos = _pos_ticket_by_magic(mt5, sym, base.get("magic", 0))
            if pos:
                res.update(ok=True, ticket=pos)

    actual_sl, actual_tp = sl, tp
    if res.get("ok") and res.get("ticket") and (sl_pts > 0 or tp_pts > 0):
        fill_px = float(res.get("price") or 0.0)
        if fill_px <= 0:
            try:
                poss = mt5.positions_get(ticket=int(res["ticket"]))
                if poss:
                    fill_px = float(poss[0].price_open)
                    res["price"] = fill_px
            except Exception:
                pass
        if fill_px > 0 and abs(fill_px - ref_px) >= 0.05:
            new_sl, new_tp = _anchor_sl_tp(side, fill_px, sl_pts, tp_pts, digits, actual_sl, actual_tp)
            tick2 = mt5.symbol_info_tick(sym)
            margin = max(stops_pts, 0.02)
            if side == "buy":
                sl_ok = new_sl > 0 and (tick2 is None or new_sl < float(tick2.bid) - margin)
                tp_ok = new_tp > 0 and (tick2 is None or new_tp > float(tick2.bid) + margin)
            else:
                sl_ok = new_sl > 0 and (tick2 is None or new_sl > float(tick2.ask) + margin)
                tp_ok = new_tp > 0 and (tick2 is None or new_tp < float(tick2.ask) - margin)
            send_sl = new_sl if (sl_pts > 0 and sl_ok) else actual_sl
            send_tp = new_tp if (tp_pts > 0 and tp_ok) else actual_tp
            if (send_sl != actual_sl) or (send_tp != actual_tp):
                try:
                    mod = mt5.order_send({
                        "action": mt5.TRADE_ACTION_SLTP,
                        "position": int(res["ticket"]),
                        "symbol": sym,
                        "sl": float(send_sl),
                        "tp": float(send_tp),
                    })
                    mod_rc = getattr(mod, "retcode", None)
                    if mod_rc in (0, 10008, 10009):
                        log(
                            f"re-anchor {sym} ticket={res['ticket']} fill={fill_px} "
                            f"sl={actual_sl}->{send_sl} tp={actual_tp}->{send_tp}"
                        )
                        actual_sl, actual_tp = send_sl, send_tp
                    else:
                        log(
                            f"re-anchor failed ticket={res['ticket']} ret={mod_rc} "
                            f"{getattr(mod, 'comment', '')}"
                        )
                except Exception as e:
                    log(f"re-anchor err ticket={res['ticket']}: {e}")

    if res.get("ok"):
        if actual_sl > 0:
            res["sl"] = actual_sl
        if actual_tp > 0:
            res["tp"] = actual_tp
    return res


def exec_modify_sl(mt5, cmd):
    """Modify stop-loss of an open position (TRADE_ACTION_SLTP)."""
    cid, ref = cmd.get("id"), cmd.get("ref")
    ticket = int(cmd.get("ticket") or 0)
    sl = float(cmd.get("sl") or 0)
    poss = mt5.positions_get(ticket=ticket) if ticket else None
    p = poss[0] if poss else None
    if p is None:
        return {"id": cid, "ref": ref, "action": "modify_sl", "ok": False, "retcode": -1, "comment": "position not found"}
    tick = mt5.symbol_info_tick(p.symbol)
    if tick is not None:
        if p.type == 0 and tick.bid <= sl:
            return {"id": cid, "ref": ref, "action": "modify_sl", "ok": False, "retcode": 10016, "comment": "precheck: bid already <= sl"}
        if p.type == 1 and tick.ask >= sl:
            return {"id": cid, "ref": ref, "action": "modify_sl", "ok": False, "retcode": 10016, "comment": "precheck: ask already >= sl"}
    req = {"action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": p.symbol, "sl": sl, "tp": float(p.tp)}
    res = mt5.order_send(req)
    retcode = getattr(res, "retcode", None)
    ok = retcode is not None and retcode in (0, 10009, 10008)
    return {"id": cid, "ref": ref, "action": "modify_sl", "ok": bool(ok), "retcode": retcode, "comment": getattr(res, "comment", "")}


def exec_deals(mt5, cmd):
    """Broker-truth deals for a closed position (on demand, per close)."""
    cid, ref = cmd.get("id"), cmd.get("ref")
    ticket = int(cmd.get("ticket") or 0)
    deals = mt5.history_deals_get(position=ticket) if ticket else None
    out = []
    for d in (deals or []):
        out.append({
            "ticket": int(d.ticket),
            "entry": int(d.entry),
            "price": float(d.price),
            "profit": float(d.profit),
            "commission": float(d.commission),
            "swap": float(d.swap),
        })
    return {
        "id": cid,
        "ref": ref,
        "action": "deals",
        "ok": bool(out),
        "deals": out,
        "retcode": 0 if out else -1,
        "comment": f"n={len(out)}",
    }


def exec_close(mt5, cmd):
    cid, ref = cmd.get("id"), cmd.get("ref")
    ticket = int(cmd.get("ticket") or 0)
    poss = mt5.positions_get(ticket=ticket) if ticket else None
    p = poss[0] if poss else None
    if p is None:
        return {"id": cid, "ref": ref, "ok": False, "retcode": -1, "comment": "position not found"}
    tick = mt5.symbol_info_tick(p.symbol)
    if tick is None:
        return {"id": cid, "ref": ref, "ok": False, "retcode": -1, "comment": "no tick"}
    otype = mt5.ORDER_TYPE_SELL if p.type == 0 else mt5.ORDER_TYPE_BUY
    base = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": p.symbol,
        "volume": float(p.volume),
        "type": otype,
        "position": ticket,
        "price": tick.bid if p.type == 0 else tick.ask,
        "deviation": 30,
        "magic": int(p.magic),
        "comment": f"{ORDER_COMMENT}-close",
    }
    res = _order_send_fill_fallback(mt5, base, ref, cid)
    if not res.get("ok") and res.get("retcode") == 0:
        if _ticket_gone(mt5, ticket):
            res.update(ok=True)
    return res


def exec_close_all(mt5, cmd):
    cid, ref = cmd.get("id"), cmd.get("ref")
    magic = int(cmd.get("magic") or 0)
    ok = fails = 0
    for p in (mt5.positions_get() or []):
        if magic and p.magic != magic:
            continue
        r = exec_close(mt5, {"id": f"{cid}:{p.ticket}", "ref": ref, "ticket": p.ticket})
        if r.get("ok"):
            ok += 1
        else:
            fails += 1
    return {"id": cid, "ref": ref, "ok": fails == 0, "retcode": 10009, "comment": f"closed={ok} failed={fails}"}


def exec_cmd(mt5, cmd):
    action = cmd.get("action")
    if action == "open":
        res = exec_open(mt5, cmd)
    elif action == "close":
        res = exec_close(mt5, cmd)
    elif action == "close_all":
        res = exec_close_all(mt5, cmd)
    elif action == "modify_sl":
        res = exec_modify_sl(mt5, cmd)
    elif action == "deals":
        res = exec_deals(mt5, cmd)
    else:
        res = {"id": cmd.get("id"), "ref": cmd.get("ref"), "ok": False, "retcode": -1, "comment": f"unknown action {action}"}
    if isinstance(res, dict):
        res.setdefault("action", action or "open")
    return res


def main():
    mt5 = None
    last_history = {}
    last_bars = {}
    last_source = 0.0
    last_pos = 0.0
    last_cmd = 0.0
    empty_streak = 0
    log("=== MT5 Linux/Wine Bridge starting ===")
    while True:
        if mt5 is None:
            try:
                mt5 = init_mt5()
                empty_streak = 0
            except Exception as e:
                log(f"MT5 init failed ({e}) — retrying in 30s")
                time.sleep(30)
                continue
        try:
            now = time.time()
            for key, feed in FEEDS.items():
                if not feed.get("mt5"):
                    feed["mt5"] = find_symbol(mt5, feed)
                    if feed["mt5"]:
                        log(f"{key} -> {feed['mt5']}")

            if now - last_source > SOURCE_EVERY:
                acc = mt5.account_info()
                t_info = mt5.terminal_info()
                if acc:
                    push({
                        "source": {
                            "account": acc.login,
                            "broker": acc.company,
                            "trade_mode": int(acc.trade_mode),
                            "balance": float(acc.balance),
                            "equity": float(acc.equity),
                            "currency": acc.currency,
                            "leverage": int(acc.leverage),
                            "margin_free": float(acc.margin_free),
                            "profit": float(acc.profit),
                            "trade_allowed": bool(t_info.trade_allowed if t_info else False),
                            "symbol": ",".join(f["mt5"] for f in FEEDS.values() if f.get("mt5")),
                        }
                    })
                    last_source = now

            if now - last_pos > POSITIONS_EVERY:
                push_positions(mt5)
                last_pos = now

            if now - last_cmd > CMD_EVERY:
                last_cmd = now
                cmd = get_cmd()
                while cmd:
                    log(f"cmd: {cmd}")
                    res = exec_cmd(mt5, cmd)
                    log(f"cmd result ok={res.get('ok')} ret={res.get('retcode')} {res.get('comment')}")
                    send_result(res)
                    if cmd.get("action") == "open":
                        time.sleep(0.15)
                    cmd = get_cmd()
                push_positions(mt5)
                last_pos = now

            got_any = False
            for key, feed in FEEDS.items():
                sym = feed.get("mt5")
                if not sym:
                    continue
                if now - last_history.get(key, 0) > HISTORY_EVERY:
                    hist, got = {}, 0
                    for tf in feed["tfs"]:
                        rows = bars_to_list(mt5.copy_rates_from_pos(sym, MT5_TFS[tf], 0, feed["hist"]))
                        if rows:
                            hist[tf] = rows
                            got += len(rows)
                    if hist and push({"sym": key, "history": hist}):
                        last_history[key] = now
                        log(f"{key} history: {got} bars ({len(hist)} TF) OK")
                        got_any = True

                if now - last_bars.get(key, 0) >= BARS_EVERY:
                    bars = {}
                    for tf in feed["tfs"]:
                        b = last_bar(mt5, sym, tf)
                        if b:
                            bars[tf] = b
                    tick = mt5.symbol_info_tick(sym)
                    payload = {"sym": key}
                    if bars:
                        payload["bars"] = bars
                        got_any = True
                    if tick is not None:
                        payload["price"] = {"bid": tick.bid, "ask": tick.ask, "symbol": sym}
                        got_any = True
                    if len(payload) > 1:
                        if not push(payload):
                            log(f"{key} push FAIL")
                        else:
                            last_bars[key] = now

            if not got_any:
                empty_streak += 1
                if empty_streak >= EMPTY_LIMIT:
                    log("MT5 API returned empty repeatedly — exiting for systemd restart")
                    sys.exit(1)
            else:
                empty_streak = 0
        except Exception as e:
            log(f"loop error ({e}) — reconnecting")
            try:
                mt5.shutdown()
            except Exception:
                pass
            mt5 = None
            for feed in FEEDS.values():
                feed["mt5"] = None
            time.sleep(5)
            continue
        time.sleep(TICK_EVERY)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("bridge stopped")
        sys.exit(0)
