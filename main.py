import os
import re
import json
import time
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from google import genai


def log(msg: str):
    print(msg, flush=True)


# --- 1. Render HTTP сервер ва Keep-alive ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Moliya Bot (Hedge-Fund Filter) is running!".encode("utf-8"))

    def log_message(self, format, *args):
        return


def run_http_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    log(f"HTTP сервер {port}-портда ишга тушди.")
    server.serve_forever()


def keep_alive_loop():
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "https://moliya-bot-z9f1.onrender.com").rstrip("/")
    time.sleep(30)
    while True:
        try:
            requests.get(render_url, timeout=15)
            log(f"Keep-alive сўров юборилди: {render_url}")
        except Exception as e:
            log(f"Keep-alive хатоси: {e}")
        time.sleep(240)


# --- 2. Созламалар ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
NEWS_API_KEY = os.environ.get("NEWS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MT5_PRICE_FEED_URL = os.environ.get("MT5_PRICE_FEED_URL", "").strip()

CANDIDATE_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_MODELS", "gemini-2.5-flash,gemini-2.0-flash").split(",")
    if m.strip()
]

UZ_TZ = timezone(timedelta(hours=5))
MAX_DAILY_GEMINI_CALLS = int(os.environ.get("MAX_DAILY_GEMINI_CALLS", "18"))
MAX_PROCESSED_URLS = 1000
MIN_CONFIDENCE = int(os.environ.get("MIN_CONFIDENCE", "70"))
SIGNAL_TTL_MINUTES = max(5, int(os.environ.get("SIGNAL_TTL_MINUTES", "30")))

DEFAULT_MT5_OFFSETS = {
    "Nasdaq (US100)": -375.0,  # NQ=F -> US100Cash# rollover farqi (env орқали янгиланг)
    "USD/JPY": 0.0,
    "GBP/USD": 0.0,
    "USD/CAD": 0.0,
    "WTI Oil": 0.0,
}


def load_mt5_offsets() -> dict:
    offsets = dict(DEFAULT_MT5_OFFSETS)
    raw = os.environ.get("MT5_OFFSETS_JSON", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    offsets[k] = float(v)
        except Exception as e:
            log(f"MT5_OFFSETS_JSON parse хатоси: {e}")
    return offsets


MT5_OFFSETS = load_mt5_offsets()

WINDOWS_UZ = [
    (720, 810, "Лондон ойнаси (12:00–13:30 UZ)"),
    (1050, 1170, "Нью-Йорк / АҚШ макро ойнаси (17:30–19:30 UZ)"),
]

RSS_FEEDS = [
    ("FXStreet Forex", "https://xml.fxstreet.com/news/forex-news/index.xml"),
    ("Investing Forex", "https://www.investing.com/rss/news_1.rss"),
    ("Investing Economy", "https://www.investing.com/rss/news_14.rss"),
    ("CNBC Economy", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]

MARKET_IMPACT_KEYWORDS = (
    "cpi", "inflation", "fomc", "fed", "federal reserve", "powell",
    "interest rate", "rate cut", "rate hike", "nfp", "non-farm", "nonfarm",
    "payroll", "unemployment", "jobless", "gdp", "pmi", "manufacturing",
    "services", "retail sales", "pce", "boe", "bank of england", "bailey",
    "boc", "bank of canada", "macklem", "boj", "ueda", "ecb", "lagarde",
    "pboc", "central bank", "tariff", "tariffs", "sanctions",
    "treasury", "yield", "yields", "gbp/usd", "gbpusd", "usd/jpy", "usdjpy",
    "usd/cad", "usdcad", "nasdaq", "us100", "dxy", "crude oil", "wti", "opec"
)

NOISE_KEYWORDS = (
    "24k", "22k", "18k", "retail rates", "city retail", "jewellery", "jewelry",
    "gold price", "xau/usd", "xauusd", "bullion",
    "visakhapatnam", "andhra pradesh", "mumbai", "delhi", "chennai",
    "kolkata", "hyderabad", "bengaluru", "pune", "ahmedabad", "hallmark", "wedding",
    "bitcoin", "ethereum", "solana", "ripple", "xrp", "dogecoin", "crypto",
    "forint", "nbh", "hungarian", "zloty", "koruna", "lira", "rand", "peso", "rupee",
    "sensex", "nifty", "bse",
    "price forecast", "technical analysis", "chart of the day", "elliott wave",
    "fibo retracement", "fibonacci", "crossroads"
)

MACRO_OVERRIDE_KEYWORDS = (
    "cpi", "pce", "inflation", "fomc", "fed", "powell",
    "interest rate", "rate cut", "rate hike", "nfp", "nonfarm", "payroll",
    "gdp", "pmi", "tariff", "tariffs", "boe", "boc", "boj", "ecb", "opec"
)

MARKET_SYMBOLS = {
    "Nasdaq (US100)": (["NQ=F", "^NDX"], 2, "US100Cash#"),
    "USD/JPY": (["JPY=X"], 3, "USDJPY#"),
    "GBP/USD": (["GBPUSD=X"], 5, "GBPUSD#"),
    "USD/CAD": (["CAD=X"], 5, "USDCAD#"),
    "WTI Oil": (["CL=F", "USO"], 2, "XTIUSD"),
}

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
processed_urls = []
processed_urls_set = set()
daily_state = {"date": None, "calls": 0}
sent_in_current_window = {"window_key": None, "sent": False}

ttl_lock = threading.Lock()
active_signal_ttl = {
    "signal_id": None,
    "window_label": None,
    "summary": None,
    "expires_at": None,
    "notified": True,
}


def mark_url_processed(url: str):
    if url in processed_urls_set:
        return
    processed_urls.append(url)
    processed_urls_set.add(url)
    if len(processed_urls) > MAX_PROCESSED_URLS:
        oldest = processed_urls.pop(0)
        processed_urls_set.discard(oldest)


def get_uz_now() -> datetime:
    return datetime.now(UZ_TZ)


def get_active_window(now_uz: datetime):
    mins = now_uz.hour * 60 + now_uz.minute
    for start_m, end_m, label in WINDOWS_UZ:
        if start_m <= mins <= end_m:
            key = f"{now_uz.strftime('%Y-%m-%d')}_{start_m}_{end_m}"
            return key, label
    return None, None


def can_call_gemini(now_uz: datetime) -> bool:
    today_str = now_uz.strftime("%Y-%m-%d")
    if daily_state["date"] != today_str:
        daily_state["date"] = today_str
        daily_state["calls"] = 0
    return daily_state["calls"] < MAX_DAILY_GEMINI_CALLS


def register_gemini_call(now_uz: datetime):
    today_str = now_uz.strftime("%Y-%m-%d")
    if daily_state["date"] != today_str:
        daily_state["date"] = today_str
        daily_state["calls"] = 0
    daily_state["calls"] += 1


def clean_html_tags(raw_text: str) -> str:
    if not raw_text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", raw_text)
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_telegram_formatting(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*-{3,}\s*$", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\*{1,2}([^*\n]+)\*{1,2}", r"\1", cleaned)
    cleaned = cleaned.replace("**", "").replace("*", "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_market_relevant_article(title: str, description: str) -> bool:
    combined = f"{title} {description}".lower()
    if any(noise in combined for noise in NOISE_KEYWORDS):
        return False
    if any(macro in combined for macro in MACRO_OVERRIDE_KEYWORDS):
        return True
    return any(kw in combined for kw in MARKET_IMPACT_KEYWORDS)


# --- 3. Хедж-фонд & Техник индикаторлар ---
def compute_ema(prices: list, period: int = 20) -> float:
    if len(prices) < period:
        return sum(prices) / len(prices)
    k = 2 / (period + 1)
    ema = sum(prices[:period]) / period
    for p in prices[period:]:
        ema = p * k + ema * (1 - k)
    return ema


def compute_rsi(prices: list, period: int = 14) -> float:
    if len(prices) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def fetch_external_mt5_prices() -> dict:
    if not MT5_PRICE_FEED_URL:
        return {}
    try:
        resp = requests.get(MT5_PRICE_FEED_URL, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log(f"MT5_PRICE_FEED_URL хатоси: {e}")
        return {}


def fetch_technical_snapshot(symbol: str, decimals: int, mt5_symbol: str, label: str, external_mt5: dict) -> dict:
    headers = {"User-Agent": "Mozilla/5.0"}
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=15m&range=5d"
    resp = requests.get(url, headers=headers, timeout=12)
    resp.raise_for_status()
    data = resp.json()

    result = data["chart"]["result"][0]
    meta = result["meta"]
    quote = result["indicators"]["quote"][0]

    closes = [float(c) for c in quote.get("close", []) if c is not None]
    highs = [float(h) for h in quote.get("high", []) if h is not None]
    lows = [float(l) for l in quote.get("low", []) if l is not None]

    current_price = meta.get("regularMarketPrice")
    if current_price is None and closes:
        current_price = closes[-1]
    if current_price is None or float(current_price) <= 0:
        raise ValueError(f"Нарх топилмади: {symbol}")

    current_price = round(float(current_price), decimals)
    ema20 = round(compute_ema(closes[-50:], 20), decimals) if closes else current_price
    rsi14 = round(compute_rsi(closes[-40:], 14), 1) if closes else 50.0

    recent_high_24h = round(max(highs[-96:]), decimals) if highs else current_price
    recent_low_24h = round(min(lows[-96:]), decimals) if lows else current_price

    ref_price_24h = closes[-96] if len(closes) >= 96 else (closes[0] if closes else current_price)
    pct_change_24h = round(((current_price - ref_price_24h) / ref_price_24h) * 100, 2) if ref_price_24h else 0.0

    range_24h = max(recent_high_24h - recent_low_24h, 1e-9)
    pos_in_range = round(((current_price - recent_low_24h) / range_24h) * 100, 1)

    if pos_in_range >= 85:
        liq_status = "24h High"
    elif pos_in_range <= 15:
        liq_status = "24h Low"
    else:
        liq_status = f"Range ({pos_in_range}%)"

    abs_pct = abs(pct_change_24h)
    if 0.30 <= abs_pct <= 1.35:
        rs_status = "OPTIMAL_TREND"
    elif abs_pct < 0.30:
        rs_status = "WEAK_FLAT"
    else:
        rs_status = "OVEREXTENDED"

    # MT5 таянч баҳоси: аввал ташқи feed, бўлмаса feed_price + offset
    if mt5_symbol in external_mt5 and float(external_mt5[mt5_symbol]) > 0:
        mt5_ref = round(float(external_mt5[mt5_symbol]), decimals)
        mt5_source = "LIVE_MT5_FEED"
    else:
        offset = float(MT5_OFFSETS.get(label, 0.0))
        mt5_ref = round(current_price + offset, decimals)
        mt5_source = f"OFFSET({offset:+})"

    mt5_ema20 = round(ema20 + (mt5_ref - current_price), decimals)
    trend = "Bullish" if mt5_ref > mt5_ema20 else "Bearish"

    return {
        "symbol": symbol,
        "mt5_symbol": mt5_symbol,
        "decimals": decimals,
        "price": current_price,
        "mt5_ref": mt5_ref,
        "mt5_source": mt5_source,
        "ema20": ema20,
        "mt5_ema20": mt5_ema20,
        "rsi14": rsi14,
        "trend": trend,
        "pct_24h": pct_change_24h,
        "rs_status": rs_status,
        "high_24h": recent_high_24h,
        "low_24h": recent_low_24h,
        "liq_status": liq_status,
    }


def fetch_all_market_data():
    external_mt5 = fetch_external_mt5_prices()
    blocks = []
    snapshots = {}

    for label, (candidates, decimals, mt5_symbol) in MARKET_SYMBOLS.items():
        snap = None
        for sym in candidates:
            try:
                snap = fetch_technical_snapshot(sym, decimals, mt5_symbol, label, external_mt5)
                break
            except Exception as e:
                log(f"Техник маълумот хатоси ({label} / {sym}): {e}")

        if snap:
            snapshots[label] = snap
            blocks.append(
                f"- {label} [MT5: {snap['mt5_symbol']} | Src: {snap['symbol']} | {snap['mt5_source']}]: "
                f"MT5_Ref={snap['mt5_ref']} (Feed={snap['price']}) | "
                f"24h={snap['pct_24h']:+.2f}% [{snap['rs_status']}] | "
                f"MT5_EMA20={snap['mt5_ema20']} ({snap['trend']}) | RSI={snap['rsi14']} | "
                f"24h Low/High={snap['low_24h']}/{snap['high_24h']} [{snap['liq_status']}]"
            )
        else:
            blocks.append(f"- {label}: Noma'lum")

    return "\n".join(blocks), snapshots


# --- 4. Янгиликларни олиш ---
def fetch_all_rss_feeds():
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    articles = []
    for feed_name, feed_url in RSS_FEEDS:
        try:
            resp = requests.get(feed_url, headers=headers, timeout=15)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[:7]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = clean_html_tags(item.findtext("description") or "")
                if title and link:
                    articles.append({"title": title, "description": desc, "url": link})
        except Exception as e:
            log(f"RSS [{feed_name}] хатоси: {e}")
    return articles


def fetch_newsapi_articles():
    if not NEWS_API_KEY:
        return []
    url = "https://newsapi.org/v2/everything"
    params = {
        "q": (
            '("GBP/USD" OR "USD/JPY" OR "USD/CAD" OR Nasdaq OR DXY OR "crude oil" OR WTI) '
            'AND (Fed OR FOMC OR CPI OR PCE OR inflation OR NFP OR PMI OR "interest rate" OR BoE OR BoC OR BoJ OR yields OR tariff)'
        ),
        "language": "en",
        "sortBy": "publishedAt",
        "pageSize": 15,
        "apiKey": NEWS_API_KEY,
    }
    articles = []
    try:
        response = requests.get(url, params=params, timeout=20)
        response.raise_for_status()
        for art in response.json().get("articles", []):
            if art.get("url") and art.get("title"):
                articles.append({
                    "title": art.get("title", "").strip(),
                    "description": clean_html_tags(art.get("description") or ""),
                    "url": art.get("url", "").strip(),
                })
    except Exception as e:
        log(f"NewsAPI хатоси: {e}")
    return articles


def fetch_combined_news():
    return fetch_all_rss_feeds() + fetch_newsapi_articles()


# --- 5. Валидация ва MT5 баҳосига мослаштириш ---
def validate_and_align_signal(text: str, snapshots: dict):
    upper = text.upper()
    if "SIGNAL YOQ" in upper:
        return None

    asset_m = re.search(r"^Aktiv:\s*([^\n(|]+)", text, flags=re.MULTILINE | re.IGNORECASE)
    bias_m = re.search(r"^Bias:\s*(BULLISH|BEARISH|MIXED)", text, flags=re.MULTILINE | re.IGNORECASE)
    conf_m = re.search(r"^Confidence:\s*(\d{1,3})", text, flags=re.MULTILINE | re.IGNORECASE)
    dir_m = re.search(r"^Yo'nalish:\s*(BUY|SELL)", text, flags=re.MULTILINE | re.IGNORECASE)
    entry_m = re.search(r"^Entry:\s*([0-9.+-]+)", text, flags=re.MULTILINE | re.IGNORECASE)
    sl_m = re.search(r"^SL:\s*([0-9.+-]+)", text, flags=re.MULTILINE | re.IGNORECASE)
    tp_m = re.search(r"^TP:\s*([0-9.+-]+)", text, flags=re.MULTILINE | re.IGNORECASE)

    if not (asset_m and bias_m and conf_m and dir_m and entry_m and sl_m and tp_m):
        return None

    asset = asset_m.group(1).strip()
    if asset not in snapshots:
        return None

    bias = bias_m.group(1).upper()
    conf = int(conf_m.group(1))
    direction = dir_m.group(1).upper()

    if bias == "MIXED" or conf < MIN_CONFIDENCE:
        return None
    if direction == "SELL" and bias != "BEARISH":
        return None
    if direction == "BUY" and bias != "BULLISH":
        return None

    snap = snapshots[asset]
    ref = snap["mt5_ref"]
    dec = snap["decimals"]

    entry = float(entry_m.group(1))
    sl = float(sl_m.group(1))
    tp = float(tp_m.group(1))

    # Агар модель Entry/SL/TP ни feed нархида берган бўлса, MT5_Ref га қайта боғлаймиз
    max_drift = max(abs(ref) * 0.005, 10 ** (-dec) * 20)
    if abs(entry - ref) > max_drift:
        delta_from_feed = entry - snap["price"]
        if abs(delta_from_feed) <= max_drift:
            entry = ref + delta_from_feed
            sl = ref + (sl - snap["price"])
            tp = ref + (tp - snap["price"])
        else:
            # Ҳаддан ташқари узоқ фарқда Entry ни MT5_Ref га яқинлаштирамиз
            risk_dist = abs(entry - sl) if abs(entry - sl) > 0 else (ref * 0.001)
            reward_dist = abs(tp - entry) if abs(tp - entry) > 0 else (risk_dist * 1.5)
            entry = ref
            if direction == "SELL":
                sl = ref + risk_dist
                tp = ref - reward_dist
            else:
                sl = ref - risk_dist
                tp = ref + reward_dist

    # Йўналиш текшируви
    if direction == "SELL" and not (sl > entry > tp):
        risk_dist = max(abs(sl - entry), ref * 0.0008)
        reward_dist = max(abs(tp - entry), risk_dist * 1.5)
        sl = entry + risk_dist
        tp = entry - reward_dist
    elif direction == "BUY" and not (tp > entry > sl):
        risk_dist = max(abs(entry - sl), ref * 0.0008)
        reward_dist = max(abs(tp - entry), risk_dist * 1.5)
        sl = entry - risk_dist
        tp = entry + reward_dist

    entry = round(entry, dec)
    sl = round(sl, dec)
    tp = round(tp, dec)

    d_entry = round(entry - ref, dec)
    d_sl = round(sl - ref, dec)
    d_tp = round(tp - ref, dec)

    aligned_text = re.sub(r"^Entry:.*$", f"Entry: {entry:.{dec}f} (MT5_Ref: {ref:.{dec}f} | Δ {d_entry:+.{dec}f})", text, flags=re.MULTILINE | re.IGNORECASE)
    aligned_text = re.sub(r"^SL:.*$", f"SL: {sl:.{dec}f} (Δ {d_sl:+.{dec}f})", aligned_text, flags=re.MULTILINE | re.IGNORECASE)
    aligned_text = re.sub(r"^TP:.*$", f"TP: {tp:.{dec}f} (Δ {d_tp:+.{dec}f})", aligned_text, flags=re.MULTILINE | re.IGNORECASE)
    return aligned_text


def extract_signal_summary(signal_text: str) -> str:
    asset = ""
    direction = ""
    for line in signal_text.splitlines():
        if line.lower().startswith("aktiv:"):
            asset = line.split(":", 1)[1].strip()
        elif "yo'nalish:" in line.lower():
            direction = line.split(":", 1)[1].strip()
    parts = [p for p in (asset, direction) if p]
    return " | ".join(parts) if parts else "Сигнал"


def analyze_single_best_signal(title: str, description: str, market_data_text: str, window_label: str) -> str:
    if not client:
        return ""

    prompt = (
        "Sen institutsional Hedge Fund uslubida ishlaydigan fundamental va texnik treyder-tahlilchisisisan.\n"
        f"Hozirgi vaqt oynasi: {window_label}. Signal TTL: {SIGNAL_TTL_MINUTES} daqiqa.\n"
        "Quyidagi makroiqtisodiy yangilik va 5 ta aktiv (Nasdaq (US100), USD/JPY, GBP/USD, USD/CAD, WTI Oil — OLTINSIZ) "
        "ma'lumotlariga qarab FAQAT BITTA eng kuchli aktivni tanla.\n\n"
        "QAT'IY HEDGE-FOND VA MT5 MOSLIK QOIDALARI:\n"
        "1. Entry, SL va TP ALBATTA tanlangan aktivning MT5_Ref narxiga mos bo'lsin (katta rollover farqi bo'lmasin).\n"
        "2. Relative Strength (%): OPTIMAL_TREND (0.30%..1.35%) ustuvor; WEAK_FLAT/OVEREXTENDED bo'lsa 'SIGNAL YOQ: Kuzatuv rejimi'.\n"
        "3. Bias BULLISH -> faqat Buy; Bias BEARISH -> faqat Sell; MIXED yoki Confidence < 70 -> 'SIGNAL YOQ: Kuzatuv rejimi'.\n"
        "4. Markdown belgilarini (###, **, ---) umuman ishlatma.\n\n"
        f"JORIY BOZOR MA'LUMOTLARI (MT5 MOSLASHTIRILGAN):\n{market_data_text}\n\n"
        f"YANGILIK: {title}\n"
        f"TAVSIF: {description or 'Tavsif yoq'}\n\n"
        "Javobni faqat quyidagi ko'rinishda yoz:\n"
        "Oyna: [vaqt oynasi]\n"
        "Aktiv: [Nasdaq (US100) | USD/JPY | GBP/USD | USD/CAD | WTI Oil]\n"
        "Bias: [BULLISH yoki BEARISH]\n"
        "Confidence: [70..100]\n"
        "Yo'nalish: [Buy yoki Sell]\n"
        "Entry: [MT5_Ref atrofidagi raqam]\n"
        "SL: [himoya Stop Loss raqami]\n"
        "TP: [maqsad Take Profit raqami]\n"
        "Hedge-Fond va Nozik qoida: [RS + 24h likvidlik + MT5 spread/offset eslatmasi + 15-30m wick/close tasdiq + SL majburiy]\n\n"
        "Bu tahlil moliyaviy maslahat emas, faqat o'quv/tahliliy mo'ljal."
    )

    for model_name in CANDIDATE_MODELS:
        for attempt in range(1, 3):
            try:
                response = client.models.generate_content(model=model_name, contents=prompt)
                cleaned = clean_telegram_formatting((response.text or "").strip())
                if cleaned:
                    return cleaned
            except Exception as e:
                err_str = str(e)
                log(f"Gemini хатоси [{model_name} | уриниш {attempt}/2]: {err_str}")
                if "404" in err_str or "NOT_FOUND" in err_str:
                    break
                if ("503" in err_str or "UNAVAILABLE" in err_str or "500" in err_str or "429" in err_str) and attempt < 2:
                    time.sleep(3)
                else:
                    break
    return ""


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=20,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        log(f"Telegram хатоси: {e}")
        return False


def schedule_signal_ttl(signal_id: str, window_label: str, summary: str):
    expires_at = get_uz_now() + timedelta(minutes=SIGNAL_TTL_MINUTES)
    with ttl_lock:
        active_signal_ttl["signal_id"] = signal_id
        active_signal_ttl["window_label"] = window_label
        active_signal_ttl["summary"] = summary
        active_signal_ttl["expires_at"] = expires_at
        active_signal_ttl["notified"] = False


def ttl_expiry_watcher():
    while True:
        time.sleep(30)
        now_uz = get_uz_now()
        payload = None
        with ttl_lock:
            expires_at = active_signal_ttl["expires_at"]
            if (
                expires_at is not None
                and not active_signal_ttl["notified"]
                and now_uz >= expires_at
            ):
                active_signal_ttl["notified"] = True
                payload = (
                    active_signal_ttl["signal_id"],
                    active_signal_ttl["window_label"],
                    active_signal_ttl["summary"],
                )

        if payload:
            signal_id, window_label, summary = payload
            msg = (
                f"⏱ TTL EXPIRED ({now_uz.strftime('%H:%M')} UZ)\n"
                f"Ойна: {window_label}\n"
                f"Сигнал: {summary} (ID: {signal_id})\n"
                f"Амал қилиш муддати ({SIGNAL_TTL_MINUTES} дақиқа) тугади. "
                f"Тасдиқланмаган лимит ордерларни текширинг ёки бекор қилинг."
            )
            if send_telegram_message(msg):
                log(f"TTL EXPIRED хабари юборилди ({signal_id}).")
            else:
                with ttl_lock:
                    if active_signal_ttl["signal_id"] == signal_id:
                        active_signal_ttl["notified"] = False


def notify_startup():
    now_str = get_uz_now().strftime("%H:%M")
    send_telegram_message(
        f"✅ Бот 24/7 (Hedge-Fund Filter v2 + MT5 Align + TTL Watcher) ишга тушди ({now_str} UZ)\n"
        f"Инструментлар: Nasdaq, USD/JPY, GBP/USD, USD/CAD, WTI Oil\n"
        f"Созламалар: Bias/Conf>={MIN_CONFIDENCE}%, TTL={SIGNAL_TTL_MINUTES}m, MT5_OFFSETS={MT5_OFFSETS}"
    )


def main_loop():
    threading.Thread(target=run_http_server, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()
    threading.Thread(target=ttl_expiry_watcher, daemon=True).start()
    notify_startup()

    while True:
        now_uz = get_uz_now()
        window_key, window_label = get_active_window(now_uz)

        if not window_key:
            log(f"[{now_uz.strftime('%H:%M')} UZ] Нозик вақт ойнасидан ташқари — лимит тежалмоқда (15 дақиқа кутиш).")
            time.sleep(900)
            continue

        if sent_in_current_window["window_key"] != window_key:
            sent_in_current_window["window_key"] = window_key
            sent_in_current_window["sent"] = False

        if sent_in_current_window["sent"]:
            log(f"[{now_uz.strftime('%H:%M')} UZ] {window_label} учун сигнал аллақачон берилган.")
            time.sleep(600)
            continue

        if not can_call_gemini(now_uz):
            log("Кунлик бепул Gemini лимити тўлди.")
            time.sleep(1800)
            continue

        try:
            articles = fetch_combined_news()
            for art in articles:
                url = art.get("url")
                if not url or url in processed_urls_set:
                    continue
                mark_url_processed(url)

                title = art.get("title", "")
                desc = art.get("description", "")
                if not is_market_relevant_article(title, desc):
                    continue

                market_data, snapshots = fetch_all_market_data()
                raw_signal = analyze_single_best_signal(title, desc, market_data, window_label)
                register_gemini_call(get_uz_now())

                aligned_signal = validate_and_align_signal(raw_signal, snapshots) if raw_signal else None
                if aligned_signal:
                    now_sig = get_uz_now()
                    signal_id = f"{window_key}_{now_sig.strftime('%H%M')}"
                    msg = (
                        f"🎯 Нозик Сигнал ({now_sig.strftime('%H:%M')} UZ | TTL {SIGNAL_TTL_MINUTES}m)\n\n"
                        f"{aligned_signal}\n\n"
                        f"📰 {title}\n"
                        f"🔗 {url}"
                    )
                    if send_telegram_message(msg):
                        sent_in_current_window["sent"] = True
                        schedule_signal_ttl(signal_id, window_label, extract_signal_summary(aligned_signal))
                        log(f"Hedge-Fund фильтрли сигнал юборилди ({window_label}, TTL={SIGNAL_TTL_MINUTES}m).")
                        break
                else:
                    log("Шартларга мос кучли сигнал чиқмади ёки MT5 валидациядан ўтмади.")
        except Exception as e:
            log(f"Цикл хатоси: {e}")

        time.sleep(300)


if __name__ == "__main__":
    main_loop()
