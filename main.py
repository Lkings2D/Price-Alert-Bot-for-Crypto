from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

import asyncio
import json
import ssl
import requests
import os
import websockets
import certifi
from websockets.exceptions import WebSocketException

app = FastAPI()

templates = Jinja2Templates(directory="templates")


alerts = []
_discord_retry_at = 0.0

WEBHOOK = os.getenv("DISCORD_WEBHOOK")
PASSWORD = os.getenv("DASH_PASSWORD")
UUID = os.getenv("SECRET_UUID")

SUPPORTED_COINS = ["ETH"]
BYBIT_SPOT_SYMBOLS = {"ETH": "ETHUSDT"}

@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}

# LOGIN + DASHBOARD
@app.get("/", response_class=HTMLResponse)
async def home(request: Request, password: str = ""):

    if password != PASSWORD:

        return HTMLResponse("""

        <html>

        <body style="font-family:sans-serif;padding:40px;">

            <h1>Crypto Alert Login</h1>

            <form>

                <input
                    type="password"
                    name="password"
                    placeholder="Password"
                >

                <button type="submit">
                    Enter
                </button>

            </form>

        </body>

        </html>

        """)

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "crypto_alerts": alerts,
            "password": password,
            "coins": SUPPORTED_COINS,
            "mode": "crypto"
        }
    )


# ADD ALERT
@app.post("/add")
async def add_alert(
    request: Request,
    password: str = Form(...),
    coin: str = Form(...),
    price: float = Form(...),
    direction: str = Form("down")
):

    if password != PASSWORD:
        return {"error": "wrong password"}

    coin = coin.upper()
    if coin not in SUPPORTED_COINS:
        return {"error": "unsupported coin"}

    if direction not in ("down", "up"):
        direction = "down"

    alerts.append({"coin": coin, "price": price, "direction": direction})

    return HTMLResponse(f"""

    <script>
        window.location.href='/?password={password}'
    </script>

    """)

# REMOVE ALERT
@app.post("/remove")
async def remove_alert(
    request: Request,
    password: str = Form(...),
    index: int = Form(...)
):

    if password != PASSWORD:
        return {"error": "wrong password"}

    if 0 <= index < len(alerts):
        alerts.pop(index)

    return HTMLResponse(f"""

    <script>
        window.location.href='/?password={password}'
    </script>

    """)

def parse_bybit_trade(message):
    spot_coins = {symbol: coin for coin, symbol in BYBIT_SPOT_SYMBOLS.items()}
    trades = message.get("data", [])
    if not isinstance(trades, list):
        return []

    parsed_trades = []
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        coin = spot_coins.get(trade.get("s"))
        price = trade.get("p")
        if coin is not None and price is not None:
            parsed_trades.append((coin, float(price)))
    return parsed_trades


async def handle_trade(coin, current):
    global _discord_retry_at
    loop = asyncio.get_running_loop()

    for alert in list(alerts):
        if alert["coin"] != coin:
            continue

        alert_price = alert["price"]
        direction = alert.get("direction", "down")
        reached = current <= alert_price if direction == "down" else current >= alert_price
        if not reached:
            continue

        if loop.time() < _discord_retry_at:
            continue

        if not WEBHOOK:
            print("Discord webhook error: DISCORD_WEBHOOK is not configured")
            continue

        mention = f"<@{UUID}> " if UUID else ""
        msg = f"{mention}{coin} hit ${alert_price:,} (now ${current:,})"
        try:
            response = await asyncio.to_thread(
                requests.post,
                WEBHOOK,
                json={"content": msg},
                timeout=10,
            )
            if response.status_code == 429:
                try:
                    retry_after = float(response.headers.get("Retry-After", "10"))
                except (TypeError, ValueError):
                    retry_after = 10.0
                retry_after = max(retry_after, 0.0)
                _discord_retry_at = loop.time() + retry_after
                print(f"Discord webhook rate limited; retrying after {retry_after:.1f} seconds")
                continue

            response.raise_for_status()
            print(f"{coin} alert sent to Discord at ${current:,.2f}")
        except requests.RequestException as webhook_error:
            status_code = getattr(getattr(webhook_error, "response", None), "status_code", None)
            error_detail = f"HTTP {status_code}" if status_code else type(webhook_error).__name__
            print(f"Discord webhook error: {error_detail}")
            continue

        if alert in alerts:
            alerts.remove(alert)


async def monitor_trade_stream(url, parse_message, stream_name):
    while True:
        try:
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            async with websockets.connect(
                url,
                ping_interval=20,
                ping_timeout=20,
                ssl=ssl_context,
            ) as websocket:
                await websocket.send(json.dumps({
                    "op": "subscribe",
                    "args": ["publicTrade.ETHUSDT"],
                }))
                print(f"{stream_name} trade stream connected")
                loop = asyncio.get_running_loop()
                next_heartbeat = loop.time() + 20
                while True:
                    try:
                        raw_message = await asyncio.wait_for(
                            websocket.recv(),
                            timeout=max(0, next_heartbeat - loop.time()),
                        )
                    except asyncio.TimeoutError:
                        raw_message = None

                    if loop.time() >= next_heartbeat:
                        await websocket.send(json.dumps({"op": "ping"}))
                        next_heartbeat = loop.time() + 20

                    if raw_message is None:
                        continue

                    message = json.loads(raw_message)
                    if message.get("op") == "subscribe":
                        if message.get("success"):
                            print(f"{stream_name} trade stream subscribed")
                        else:
                            raise OSError(
                                f"{stream_name} subscription failed: {message.get('ret_msg')}"
                            )
                        continue
                    for coin, price in parse_message(message):
                        await handle_trade(coin, price)
        except asyncio.CancelledError:
            raise
        except (
            WebSocketException,
            OSError,
            asyncio.TimeoutError,
            json.JSONDecodeError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as stream_error:
            print(f"{stream_name} trade stream error: {stream_error}; reconnecting in 5 seconds")
            await asyncio.sleep(5)


@app.on_event("startup")
async def startup():
    app.state.trade_stream_tasks = [
        asyncio.create_task(
            monitor_trade_stream(
                "wss://stream.bybit.com/v5/public/spot",
                parse_bybit_trade,
                "Bybit ETH spot",
            )
        ),
    ]


@app.on_event("shutdown")
async def shutdown():
    tasks = getattr(app.state, "trade_stream_tasks", [])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
