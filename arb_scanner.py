import os
import re
import json
import time
import requests
from datetime import datetime, timedelta, timezone

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

COINS = {
    "BTC": {"pm_name": "bitcoin", "min_qty": 0.01, "qty_decimals": 2},
    "ETH": {"pm_name": "ethereum", "min_qty": 0.1, "qty_decimals": 1},
}

BUDGET_USD = 200.0
MIN_PROFIT_USD = 5.0
MIN_PROFIT_PCT = 3.0
BYBIT_TAKER_FEE = 0.0002
ALERT_COOLDOWN_SEC = 1800
HISTORY_FILE = "sent_alerts.json"

TG_HOST = "api." + "telegram.org"
PM_CLOB_HOST = "clob." + "polymarket.com"
PM_GAMMA_HOST = "gamma-api." + "polymarket.com"
BYBIT_HOST = "api." + "bybit.com"


def load_history() -> dict:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_history(history: dict):
    now = time.time()
    cleaned = {k: v for k, v in history.items() if now - v < 86400}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)


def get_target_dates():
    now_utc = datetime.now(timezone.utc)
    target_dt = now_utc + timedelta(days=1) if now_utc.hour >= 8 else now_utc
    pm_month = target_dt.strftime("%B").lower()
    pm_date_str = f"{pm_month}-{target_dt.day}-{target_dt.year}"
    bybit_date_str = target_dt.strftime("%d%b%y").upper()
    return pm_date_str, bybit_date_str


def send_telegram(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
        return
    url = f"https://{TG_HOST}/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()
    except Exception as e:
        print(f"Telegram Error: {e}")


def get_clob_best_ask(token_id: str):
    url = f"https://{PM_CLOB_HOST}/book"
    try:
        r = requests.get(url, params={"token_id": token_id}, timeout=5).json()
        asks = r.get("asks", [])
        if asks:
            asks.sort(key=lambda x: float(x["price"]))
            return float(asks[0]["price"])
    except Exception:
        pass
    return None


def get_polymarket_markets(coin_pm_name: str, pm_date_str: str):
    slug = f"{coin_pm_name}-above-on-{pm_date_str}"
    url = f"https://{PM_GAMMA_HOST}/events"
    try:
        resp = requests.get(url, params={"slug": slug}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"PM Error {slug}: {e}")
        return []

    if not data:
        return []

    markets = []
    for m in data[0].get("markets", []):
        if m.get("closed"):
            continue
        question = m.get("question", "")
        match = re.search(r"above\s*\$?([\d,.]+)", question, re.IGNORECASE)
        if not match:
            continue
        strike = float(match.group(1).replace(",", ""))
        try:
            clob_ids = json.loads(m.get("clobTokenIds", "[]"))
        except Exception:
            continue
        if len(clob_ids) < 2:
            continue

        yes_ask = get_clob_best_ask(clob_ids[0])
        no_ask = get_clob_best_ask(clob_ids[1])
        if yes_ask and no_ask:
            markets.append({
                "question": question,
                "strike": strike,
                "yes_ask": yes_ask,
                "no_ask": no_ask,
            })
    return markets


def get_bybit_options(coin: str, expiry_code: str):
    url = f"https://{BYBIT_HOST}/v5/market/tickers"
    params = {"category": "option", "baseCoin": coin}
    try:
        resp = requests.get(url, params=params, timeout=10).json()
    except Exception as e:
        print(f"Bybit Error {coin}: {e}")
        return {}, 0.0

    items = resp.get("result", {}).get("list", [])
    calls = {}
    spot_price = 0.0

    for item in items:
        symbol = item.get("symbol", "")
        if f"-{expiry_code}-" not in symbol or not symbol.endswith("-C-USDT"):
            continue
        parts = symbol.split("-")
        strike = float(parts[2])
        bid = float(item.get("bid1Price") or 0)
        ask = float(item.get("ask1Price") or 0)
        spot_price = float(item.get("indexPrice") or spot_price)
        if bid > 0 and ask > 0:
            calls[strike] = {"bid": bid, "ask": ask, "symbol": symbol}

    return calls, spot_price


def calc_bybit_fee(spot: float, premium: float, qty: float) -> float:
    raw_fee = spot * BYBIT_TAKER_FEE * qty
    cap_fee = premium * 0.125 * qty
    return min(raw_fee, cap_fee)


def format_alert(coin, spot, expiry, question, side, shares, pm_price, pm_spend,
                 spread_type, k1, k2, qty, leg1_desc, leg2_desc, bybit_val,
                 fees, total_cost, payout, profit, roi):
    lines = [
        f"🚨 <b>АРБІТРАЖ {coin}! (Спот: ${spot:,.2f})</b>",
        f"📅 Експірація Bybit: {expiry}",
        "",
        f"📌 <b>Ринок:</b> {question}",
        f"1️⃣ <b>Polymarket:</b> Купити <b>{shares} {side}</b> по ${pm_price:.3f} = <b>${pm_spend:.2f}</b>",
        f"2️⃣ <b>Bybit {spread_type} ({k1:g}/{k2:g}):</b>",
        f"   • {leg1_desc}",
        f"   • {leg2_desc}",
        f"   • Сума/Маржа: <b>${bybit_val:.2f}</b> + комісія <b>${fees:.2f}</b>",
        "",
        f"💰 <b>Всього вкладено:</b> ${total_cost:.2f}",
        f"🎯 <b>Гарантована виплата:</b> ${payout:.2f}",
        f"✅ <b>ЧИСТИЙ ПРИБУТОК: +${profit:.2f} (+{roi:.1f}%)</b>",
    ]
    return "\n".join(lines)


def scan_coin(coin: str, cfg: dict, pm_date_str: str, bybit_date_str: str, history: dict) -> bool:
    pm_markets = get_polymarket_markets(cfg["pm_name"], pm_date_str)
    bybit_calls, spot = get_bybit_options(coin, bybit_date_str)

    if not pm_markets or not bybit_calls:
        print(f"[{coin}] No data for {pm_date_str} / {bybit_date_str}")
        return False

    sorted_strikes = sorted(bybit_calls.keys())
    min_qty = cfg["min_qty"]
    decimals = cfg["qty_decimals"]
    updated = False
    now = time.time()

    for pm in pm_markets:
        target = pm["strike"]
        if target not in sorted_strikes:
            continue
        idx = sorted_strikes.index(target)

        if idx > 0:
            k1 = sorted_strikes[idx - 1]
            k2 = target
            width = k2 - k1
            spread_cost = bybit_calls[k1]["ask"] - bybit_calls[k2]["bid"]
            if spread_cost > 0:
                unit_cost = pm["no_ask"] + (spread_cost / width)
                qty = round((BUDGET_USD / unit_cost) / width, decimals)
                if qty >= min_qty:
                    shares = int(round(qty * width))
                    pm_spend = shares * pm["no_ask"]
                    bybit_spend = qty * spread_cost
                    fees = calc_bybit_fee(spot, bybit_calls[k1]["ask"], qty) + calc_bybit_fee(spot, bybit_calls[k2]["bid"], qty)
                    total_cost = pm_spend + bybit_spend + fees
                    profit = float(shares) - total_cost
                    roi = (profit / total_cost) * 100 if total_cost > 0 else 0

                    if total_cost <= BUDGET_USD and profit >= MIN_PROFIT_USD and roi >= MIN_PROFIT_PCT:
                        key = f"{coin}_NO_{target}_{bybit_date_str}"
                        if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                            msg = format_alert(
                                coin, spot, bybit_date_str, pm["question"], "NO", shares,
                                pm["no_ask"], pm_spend, "Bull Call Spread", k1, k2, qty,
                                f"Купити {qty} Call {k1:g} (Ask ${bybit_calls[k1]['ask']})",
                                f"Продати {qty} Call {k2:g} (Bid ${bybit_calls[k2]['bid']})",
                                bybit_spend, fees, total_cost, float(shares), profit, roi
                            )
                            send_telegram(msg)
                            history[key] = now
                            updated = True

        if idx < len(sorted_strikes) - 1:
            k1 = target
            k2 = sorted_strikes[idx + 1]
            width = k2 - k1
            spread_credit = bybit_calls[k1]["bid"] - bybit_calls[k2]["ask"]
            if spread_credit > 0:
                unit_cost = pm["yes_ask"] + ((width - spread_credit) / width)
                qty = round((BUDGET_USD / unit_cost) / width, decimals)
                if qty >= min_qty:
                    shares = int(round(qty * width))
                    pm_spend = shares * pm["yes_ask"]
                    bybit_margin = shares - (qty * spread_credit)
                    fees = calc_bybit_fee(spot, bybit_calls[k1]["bid"], qty) + calc_bybit_fee(spot, bybit_calls[k2]["ask"], qty)
                    total_cost = pm_spend + bybit_margin + fees
                    profit = float(shares) - total_cost
                    roi = (profit / total_cost) * 100 if total_cost > 0 else 0

                    if total_cost <= BUDGET_USD and profit >= MIN_PROFIT_USD and roi >= MIN_PROFIT_PCT:
                        key = f"{coin}_YES_{target}_{bybit_date_str}"
                        if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                            msg = format_alert(
                                coin, spot, bybit_date_str, pm["question"], "YES", shares,
                                pm["yes_ask"], pm_spend, "Bear Call Spread", k1, k2, qty,
                                f"Продати {qty} Call {k1:g} (Bid ${bybit_calls[k1]['bid']})",
                                f"Купити {qty} Call {k2:g} (Ask ${bybit_calls[k2]['ask']})",
                                bybit_margin, fees, total_cost, float(shares), profit, roi
                            )
                            send_telegram(msg)
history[key] = now
updated = True
return updated
if name == "main":
pm_date, bybit_date = get_target_dates()
print(f"Scanning Polymarket ({pm_date}) vs Bybit ({bybit_date})...")
alert_history = load_history()
any_sent = False
for coin_symbol, coin_cfg in COINS.items():
if scan_coin(coin_symbol, coin_cfg, pm_date, bybit_date, alert_history):
any_sent = True
if any_sent:
save_history(alert_history)
print("Done.")
