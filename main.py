from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

import asyncio
import json
import requests
import os
import websockets
from websockets.exceptions import WebSocketException

app = FastAPI()

templates = Jinja2Templates(directory="templates")


alerts = []

WEBHOOK = os.getenv("DISCORD_WEBHOOK")
PASSWORD = os.getenv("DASH_PASSWORD")
UUID = os.getenv("SECRET_UUID")

SUPPORTED_COINS = ["NAS100", "MUU", "ETH", "WTI"]

MEXC_SYMBOLS = {coin: f"{coin}USDT" for coin in SUPPORTED_COINS if coin not in {"MUU", "NAS100", "WTI"}}
MEXC_FUTURES_SYMBOLS = {
    "MUU": "MUU_USDT",
    "NAS100": "NAS100_USDT",
    "WTI": "USOIL_USDT",
}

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

def parse_spot_trades(message):
    spot_coins = {symbol: coin for coin, symbol in MEXC_SYMBOLS.items()}
    coin = spot_coins.get(message.get("s"))
    if not coin:
        return []

    deals = message.get("d", {}).get("dealsList", [])
    return [(coin, float(deal["p"])) for deal in deals]


def parse_futures_trades(message):
    futures_coins = {symbol: coin for coin, symbol in MEXC_FUTURES_SYMBOLS.items()}
    coin = futures_coins.get(message.get("symbol"))
    if not coin or message.get("channel") != "push.deal":
        return []

    return [(coin, float(deal["p"])) for deal in message.get("data", [])]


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
        except requests.RequestException as webhook_error:
            print(f"Discord webhook error: {webhook_error}")
            continue

        if alert in alerts:
            alerts.remove(alert)


async def monitor_trade_stream(url, subscriptions, parse_message, stream_name):
    while True:
        try:
            async with websockets.connect(url, ping_interval=None) as websocket:
                for subscription in subscriptions:
                    await websocket.send(json.dumps(subscription))

                while True:
                    try:
                        raw_message = await asyncio.wait_for(websocket.recv(), timeout=20)
                    except asyncio.TimeoutError:
                        await websocket.send(json.dumps({"method": "ping"}))
                        continue

                    message = json.loads(raw_message)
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
    spot_symbols = list(MEXC_SYMBOLS.values())
    futures_symbols = list(MEXC_FUTURES_SYMBOLS.values())
    app.state.trade_stream_tasks = [
        asyncio.create_task(
            monitor_trade_stream(
                "wss://wbs-api.mexc.com/ws",
                [{
                    "method": "SUBSCRIPTION",
                    "params": [f"spot@public.deals.v3.api@{symbol}" for symbol in spot_symbols],
                }],
                parse_spot_trades,
                "MEXC spot",
            )
        ),
        asyncio.create_task(
            monitor_trade_stream(
                "wss://contract.mexc.com/edge",
                [
                    {"method": "sub.deal", "param": {"symbol": symbol}}
                    for symbol in futures_symbols
                ],
                parse_futures_trades,
                "MEXC futures",
            )
        ),
    ]


@app.on_event("shutdown")
async def shutdown():
    tasks = getattr(app.state, "trade_stream_tasks", [])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
