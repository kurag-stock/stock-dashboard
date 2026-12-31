import json
import re
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
DATA_PATH = BASE_DIR / "data.json"
MANUAL_PATH = BASE_DIR / "manual.json"
FX_MORNING_PATH = BASE_DIR / "fx_morning.json"

SEKAI_KABUKA_URL = "https://sekai-kabuka.com/"
RAKUTEN_VTI_URL = "https://finance.yahoo.co.jp/quote/9I312179"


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


def get_previous_value(existing: dict, label: str, fallback: str = "取得待ち") -> str:
    for item in existing.get("items", []):
        if item.get("label") == label and item.get("value") not in ("", "手動入力待ち", "取得待ち"):
            return str(item["value"])
    return fallback


def parse_pct(value_str: str) -> float | None:
    m = re.search(r"([+-]?\d+\.\d+)\s*%", value_str)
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


def update_fx_morning_if_due(now: datetime, sekai: dict) -> dict:
    today_str = now.strftime("%Y-%m-%d")
    saved = load_fx_morning()

    if saved.get("date") == today_str and saved.get("pct") is not None:
        return saved

    after_1005 = (now.hour > 10) or (now.hour == 10 and now.minute >= 5)
    if not after_1005:
        return saved

    fx_pct = parse_pct(sekai.get("ドル円", ""))
    if fx_pct is None:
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


def parse_sekai_kabuka(text: str) -> dict:
    compact = re.sub(r"\s+", " ", text)
    results = {}

    m_sp = re.search(
        r"S&P\s*500\s+([+-]?\d+\.\d+)\s*%\s+[+-]?\d+\.\d+\s*%\s+([0-9,]+\.\d+)",
        compact,
        flags=re.IGNORECASE,
    )
    if m_sp:
        results["S&P500"] = f"{float(m_sp.group(1)):+.2f}%  {m_sp.group(2)}"

    m_fx = re.search(
        r"ドル/?円(?:\s+USD/?JPY)?\s+([0-9,]+\.\d+)\s+[0-9,]+\.\d+\s+([+-]?\d+\.\d+)\s*%",
        compact,
        flags=re.IGNORECASE,
    )
    if m_fx:
        results["ドル円"] = f"{float(m_fx.group(2)):+.2f}%  {m_fx.group(1)}"

    m_acwi = re.search(
        r"(?:オルカン|ACWI|全世界株式)[^0-9+-]{0,40}([+-]?\d+\.\d+)\s*%\s*([0-9,]+\.\d+)",
        compact,
        flags=re.IGNORECASE,
    )
    if m_acwi:
        results["オルカン"] = f"{float(m_acwi.group(1)):+.2f}%  {m_acwi.group(2)}"

    return results


def fetch_sekai_kabuka() -> dict:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(SEKAI_KABUKA_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            body_text = page.inner_text("body")
            browser.close()
        return parse_sekai_kabuka(body_text)
    except Exception as e:
        print(f"世界株価: ERROR {e}")
        return {}


def fetch_rakuten_vti_base() -> tuple[str, int | None]:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(RAKUTEN_VTI_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            body_text = page.inner_text("body")
            browser.close()

        compact = re.sub(r"\s+", " ", body_text)
        m = re.search(
            r"9I312179\s+.*?([0-9]{2,3},[0-9]{3})\s+前日比\s+[+-]?[0-9,]+\s*\(([+-]\d+\.\d+%)\)(?:\s+(\d{1,2}/\d{1,2}))?",
            compact,
        )
        if m:
            price_str = m.group(1)
            pct_str = m.group(2)
            date_str = m.group(3) or ""
            price_num = int(price_str.replace(",", ""))
            base_display = f"{pct_str}  {price_str}" + (f" ({date_str})" if date_str else "")
            return base_display, price_num
    except Exception as e:
        print(f"楽天VTI: ERROR {e}")
    return "", None


def apply_fx_to_index(raw_value: str, fx_pct: float | None, prefix: str = "予 ") -> str:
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
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")

    existing = load_existing_data()
    manual = load_manual_map()
    sekai = fetch_sekai_kabuka()
    rakuten_base, rakuten_price = fetch_rakuten_vti_base()

    fx_morning = update_fx_morning_if_due(now, sekai)
    fx_latest_str = sekai.get("ドル円") or manual.get("ドル円") or get_previous_value(existing, "ドル円", "")
    fx_latest_pct = parse_pct(fx_latest_str)

    if fx_morning.get("date") == today_str and fx_morning.get("pct") is not None:
        fx_pct_for_calc = float(fx_morning["pct"])
        fx_display = f"固 {fx_pct_for_calc:+.2f}%  {parse_price_tail(fx_latest_str)}".strip()
    else:
        fx_pct_for_calc = fx_latest_pct
        fx_display = fx_latest_str

    sp_raw = sekai.get("S&P500") or manual.get("S&P500") or get_previous_value(existing, "S&P500", "")
    acwi_raw = sekai.get("オルカン") or manual.get("オルカン") or get_previous_value(existing, "オルカン", "")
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