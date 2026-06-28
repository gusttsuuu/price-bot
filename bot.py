import os
import json
import logging
from io import BytesIO

import httpx
from gtts import gTTS
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("pricebot")

BOT_TOKEN = os.environ.get("BOT_TOKEN")
OWNER_ID = int(os.environ.get("USER_ID", "0"))
DATA_DIR = os.environ.get("DATA_DIR", ".")
ALERTS_FILE = os.path.join(DATA_DIR, "alerts.json")
CHECK_INTERVAL = 20  # seconds between price checks

CRYPTO_QUOTES = ("USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "BTC", "ETH", "BNB")
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

# ----------------------------- storage -----------------------------

def load_alerts():
    try:
        with open(ALERTS_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"next_id": 1, "alerts": []}


def save_alerts(data):
    with open(ALERTS_FILE, "w") as f:
        json.dump(data, f, indent=2)


# resolution cache: symbol -> "binance" / "yahoo"
SOURCE_CACHE = {}

# --------------------------- price fetch ---------------------------

BINANCE_HOSTS = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
]

YAHOO_HOSTS = [
    "https://query2.finance.yahoo.com",
    "https://query1.finance.yahoo.com",
]



COINGECKO_IDS = {
    'BTC': 'bitcoin', 'ETH': 'ethereum', 'BNB': 'binancecoin',
    'SOL': 'solana', 'XRP': 'ripple', 'ADA': 'cardano',
    'AVAX': 'avalanche-2', 'DOT': 'polkadot', 'MATIC': 'matic-network',
    'LINK': 'chainlink', 'LTC': 'litecoin', 'UNI': 'uniswap',
    'ATOM': 'cosmos', 'NEAR': 'near', 'FTM': 'fantom',
    'DOGE': 'dogecoin', 'SHIB': 'shiba-inu', 'TON': 'the-open-network',
    'SUI': 'sui', 'APT': 'aptos', 'ARB': 'arbitrum', 'OP': 'optimism',
}

async def _binance_price(client, symbol):
    for host in BINANCE_HOSTS:
        try:
            r = await client.get(
                f"{host}/api/v3/ticker/price",
                params={"symbol": symbol},
                headers=HTTP_HEADERS,
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                if "price" in data:
                    return float(data["price"])
        except Exception:
            continue
    return None


async def _yahoo_price(client, symbol):
    for host in YAHOO_HOSTS:
        try:
            r = await client.get(
                f"{host}/v8/finance/chart/{symbol}",
                params={"interval": "1d", "range": "1d"},
                headers=HTTP_HEADERS,
                timeout=10,
            )
            if r.status_code == 200:
                result = r.json()["chart"]["result"]
                if result:
                    return float(result[0]["meta"]["regularMarketPrice"])
        except Exception:
            continue
    return None




async def _coingecko_price(client, symbol):
    """Fallback using CoinGecko — very cloud-friendly, no auth needed."""
    # Strip quote currency (USDT, BTC, etc.) to get base asset
    base = symbol.upper()
    for q in CRYPTO_QUOTES:
        if base.endswith(q) and len(base) > len(q):
            base = base[:-len(q)]
            break
    coin_id = COINGECKO_IDS.get(base)
    if not coin_id:
        return None
    try:
        r = await client.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": coin_id, "vs_currencies": "usd"},
            headers=HTTP_HEADERS,
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json()
            if coin_id in data:
                return float(data[coin_id]["usd"])
    except Exception:
        pass
    return None

async def get_price(symbol):
    """Return (price, source) or (None, None). Auto-routes crypto vs stock."""
    symbol = symbol.upper()
    async with httpx.AsyncClient() as client:
        source = SOURCE_CACHE.get(symbol)

        # Decide order to try
        if source == "binance":
            order = [_binance_price]
        elif source == "yahoo":
            order = [_yahoo_price]
        elif symbol.endswith(CRYPTO_QUOTES):
            order = [_binance_price, _coingecko_price, _yahoo_price]
        else:
            order = [_yahoo_price, _binance_price]

        for fn in order:
            try:
                price = await fn(client, symbol)
            except Exception as e:
                logger.warning("price fetch error %s on %s: %s", fn.__name__, symbol, e)
                price = None
            if price is not None:
                SOURCE_CACHE[symbol] = "binance" if fn is _binance_price else "yahoo"
                return price, SOURCE_CACHE[symbol]
    return None, None


def fmt(n):
    if n >= 1000:
        return f"{n:,.2f}"
    if n >= 1:
        return f"{n:,.4f}".rstrip("0").rstrip(".")
    return f"{n:.8f}".rstrip("0").rstrip(".")


# ---------------------------- security -----------------------------

def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user and update.effective_user.id == OWNER_ID:
            return await func(update, context)
        # silently ignore strangers
    return wrapper


# ---------------------------- commands -----------------------------

@owner_only
async def cmd_start(update: Update, context):
    await update.message.reply_text(
        "Price alert bot is live.\n\n"
        "Commands:\n"
        "/alert SYMBOL PRICE  – set an alert\n"
        "/alerts  – list active alerts\n"
        "/cancel N  – cancel alert #N  (or /cancel all)\n"
        "/price SYMBOL  – current price\n\n"
        "Examples:\n"
        "/alert BTCUSDT 61000\n"
        "/alert ETHUSDT 2400\n"
        "/alert BDMS.BK 22.5   (Thai stock)\n"
        "/alert AAPL 230   (US stock)"
    )


@owner_only
async def cmd_price(update: Update, context):
    if not context.args:
        await update.message.reply_text("Usage: /price BTCUSDT")
        return
    symbol = context.args[0].upper()
    price, source = await get_price(symbol)
    if price is None:
        await update.message.reply_text(f"Couldn't find a price for {symbol}.")
    else:
        await update.message.reply_text(f"{symbol}: {fmt(price)}  ({source})")


@owner_only
async def cmd_alert(update: Update, context):
    if len(context.args) < 2:
        await update.message.reply_text("Usage: /alert BTCUSDT 61000")
        return
    symbol = context.args[0].upper()
    try:
        target = float(context.args[1].replace(",", ""))
    except ValueError:
        await update.message.reply_text("Price must be a number, e.g. /alert BTCUSDT 61000")
        return

    price, source = await get_price(symbol)
    if price is None:
        await update.message.reply_text(f"Couldn't find a price for {symbol}. Check the symbol.")
        return

    direction = "above" if target > price else "below"
    data = load_alerts()
    alert_id = data["next_id"]
    data["next_id"] += 1
    data["alerts"].append({
        "id": alert_id,
        "symbol": symbol,
        "target": target,
        "direction": direction,
        "chat_id": update.effective_chat.id,
    })
    save_alerts(data)

    arrow = "rises to" if direction == "above" else "drops to"
    await update.message.reply_text(
        f"✅ Alert #{alert_id} set.\n"
        f"{symbol} now {fmt(price)} — I'll ping you when it {arrow} {fmt(target)}."
    )


@owner_only
async def cmd_alerts(update: Update, context):
    data = load_alerts()
    if not data["alerts"]:
        await update.message.reply_text("No active alerts.")
        return
    lines = ["Active alerts:"]
    for a in data["alerts"]:
        arrow = "↑" if a["direction"] == "above" else "↓"
        lines.append(f"#{a['id']}  {a['symbol']}  {arrow} {fmt(a['target'])}")
    await update.message.reply_text("\n".join(lines))


@owner_only
async def cmd_cancel(update: Update, context):
    if not context.args:
        await update.message.reply_text("Usage: /cancel 3   or   /cancel all")
        return
    data = load_alerts()
    if context.args[0].lower() == "all":
        n = len(data["alerts"])
        data["alerts"] = []
        save_alerts(data)
        await update.message.reply_text(f"Cancelled all {n} alerts.")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /cancel 3   or   /cancel all")
        return
    before = len(data["alerts"])
    data["alerts"] = [a for a in data["alerts"] if a["id"] != target_id]
    save_alerts(data)
    if len(data["alerts"]) < before:
        await update.message.reply_text(f"Cancelled alert #{target_id}.")
    else:
        await update.message.reply_text(f"No alert #{target_id} found.")


# ------------------------ background checker -----------------------

async def make_voice(text):
    """Return BytesIO mp3 of the spoken text, or None on failure."""
    try:
        buf = BytesIO()
        gTTS(text=text, lang="en").write_to_fp(buf)
        buf.seek(0)
        buf.name = "alert.mp3"
        return buf
    except Exception as e:
        logger.warning("TTS failed: %s", e)
        return None


def spoken_price(symbol, price):
    base = symbol
    for q in CRYPTO_QUOTES:
        if symbol.endswith(q):
            base = symbol[: -len(q)]
            break
    base = base.replace(".BK", "")
    return f"{base} crossing {fmt(price).split('.')[0]}"


async def check_prices(context: ContextTypes.DEFAULT_TYPE):
    data = load_alerts()
    if not data["alerts"]:
        return

    symbols = {a["symbol"] for a in data["alerts"]}
    prices = {}
    for s in symbols:
        p, _ = await get_price(s)
        if p is not None:
            prices[s] = p

    triggered = []
    remaining = []
    for a in data["alerts"]:
        price = prices.get(a["symbol"])
        if price is None:
            remaining.append(a)
            continue
        hit = (a["direction"] == "above" and price >= a["target"]) or \
              (a["direction"] == "below" and price <= a["target"])
        if hit:
            triggered.append((a, price))
        else:
            remaining.append(a)

    if triggered:
        data["alerts"] = remaining
        save_alerts(data)

    for a, price in triggered:
        text = f"🚨 {a['symbol']} crossed {fmt(a['target'])}\nNow: {fmt(price)}"
        await context.bot.send_message(chat_id=a["chat_id"], text=text)
        voice = await make_voice(spoken_price(a["symbol"], price))
        if voice is not None:
            try:
                await context.bot.send_audio(
                    chat_id=a["chat_id"], audio=voice, title=f"{a['symbol']} alert"
                )
            except Exception as e:
                logger.warning("send_audio failed: %s", e)


# ------------------------------ main -------------------------------

def main():
    if not BOT_TOKEN or OWNER_ID == 0:
        raise SystemExit("BOT_TOKEN and USER_ID environment variables must be set.")

    os.makedirs(DATA_DIR, exist_ok=True)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("price", cmd_price))
    app.add_handler(CommandHandler("alert", cmd_alert))
    app.add_handler(CommandHandler("alerts", cmd_alerts))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    app.job_queue.run_repeating(check_prices, interval=CHECK_INTERVAL, first=5)

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
