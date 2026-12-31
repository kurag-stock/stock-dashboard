import json
import re
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DATA_PATH = BASE_DIR / "data.json"
MANUAL_PATH = BASE_DIR / "manual.json"
FX_MORNING_PATH = BASE_DIR / "fx_morning.json"

RAKUTEN_VTI_URL = "https://finance.yahoo.co.jp/quote/9I312179"
SP500_YAHOO_URL = "https://finance.yahoo.co.jp/quote/%5EGSPC"
ACWI_YAHOO_URL = "https://finance.yahoo.co.jp/quote/ACWI"
FX_API_URL = "https://open.er-api.com/v6/latest/USD"

JST = ZoneInfo("Asia/Tokyo")


def load_existing_data() -> dict:
    if DATA_PATH.exists():
        try:
            return json.loads(DATA_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"updated_at": "", "items": []}


def load_manual_map() -> dict:
    if MANUAL_PATH.exists():
        try:
            data = json.loads(MANUAL_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if v}
        except Exception:
            pass
    return {}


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
    return m.group(1) if m else ""


def load_fx_morning() -> dict:
    if FX_MORNING_PATH.exists():
        try:
            data = json.loads(FX_MORNING_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def fetch_usd_jpy_api(existing: dict) -> tuple[str, float | None]:
    try:
        req = urllib.request.Request(
            FX_API_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rates = payload.get("rates") or {}
        jpy = rates.get("JPY")
        if jpy is None:
            return "", None
        jpy_val = float(jpy)

        # 前回保存されたドル円の数値があれば前日比を計算
        prev_str = get_previous_value(existing, "ドル円", "")
        prev_tail = parse_price_tail(prev_str).replace(",", "")
        pct_str = ""
        pct_float = None
        if prev_tail:
            try:
                prev_val = float(prev_tail)
                if prev_val > 0:
                    pct_float = (jpy_val / prev_val - 1.0) * 100.0
                    pct_str = f"{pct_float:+.2f}%  "
            except ValueError:
                pass

        return f"{pct_str}{jpy_val:.2f}", pct_float
    except Exception as e:
        print(f"ドル円API: ERROR {e}")
        return "", None


def update_fx_morning_if_due(now: datetime, fx_pct: float | None) -> dict:
    today_str = now.strftime("%Y-%m-%d")
    saved = load_fx_morning()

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


def fetch_yahoo_quote(page, url: str, label: str) -> tuple[str, int | None]:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(4000)
        compact = re.sub(r"\s+", " ", page.inner_text("body"))

        # 楽天VTI（投資信託）形式
        m_fund = re.search(
            r"9I312179\s+.*?([0-9]{2,3},[0-9]{3})\s+前日比\s+[+-]?[0-9,]+\s*\(([+-]\d+\.\d+%)\)(?:\s+(\d{1,2}/\d{1,2}))?",
            compact,
        )
        if m_fund:
            price_str = m_fund.group(1)
            pct_str = m_fund.group(2)
            date_str = m_fund.group(3) or ""
            price_num = int(price_str.replace(",", ""))
            disp = f"{pct_str}  {price_str}" + (f" ({date_str})" if date_str else "")
            return disp, price_num

        # 指数・ETF形式
        m_idx = re.search(
            r"([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+\.[0-9]+)\s+前日比\s+[+-]?[0-9,.]+\s*\(([+-]\d+\.\d+%)\)",
            compact,
        )
        if m_idx:
            price_str = m_idx.group(1)
            pct_str = m_idx.group(2)
            return f"{pct_str}  {price_str}", None

        print(f"{label}: parse miss")
    except Exception as e:
        print(f"{label}: ERROR {e}")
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
    acwi_raw = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        rakuten_base, rakuten_price = fetch_yahoo_quote(page, RAKUTEN_VTI_URL, "楽天VTI")
        sp_raw, _ = fetch_yahoo_quote(page, SP500_YAHOO_URL, "S&P500")
        acwi_raw, _ = fetch_yahoo_quote(page, ACWI_YAHOO_URL, "オルカン")
        browser.close()

    fx_api_str, fx_api_pct = fetch_usd_jpy_api(existing)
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
    acwi_raw = acwi_raw or manual.get("オルカン") or get_previous_value(existing, "オルカン", "")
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
            value = apply_fx_to_index(acwi_raw, fx_pct_for_calc)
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
