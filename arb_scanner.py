import os, re, json, time, requests
from datetime import datetime, timedelta, timezone

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

COINS = [
    ("BTC", "bitcoin", 0.01, 2),
    ("ETH", "ethereum", 0.1, 1),
]

BUDGET_USD = 200.0
MIN_PROFIT_USD = 5.0
MIN_PROFIT_PCT = 3.0
BYBIT_TAKER_FEE = 0.0002
ALERT_COOLDOWN_SEC = 1800
HISTORY_FILE = "sent_alerts.json"

TG_HOST = "https://api." + "telegram.org"
PM_CLOB = "https://clob." + "polymarket.com"
PM_GAMMA = "https://gamma-api." + "polymarket.com"
BYBIT_HOSTS = ["https://api." + "bybit.com", "https://api." + "bytick.com"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json"
}

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_history(history):
    now = time.time()
    cleaned = {k: v for k, v in history.items() if now - v < 86400}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)

def get_target_dates():
    now_utc = datetime.now(timezone.utc)
    dt = now_utc + timedelta(days=1) if now_utc.hour >= 8 else now_utc
    pm_date = f"{dt.strftime('%B').lower()}-{dt.day}-{dt.year}"
    bybit_date = dt.strftime("%d%b%y").upper()
    return pm_date, bybit_date

def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
        return
    url = f"{TG_HOST}/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    try:
        requests.post(url, json=payload, timeout=10).raise_for_status()
    except Exception as e:
        print(f"Telegram Error: {e}")

def get_clob_best_ask(token_id):
    try:
        r = requests.get(f"{PM_CLOB}/book", params={"token_id": token_id}, headers=HEADERS, timeout=5).json()
        asks = r.get("asks", [])
        if asks:
            asks.sort(key=lambda x: float(x["price"]))
            return float(asks[0]["price"])
    except Exception:
        pass
    return None

def get_polymarket_markets(pm_name, pm_date):
    slug = f"{pm_name}-above-on-{pm_date}"
    try:
        resp = requests.get(f"{PM_GAMMA}/events", params={"slug": slug}, headers=HEADERS, timeout=10)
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
        q = m.get("question", "")
        match = re.search(r"above\s*\$?([\d,.]+)", q, re.IGNORECASE)
        if not match:
            continue
        strike = float(match.group(1).replace(",", ""))
        try:
            ids = json.loads(m.get("clobTokenIds", "[]"))
        except Exception:
            continue
        if len(ids) < 2:
            continue
        y_ask, n_ask = get_clob_best_ask(ids[0]), get_clob_best_ask(ids[1])
        if y_ask and n_ask:
            markets.append({"question": q, "strike": strike, "yes_ask": y_ask, "no_ask": n_ask})
    return markets

def get_bybit_options(coin, expiry):
    data = None
    for host in BYBIT_HOSTS:
        try:
            r = requests.get(f"{host}/v5/market/tickers", params={"category": "option", "baseCoin": coin}, headers=HEADERS, timeout=10)
            if r.status_code == 200 and r.text.strip().startswith("{"):
                data = r.json()
                break
        except Exception:
            continue

    if not data:
        print(f"Bybit Error {coin}: Blocked or empty response")
        return {}, 0.0

    calls, spot = {}, 0.0
    for item in data.get("result", {}).get("list", []):
        sym = item.get("symbol", "")
        if f"-{expiry}-" not in sym or not sym.endswith("-C-USDT"):
            continue
        strike = float(sym.split("-")[2])
        bid, ask = float(item.get("bid1Price") or 0), float(item.get("ask1Price") or 0)
        spot = float(item.get("indexPrice") or spot)
        if bid > 0 and ask > 0:
            calls[strike] = {"bid": bid, "ask": ask}
    return calls, spot

def calc_fee(spot, prem, qty):
    return min(spot * BYBIT_TAKER_FEE * qty, prem * 0.125 * qty)

def scan_coin(coin, pm_name, min_qty, decimals, pm_date, bybit_date, history):
    pm_markets = get_polymarket_markets(pm_name, pm_date)
    calls, spot = get_bybit_options(coin, bybit_date)
    if not pm_markets or not calls:
        print(f"[{coin}] No data: PM={len(pm_markets)} markets, Bybit={len(calls)} strikes")
        return False
    print(f"[{coin}] OK! Spot=${spot:,.2f} | PM={len(pm_markets)} | Bybit={len(calls)}")
    strikes = sorted(calls.keys())
    updated, now = False, time.time()
    for pm in pm_markets:
        t = pm["strike"]
        if t not in strikes:
            continue
        idx = strikes.index(t)
        if idx > 0:
            k1, k2 = strikes[idx - 1], t
            w = k2 - k1
            sc = calls[k1]["ask"] - calls[k2]["bid"]
            if sc > 0:
                qty = round((BUDGET_USD / (pm["no_ask"] + sc / w)) / w, decimals)
                if qty >= min_qty:
                    sh = int(round(qty * w))
                    pm_s, bb_s = sh * pm["no_ask"], qty * sc
                    fees = calc_fee(spot, calls[k1]["ask"], qty) + calc_fee(spot, calls[k2]["bid"], qty)
                    tot = pm_s + bb_s + fees
                    prof = float(sh) - tot
                    roi = (prof / tot) * 100 if tot > 0 else 0
                    if tot <= BUDGET_USD and prof >= MIN_PROFIT_USD and roi >= MIN_PROFIT_PCT:
                        key = f"{coin}_NO_{t}_{bybit_date}"
                        if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                            send_telegram(f"🚨 <b>АРБІТРАЖ {coin}! (Спот: ${spot:,.2f})</b>\n📅 {bybit_date}\n📌 {pm['question']}\n1️⃣ Polymarket: <b>{sh} NO</b> по ${pm['no_ask']:.3f} = <b>${pm_s:.2f}</b>\n2️⃣ Bybit Bull Call ({k1:g}/{k2:g}): Buy {qty} C{k1:g} (${calls[k1]['ask']}) / Sell {qty} C{k2:g} (${calls[k2]['bid']}) = <b>${bb_s:.2f}</b> + комісія <b>${fees:.2f}</b>\n💰 Вкладено: ${tot:.2f} | Виплата: ${sh:.2f}\n✅ <b>ЧИСТИЙ ПРИБУТОК: +${prof:.2f} (+{roi:.1f}%)</b>")
                            history[key], updated = now, True
        if idx < len(strikes) - 1:
            k1, k2 = t, strikes[idx + 1]
            w = k2 - k1
            cr = calls[k1]["bid"] - calls[k2]["ask"]
            if cr > 0:
                qty = round((BUDGET_USD / (pm["yes_ask"] + (w - cr) / w)) / w, decimals)
                if qty >= min_qty:
                    sh = int(round(qty * w))
                    pm_s, bb_m = sh * pm["yes_ask"], sh - (qty * cr)
                    fees = calc_fee(spot, calls[k1]["bid"], qty) + calc_fee(spot, calls[k2]["ask"], qty)
                    tot = pm_s + bb_m + fees
                    prof = float(sh) - tot
                    roi = (prof / tot) * 100 if tot > 0 else 0
                    if tot <= BUDGET_USD and prof >= MIN_PROFIT_USD and roi >= MIN_PROFIT_PCT:
                        key = f"{coin}_YES_{t}_{bybit_date}"
                        if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                            send_telegram(f"🚨 <b>АРБІТРАЖ {coin}! (Спот: ${spot:,.2f})</b>\n📅 {bybit_date}\n📌 {pm['question']}\n1️⃣ Polymarket: <b>{sh} YES</b> по ${pm['yes_ask']:.3f} = <b>${pm_s:.2f}</b>\n2️⃣ Bybit Bear Call ({k1:g}/{k2:g}): Sell {qty} C{k1:g} (${calls[k1]['bid']}) / Buy {qty} C{k2:g} (${calls[k2]['ask']}) = маржа <b>${bb_m:.2f}</b> + комісія <b>${fees:.2f}</b>\n💰 Задіяно: ${tot:.2f} | Виплата: ${sh:.2f}\n✅ <b>ЧИСТИЙ ПРИБУТОК: +${prof:.2f} (+{roi:.1f}%)</b>")
                            history[key], updated = now, True
    return updated

def main():
    pm_d, bb_d = get_target_dates()
    print(f"Scanning {pm_d} vs {bb_d}...")
    hist = load_history()
    if any(scan_coin(c, p, m, d, pm_d, bb_d, hist) for c, p, m, d in COINS):
        save_history(hist)
    print("Done.")

if __name__ == "__main__":
    main()
