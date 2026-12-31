import csv
import io
import json
import re
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DATA_PATH = BASE_DIR / "data.json"
MANUAL_PATH = BASE_DIR / "manual.json"
FX_MORNING_PATH = BASE_DIR / "fx_morning.json"
FX_PREV_PATH = BASE_DIR / "fx_prev.json"

RAKUTEN_VTI_URL = "https://finance.yahoo.co.jp/quote/9I312179"
SP500_YAHOO_URL = "https://finance.yahoo.co.jp/quote/%5EGSPC"
ACWI_CANDIDATE_URLS = [
    "https://finance.yahoo.co.jp/quote/ACWI",
    "https://finance.yahoo.co.jp/quote/VT",
]
FX_API_URL = "https://open.er-api.com/v6/latest/USD"

JST = ZoneInfo("Asia/Tokyo")


def load_json_dict(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def load_existing_data() -> dict:
    data = load_json_dict(DATA_PATH)
    if "items" not in data:
        return {"updated_at": "", "items": []}
    return data


def load_manual_map() -> dict:
    data = load_json_dict(MANUAL_PATH)
    return {str(k): str(v) for k, v in data.items() if v}


def get_previous_value(existing: dict, label: str, fallback: str = "") -> str:
    for item in existing.get("items", []):
        if item.get("label") == label and item.get("value") not in ("", "手動入力待ち", "取得待ち"):
            return str(item["value"])
    return fallback


def parse_pct(value_str: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", value_str)
    return float(m.group(1)) if m else None


def parse_price_tail(value_str: str) -> str:
    m = re.search(r"%\s+([0-9][0-9,]*(?:\.[0-9]+)?)", value_str)
    if m:
        return m.group(1)
    m_num = re.search(r"([0-9][0-9,]*(?:\.[0-9]+)?)", value_str)
    return m_num.group(1) if m_num else ""


def fetch_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_json(url: str, timeout: int = 20) -> dict:
    return json.loads(fetch_text(url, timeout=timeout))


def fetch_acwi_usd() -> str:
    # 1. Yahoo Finance chart API
    chart_url = "https://query1.finance.yahoo.com/v8/finance/chart/ACWI?range=5d&interval=1d"
    try:
        payload = fetch_json(chart_url, timeout=20)
        result = ((payload.get("chart") or {}).get("result") or [None])[0] or {}
        meta = result.get("meta") or {}
        price = meta.get("regularMarketPrice")
        prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
        if price is not None and prev_close:
            price_f = float(price)
            prev_f = float(prev_close)
            if prev_f > 0:
                pct = (price_f / prev_f - 1.0) * 100.0
                return f"{pct:+.2f}%  {price_f:.2f} USD"
    except Exception as e:
        print(f"ACWI Yahoo API: ERROR {e}")

    # 2. Stooq CSV fallback
    stooq_url = "https://stooq.com/q/l/?s=acwi.us&f=sd2t2ohlcv&h&e=csv"
    try:
        csv_text = fetch_text(stooq_url, timeout=20)
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        if rows:
            row = rows[0]
            close_s = (row.get("Close") or "").strip()
            open_s = (row.get("Open") or "").strip()
            if close_s and close_s != "N/D":
                close_f = float(close_s)
                if open_s and open_s != "N/D" and float(open_s) > 0:
                    pct = (close_f / float(open_s) - 1.0) * 100.0
                    return f"{pct:+.2f}%  {close_f:.2f} USD"
                return f"{close_f:.2f} USD"
    except Exception as e:
        print(f"ACWI Stooq: ERROR {e}")

    return ""


def fetch_frankfurter_prev_rate(today_str: str) -> float | None:
    start_date = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    try:
        payload = fetch_json(
            f"https://api.frankfurter.app/{start_date}..{today_str}?from=USD&to=JPY",
            timeout=15,
        )
        rates_by_day = payload.get("rates") or {}
        valid_days = sorted(d for d in rates_by_day.keys() if d < today_str)
        if valid_days:
            last_day = valid_days[-1]
            jpy = (rates_by_day[last_day] or {}).get("JPY")
            if jpy is not None:
                return float(jpy)
    except Exception:
        pass

    for days_back in range(1, 8):
        d = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=days_back)).strftime("%Y-%m-%d")
        try:
            payload = fetch_json(f"https://api.frankfurter.app/{d}?from=USD&to=JPY", timeout=10)
            rate = (payload.get("rates") or {}).get("JPY")
            if rate is not None:
                return float(rate)
        except Exception:
            continue
    return None


def fetch_usd_jpy_api(now: datetime) -> tuple[str, float | None]:
    today_str = now.strftime("%Y-%m-%d")
    try:
        payload = fetch_json(FX_API_URL, timeout=20)
        jpy = (payload.get("rates") or {}).get("JPY")
        if jpy is None:
            return "", None
        jpy_val = float(jpy)

        prev_data = load_json_dict(FX_PREV_PATH)
        prev_rate = prev_data.get("rate")
        prev_date = prev_data.get("date")

        if prev_date != today_str and prev_rate is not None:
            prev_data = {"date": today_str, "prev_rate": float(prev_rate), "rate": jpy_val}
        else:
            if prev_data.get("prev_rate") is None:
                fallback_prev = fetch_frankfurter_prev_rate(today_str)
                prev_data["prev_rate"] = fallback_prev
            prev_data["date"] = today_str
            prev_data["rate"] = jpy_val

        FX_PREV_PATH.write_text(json.dumps(prev_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        base_rate = prev_data.get("prev_rate")
        pct_float = None
        pct_prefix = ""
        if base_rate is not None and float(base_rate) > 0:
            pct_float = (jpy_val / float(base_rate) - 1.0) * 100.0
            pct_prefix = f"{pct_float:+.2f}%  "

        return f"{pct_prefix}{jpy_val:.2f}", pct_float
    except Exception as e:
        print(f"ドル円API: ERROR {e}")
        return "", None


def update_fx_morning_if_due(now: datetime, fx_pct: float | None) -> dict:
    today_str = now.strftime("%Y-%m-%d")
    saved = load_json_dict(FX_MORNING_PATH)

    if saved.get("date") == today_str and saved.get("pct") is not None:
        return saved

    after_1005 = (now.hour > 10) or (now.hour == 10 and now.minute >= 5)
    if not after_1005 or fx_pct is None:
        return saved

    payload = {
        "date": today_str,
        "captured_at": now.strftime("%Y-%m-%d %H:%M"),
        "pct": fx_pct,
        "raw": f"{fx_pct:+.2f}%",
    }
    FX_MORNING_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Saved morning FX: {payload}")
    return payload


def fetch_yahoo_quote(page, url: str, label: str, is_fund: bool = False) -> tuple[str, int | None]:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(4000)
        compact = re.sub(r"\s+", " ", page.inner_text("body"))

        if is_fund:
            m_fund = re.search(
                r"([0-9]{2,3},[0-9]{3})\s+前日比\s+[+-]?[0-9,]+\s*\(([+-]\d+(?:\.\d+)?%)\)(?:\s+(\d{1,2}/\d{1,2}))?",
                compact,
            )
            if m_fund:
                price_str = m_fund.group(1)
                pct_str = m_fund.group(2)
                date_str = m_fund.group(3) or ""
                price_num = int(price_str.replace(",", ""))
                disp = f"{pct_str}  {price_str}" + (f" ({date_str})" if date_str else "")
                return disp, price_num

        m_idx = re.search(
            r"([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+\.[0-9]+)\s+前日比\s+[+-]?[0-9,.]+\s*\(([+-]\d+(?:\.\d+)?%)\)",
            compact,
        )
        if m_idx:
            price_str = m_idx.group(1)
            pct_str = m_idx.group(2)
            return f"{pct_str}  {price_str}", None

        print(f"{label}: parse miss ({url})")
    except Exception as e:
        print(f"{label}: ERROR ({url}) {e}")
    return "", None


def apply_fx_to_index(raw_value: str, fx_pct: float | None, prefix: str = "予 ") -> str:
    if not raw_value:
        return ""
    if fx_pct is None:
        return raw_value
    base_pct = parse_pct(raw_value)
    if base_pct is None:
        return raw_value

    rate = (1.0 + base_pct / 100.0) * (1.0 + fx_pct / 100.0) - 1.0
    price_tail = parse_price_tail(raw_value)
    if price_tail:
        return f"{prefix}{rate * 100.0:+.2f}%  {price_tail}"
    return f"{prefix}{rate * 100.0:+.2f}%"


def build_rakuten_forecast(price_num: int | None, sp_raw: str, fx_pct: float | None) -> str:
    if price_num is None or fx_pct is None:
        return ""
    sp_pct = parse_pct(sp_raw)
    if sp_pct is None:
        return ""

    rate = (1.0 + sp_pct / 100.0) * (1.0 + fx_pct / 100.0) - 1.0
    est_price = round(price_num * (1.0 + rate))
    return f"予 {rate * 100.0:+.2f}%  {est_price:,}"


def main() -> None:
    now = datetime.now(JST)
    today_str = now.strftime("%Y-%m-%d")

    existing = load_existing_data()
    manual = load_manual_map()

    rakuten_base = ""
    rakuten_price = None
    sp_raw = ""
    acwi_raw = fetch_acwi_usd()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        rakuten_base, rakuten_price = fetch_yahoo_quote(page, RAKUTEN_VTI_URL, "楽天VTI", is_fund=True)
        sp_raw, _ = fetch_yahoo_quote(page, SP500_YAHOO_URL, "S&P500", is_fund=False)
        if not acwi_raw:
            for url in ACWI_CANDIDATE_URLS:
                acwi_raw, _ = fetch_yahoo_quote(page, url, "オルカン", is_fund=False)
                if acwi_raw:
                    if "USD" not in acwi_raw:
                        acwi_raw = f"{acwi_raw} USD"
                    break
        browser.close()

    fx_api_str, fx_api_pct = fetch_usd_jpy_api(now)
    fx_morning = update_fx_morning_if_due(now, fx_api_pct)

    fx_latest_str = fx_api_str or manual.get("ドル円") or get_previous_value(existing, "ドル円", "")
    fx_latest_pct = fx_api_pct if fx_api_pct is not None else parse_pct(fx_latest_str)

    if fx_morning.get("date") == today_str and fx_morning.get("pct") is not None:
        fx_pct_for_calc = float(fx_morning["pct"])
        tail = parse_price_tail(fx_latest_str) or fx_latest_str
        fx_display = f"固 {fx_pct_for_calc:+.2f}%  {tail}".strip()
    else:
        fx_pct_for_calc = fx_latest_pct
        fx_display = fx_latest_str

    sp_raw = sp_raw or manual.get("S&P500") or get_previous_value(existing, "S&P500", "")
    prev_acwi = get_previous_value(existing, "オルカン", "")
    if "USD" not in prev_acwi:
        prev_acwi = ""
    acwi_raw = acwi_raw or manual.get("オルカン") or prev_acwi or "取得待ち"
    rakuten_forecast = build_rakuten_forecast(rakuten_price, sp_raw, fx_pct_for_calc)

    labels = ["オルカン", "楽天VTI", "S&P500", "ドル円"]
    items = []

    for label in labels:
        if label == "楽天VTI":
            value = (
                rakuten_forecast
                or rakuten_base
                or manual.get(label)
                or get_previous_value(existing, label, "手動入力待ち")
            )
        elif label == "オルカン":
            value = acwi_raw
        elif label == "S&P500":
            value = apply_fx_to_index(sp_raw, fx_pct_for_calc)
        else:
            value = fx_display
        items.append({"label": label, "value": value})
        print(f"{label}: {value}")

    payload = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "items": items,
    }
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved: {DATA_PATH}")


if __name__ == "__main__":
    main()
