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
    "https://finance.yahoo.co.jp/quote/03311187",
    "https://finance.yahoo.co.jp/quote/2559.T",
    "https://finance.yahoo.co.jp/quote/ACWI",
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


def fetch_json(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_frankfurter_prev_rate(today_str: str) -> float | None:
    # 直近数日の中で、今日より前の営業日レートを取得
    for days_back in range(1, 6):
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

        # 別日になっていたら前日レートを確定（なければ Frankfurter から補完）
        if prev_date != today_str and prev_rate is not None:
            prev_data = {"date": today_str, "prev_rate": float(prev_rate), "rate": jpy_val}
            FX_PREV_PATH.write_text(json.dumps(prev_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif "prev_rate" not in prev_data:
            fallback_prev = fetch_frankfurter_prev_rate(today_str)
            prev_data = {"date": today_str, "prev_rate": fallback_prev, "rate": jpy_val}
            FX_PREV_PATH.write_text(json.dumps(prev_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            prev_data["rate"] = jpy_val
            FX_PREV_PATH.write_text(json.dumps(prev_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        base_rate = prev_data.get("prev_rate")
        pct_float = None
        pct_prefix = ""
        if base_rate and float(base_rate) > 0:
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


def fetch_yahoo_quote(page, url: str, label: str) -> tuple[str, int | None]:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(4000)
        compact = re.sub(r"\s+", " ", page.inner_text("body"))

        # 投資信託（楽天VTI / オルカン投信）形式
        m_fund = re.search(
            r"(?:9I312179|03311187)\s+.*?([0-9]{2,3},[0-9]{3})\s+前日比\s+[+-]?[0-9,]+\s*\(([+-]\d+\.\d+\%)\)(?:\s+(\d{1,2}/\d{1,2}))?",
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
            r"([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+\.[0-9]+)\s+前日比\s+[+-]?[0-9,.]+\s*\(([+-]\d+\.\d+\%)\)",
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
