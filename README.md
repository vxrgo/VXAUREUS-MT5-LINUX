# VXAUREUS MT5 LINUX (Headless Wine + Python Bridge + Self-Healing Watchdog)

A production-ready, **systemd-native** infrastructure template for running **MetaTrader 5** headlessly on a Linux VPS (Ubuntu 24.04) under Wine, bridging the Windows `MetaTrader5` Python API to any native Linux application (FastAPI, Node.js, Go, etc.) over localhost HTTP, and keeping the stack alive 24/7 with an automated self-healing watchdog.

---

## Architecture

```mermaid
flowchart LR
    subgraph VPS["Linux VPS (Ubuntu 24.04 + systemd)"]
        subgraph Wine["mt5-terminal.service (Wine + Xvfb :99)"]
            MT5["MetaTrader 5<br/>(terminal64.exe)"]
            VNC["x11vnc :5900<br/>+ noVNC :6080<br/>(localhost only)"]
        end

        Bridge["mt5-bridge.service<br/>(Windows Python 3.12 in Wine)<br/>MetaTrader5 Python API"]
        App["Your Linux Trading App<br/>(e.g. FastAPI on 127.0.0.1:7860)"]
        Watchdog["mt5-watchdog.service<br/>(Linux Python 3)"]
        Caddy["Caddy Reverse Proxy<br/>(HTTPS :80/:443)"]
    end

    Broker["Broker Server"]
    HC["Optional External Heartbeat<br/>(e.g. Healthchecks.io)"]
    Admin["Operator Browser<br/>(SSH Tunnel for noVNC)"]

    MT5 <-->|"Market Data & Orders"| Broker
    Bridge <-->|"MT5 IPC"| MT5
    Bridge -->|"POST /api/mt5/push<br/>(ticks, bars, history, account, positions)"| App
    Bridge <-->|"GET /api/mt5/cmd<br/>POST /api/mt5/result"| App
    Watchdog -->|"Health & Freshness Poll<br/>(/api/symbols, /api/mt5/status)"| App
    Watchdog -.->|"Force Recover / Restart<br/>& Ctrl+E Algo Trading"| Wine
    Watchdog -.->|"Ping / /fail"| HC
    Caddy <--> App
    Admin -.->|"ssh -L 6080:127.0.0.1:6080"| VNC
```

---

## Key Features

* **Headless Wine + noVNC (`scripts/start-stack.sh`):** Launches `Xvfb`, localhost-bound `x11vnc` + `websockify` (noVNC), dismisses startup popups, enables Algo Trading (`Ctrl+E`), and runs `terminal64.exe` under `systemd`.
* **Wine Python ↔ Linux REST Bridge (`bridge/mt5-bridge.py`):**
  * Streams live ticks, forming multi-timeframe bars (`1m`–`1mo`), full bar history, account snapshots, and open positions to your local Linux app.
  * Polls an order command queue (`open`, `close`, `close_all`, `modify_sl`, `deals`) with automatic filling-mode fallback (`IOC` → `FOK` → `RETURN`) and post-fill SL/TP re-anchoring relative to actual fill price.
  * Self-exits on repeated empty MT5 API responses so `systemd` cleanly restarts the bridge.
* **Self-Healing Watchdog (`watchdog/watchdog.py`):**
  * Monitors app responsiveness (`/api/symbols`) and feed freshness (`/api/mt5/status`) every 25s.
  * Detects `systemd` units stuck in `activating` / `deactivating` / `failed` states and runs force recovery (`systemctl kill -s KILL` → `reset-failed` → `start`), flushing queued commands on bridge recovery to prevent orphan orders.
  * Escalates stale feeds: restarts `mt5-bridge` after 2× stale checks, and performs a clean `wineserver -k` + full stack restart after 4× stale checks.
  * Automatically re-enables MT5 **Algo Trading** (`Ctrl+E` via `xdotool`) if `trade_allowed` drops to `false`.
  * Supports optional external dead-man's-switch heartbeat (`HEALTHCHECK_URL`, e.g., Healthchecks.io).
* **Minimal Reference Receiver (`examples/receiver/main.py`):** Drop-in FastAPI receiver implementing the complete HTTP contract so you can test the stack immediately before connecting your own strategy engine.

---

## Repository Layout

```text
.
├── .env.example                 # Configuration & secret placeholders
├── bridge/
│   └── mt5-bridge.py            # Wine Python <-> Linux REST bridge
├── watchdog/
│   └── watchdog.py              # Self-healing systemd watchdog
├── scripts/
│   ├── start-stack.sh           # Xvfb + x11vnc + noVNC + Wine MT5 launcher
│   └── install-systemd.sh       # Installs scripts, env template, and systemd units
├── systemd/
│   ├── mt5-terminal.service
│   ├── mt5-bridge.service
│   └── mt5-watchdog.service
└── examples/
    ├── Caddyfile.example        # Hardened HTTPS reverse proxy template
    └── receiver/
        ├── main.py              # Minimal FastAPI receiver example
        └── requirements.txt
```

---

## Quick Start (Ubuntu 24.04)

### 1. Install System Dependencies

```bash
sudo dpkg --add-architecture i386
sudo apt-get update
sudo apt-get install -y wine wine64 wine32 xvfb x11vnc websockify novnc xdotool python3 python3-venv curl
```

### 2. Initialize Wine Prefix, MetaTrader 5, and Windows Python

```bash
sudo mkdir -p /opt/mt5/prefix
export WINEPREFIX=/opt/mt5/prefix
export DISPLAY=:99

# Start temporary virtual display + noVNC for one-time GUI installation
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
x11vnc -localhost -display :99 -nopw -forever -bg
websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 &
```

Connect from your local machine using an SSH tunnel and open `http://localhost:6080/vnc.html`:

```bash
ssh -L 6080:127.0.0.1:6080 root@<YOUR_VPS_IP>
```

Inside the Wine prefix:
1. Install **MetaTrader 5** (`mt5setup.exe`) into `C:\Program Files\MetaTrader 5`, log in to your broker account, and enable **Algo Trading**.
2. Install **Windows Python 3.12** (`python-3.12.x-amd64.exe`) into `C:\py312` and install the bridge packages:
   ```bash
   WINEPREFIX=/opt/mt5/prefix wine C:\py312\python.exe -m pip install MetaTrader5 requests
   ```

### 3. Install Scripts & Systemd Units

```bash
sudo ./scripts/install-systemd.sh
sudo nano /etc/mt5-stack/mt5.env
```

Set at minimum:
* `MT5_BRIDGE_TOKEN` — generate with `openssl rand -hex 24`
* `VNC_PASSWORD` — strong password for localhost VNC
* `MT5_APP_SERVICE` — systemd unit name of your Linux receiver app (optional)
* `HEALTHCHECK_URL` — optional Healthchecks.io ping URL

### 4. Start the Stack

```bash
# Optional: run the example FastAPI receiver to test the bridge
cd examples/receiver
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
MT5_BRIDGE_TOKEN="<YOUR_TOKEN>" .venv/bin/uvicorn main:app --host 127.0.0.1 --port 7860

# Enable and start the MT5 systemd services
sudo systemctl enable --now mt5-terminal mt5-bridge mt5-watchdog
```

Verify health:

```bash
curl -s http://127.0.0.1:7860/api/mt5/status | python3 -m json.tool
```

---

## Bridge HTTP Contract

All bridge requests include `?token=<MT5_BRIDGE_TOKEN>`.

| Endpoint | Method | Direction | Purpose |
| :--- | :--- | :--- | :--- |
| `/api/mt5/push` | `POST` | Bridge → App | Streams ticks, multi-TF bars, history, account info, and open positions |
| `/api/mt5/cmd` | `GET` | Bridge ← App | Polls next pending command (`open`, `close`, `close_all`, `modify_sl`, `deals`) |
| `/api/mt5/result` | `POST` | Bridge → App | Reports execution result (`ok`, `retcode`, verified `ticket`, fill `price`, `sl`, `tp`) |
| `/api/mt5/status` | `GET` | Watchdog ← App | Returns `fresh` map, `source`/`account` (`trade_allowed`), and `positions` |
| `/api/symbols` | `GET` | Watchdog ← App | Lightweight liveness check (`HTTP 200`) |

---

## Security Best Practices

* **Never expose VNC/noVNC publicly.** `start-stack.sh` binds `x11vnc` and `websockify` strictly to `127.0.0.1`. Always connect via `ssh -L 6080:127.0.0.1:6080`.
* **Keep `/etc/mt5-stack/mt5.env` at `chmod 600`** and never commit real `.env` files.
* **Keep your trading strategy private.** Use this repository as your open infrastructure layer and keep strategy logic, models, and credentials in a separate private repository.

---

## Disclaimer

This software is provided as-is under the MIT License without warranty of any kind. Automated trading carries significant financial risk—always test thoroughly on a demo account before deploying to a live account.
