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

WEBHOOK = os.getenv("DISCORD_WEBHOOK")
PASSWORD = os.getenv("DASH_PASSWORD")
UUID = os.getenv("SECRET_UUID")

SUPPORTED_COINS = ["ETH"]
BINANCE_SPOT_SYMBOLS = {"ETH": "ETHUSDT"}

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

def parse_binance_trade(message):
    spot_coins = {symbol: coin for coin, symbol in BINANCE_SPOT_SYMBOLS.items()}
    coin = spot_coins.get(message.get("s"))
    if not coin or message.get("e") != "trade":
        return []

    return [(coin, float(message["p"]))]


async def handle_trade(coin, current):
    for alert in list(alerts):
        if alert["coin"] != coin:
            continue

        alert_price = alert["price"]
        direction = alert.get("direction", "down")
        reached = current <= alert_price if direction == "down" else current >= alert_price
        if not reached:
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
            response.raise_for_status()
            print(f"{coin} alert sent to Discord at ${current:,.2f}")
        except requests.RequestException as webhook_error:
            print(f"Discord webhook error: {webhook_error}")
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
                print(f"{stream_name} trade stream connected")
                while True:
                    message = json.loads(await websocket.recv())
                    for coin, price in parse_message(message):
                        await handle_trade(coin, price)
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
                "wss://stream.binance.com:9443/ws/ethusdt@trade",
                parse_binance_trade,
                "Binance ETH spot",
            )
        ),
    ]


@app.on_event("shutdown")
async def shutdown():
    tasks = getattr(app.state, "trade_stream_tasks", [])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
