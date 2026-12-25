"""
Minimal FastAPI receiver example for mt5-linux-stack.

Run locally on Linux:
  pip install -r requirements.txt
  MT5_BRIDGE_TOKEN=your-secret uvicorn main:app --host 127.0.0.1 --port 7860
"""
import collections
import hmac
import os
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query

app = FastAPI(title="MT5 Linux Stack Receiver (Example)")

BRIDGE_TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "")
FRESH_TTL_SEC = 120.0

state: dict[str, Any] = {
    "source": {},
    "positions": [],
    "prices": {},
    "bars": {},
    "last_seen": {},
    "cmd_queue": collections.deque(),
    "results": collections.deque(maxlen=100),
}


def _check_token(token: str) -> None:
    if BRIDGE_TOKEN and not hmac.compare_digest(token, BRIDGE_TOKEN):
        raise HTTPException(status_code=403, detail="invalid bridge token")


@app.get("/api/symbols")
def list_symbols():
    return {"symbols": sorted(state["prices"].keys())}


@app.post("/api/mt5/push")
def mt5_push(payload: dict[str, Any], token: str = Query(default="")):
    _check_token(token)
    now = time.time()

    if "source" in payload:
        state["source"] = {**payload["source"], "ts": now}
    if "positions" in payload:
        state["positions"] = payload["positions"]

    sym = payload.get("sym")
    if sym:
        if "price" in payload:
            state["prices"][sym] = {**payload["price"], "ts": now}
        if "history" in payload:
            for tf, rows in payload["history"].items():
                key = f"{sym}:{tf}"
                state["bars"][key] = len(rows)
                state["last_seen"][key] = now
        if "bars" in payload:
            for tf in payload["bars"]:
                key = f"{sym}:{tf}"
                state["last_seen"][key] = now

    return {"ok": True}


@app.get("/api/mt5/cmd")
def mt5_poll_cmd(token: str = Query(default="")):
    _check_token(token)
    cmd = state["cmd_queue"].popleft() if state["cmd_queue"] else None
    return {"cmd": cmd}


@app.post("/api/mt5/result")
def mt5_cmd_result(payload: dict[str, Any], token: str = Query(default="")):
    _check_token(token)
    state["results"].append({**payload, "ts": time.time()})
    return {"ok": True}


@app.get("/api/mt5/status")
def mt5_status():
    now = time.time()
    fresh = {k: (now - ts) < FRESH_TTL_SEC for k, ts in state["last_seen"].items()}
    return {
        "fresh": fresh,
        "bars": state["bars"],
        "price": state["prices"],
        "source": state["source"],
        "account": state["source"],
        "positions": state["positions"],
    }
