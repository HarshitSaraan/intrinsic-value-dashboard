from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import threading
import time
from datetime import datetime
from typing import Any

import pandas as pd
import yfinance as yf

from backend.services.financials_db import get_cached_financials, save_cached_financials

CACHE_TTL_SECONDS = 3 * 86400  # 3 days
_refresh_lock = threading.Lock()
_refreshing_symbols: set[str] = set()


_REVENUE_CANDIDATES = (
    "Total Revenue",
    "Operating Revenue",
    "TotalRevenue",
    "OperatingRevenue",
)

_EARNINGS_CANDIDATES = (
    "Net Income",
    "Net Income Common Stockholders",
    "Net Income Continuous Operations",
    "Net Income From Continuing Operation Net Minority Interest",
    "NetIncome",
)

_EBITDA_CANDIDATES = (
    "EBITDA",
    "Normalized EBITDA",
    "NormalizedEBITDA",
)


def _safe_float(val: Any) -> float | None:
    """Convert a pandas/numpy scalar to finite float, or None if missing/NaN."""
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _extract_row_value(df: pd.DataFrame, col: Any, candidates: tuple[str, ...]) -> float | None:
    """Return the first non-null numeric value matching any candidate row name."""
    for name in candidates:
        if name in df.index:
            val = _safe_float(df.loc[name, col])
            if val is not None:
                return val
    return None


def _indian_fy_labels(dt: datetime) -> tuple[str, str, int, int]:
    """Return (quarterLabel, annualLabel, fy_year_short, quarter_num) for Indian FY (Apr-Mar)."""
    month = dt.month
    if month >= 4:
        fy_full = dt.year + 1
        q_num = ((month - 4) // 3) + 1
    else:
        fy_full = dt.year
        q_num = 4
    fy_short = fy_full % 100
    return f"Q{q_num} FY{fy_short:02d}", f"FY{fy_short:02d}", fy_full, q_num


def _calc_yoy(curr: float | None, prev: float | None) -> float | None:
    """Calculate YoY percentage change, guarding against zero or missing values."""
    if curr is None or prev is None or prev == 0:
        return None
    return ((curr - prev) / abs(prev)) * 100.0


def _build_series(df: pd.DataFrame | None, is_quarterly: bool) -> list[dict[str, Any]]:
    """Transform a yfinance income statement DataFrame into chronological period records."""
    if df is None or df.empty:
        return []

    parsed: list[dict[str, Any]] = []
    for col in df.columns:
        try:
            dt = pd.to_datetime(col).to_pydatetime()
        except Exception:
            continue

        revenue = _extract_row_value(df, col, _REVENUE_CANDIDATES)
        earnings = _extract_row_value(df, col, _EARNINGS_CANDIDATES)
        if revenue is None and earnings is None:
            continue

        ebitda = _extract_row_value(df, col, _EBITDA_CANDIDATES)
        q_label, a_label, fy_full, q_num = _indian_fy_labels(dt)

        profit_margin: float | None = None
        if revenue is not None and revenue != 0 and earnings is not None:
            profit_margin = (earnings / revenue) * 100.0

        parsed.append({
            "_dt": dt,
            "_fy": fy_full,
            "_q": q_num,
            "date": dt.strftime("%Y-%m-%d"),
            "quarterLabel": q_label,
            "annualLabel": a_label,
            "revenue": revenue,
            "earnings": earnings,
            "ebitda": ebitda,
            "profitMargin": profit_margin,
            "revenueYoY": None,
            "earningsYoY": None,
        })

    parsed.sort(key=lambda item: item["_dt"])

    if is_quarterly:
        by_fy_q = {(item["_fy"], item["_q"]): item for item in parsed}
        for item in parsed:
            prev = by_fy_q.get((item["_fy"] - 1, item["_q"]))
            if prev is not None:
                item["revenueYoY"] = _calc_yoy(item["revenue"], prev["revenue"])
                item["earningsYoY"] = _calc_yoy(item["earnings"], prev["earnings"])
    else:
        for idx in range(1, len(parsed)):
            prev = parsed[idx - 1]
            curr = parsed[idx]
            if curr["_fy"] - prev["_fy"] == 1:
                curr["revenueYoY"] = _calc_yoy(curr["revenue"], prev["revenue"])
                curr["earningsYoY"] = _calc_yoy(curr["earnings"], prev["earnings"])

    for item in parsed:
        item.pop("_dt", None)
        item.pop("_fy", None)
        item.pop("_q", None)

    return parsed


def fetch_stock_financials(symbol: str) -> dict[str, Any]:
    """Fetch quarterly and annual financials in parallel from yfinance for an NSE/BSE symbol."""
    clean_symbol = symbol.strip().upper()
    candidates = [clean_symbol] if clean_symbol.endswith((".NS", ".BO")) else [f"{clean_symbol}.NS", f"{clean_symbol}.BO"]

    quarterly: list[dict[str, Any]] = []
    annual: list[dict[str, Any]] = []

    for ticker_symbol in candidates:
        try:
            ticker = yf.Ticker(ticker_symbol)
            with ThreadPoolExecutor(max_workers=2) as pool:
                q_future = pool.submit(lambda: ticker.quarterly_income_stmt)
                a_future = pool.submit(lambda: ticker.income_stmt)
                q_df = q_future.result()
                a_df = a_future.result()
            quarterly = _build_series(q_df, is_quarterly=True)
            annual = _build_series(a_df, is_quarterly=False)
            if quarterly or annual:
                break
        except Exception:
            continue

    result: dict[str, Any] = {
        "symbol": clean_symbol,
        "quarterly": quarterly,
        "annual": annual,
    }
    if not quarterly and not annual:
        result["error"] = True
        result["message"] = f"No financial data found on Yahoo Finance for {clean_symbol}"
    return result


def refresh_stock_financials(symbol: str) -> dict[str, Any]:
    """Fetch fresh financials from yfinance and persist to SQLite cache (deduplicated)."""
    clean_symbol = symbol.strip().upper()
    with _refresh_lock:
        if clean_symbol in _refreshing_symbols:
            return {"symbol": clean_symbol, "skipped": True}
        _refreshing_symbols.add(clean_symbol)

    try:
        data = fetch_stock_financials(clean_symbol)
        if not data.get("error"):
            save_cached_financials(clean_symbol, data)
        return data
    finally:
        with _refresh_lock:
            _refreshing_symbols.discard(clean_symbol)


def get_financials_with_cache(
    symbol: str,
    background_tasks: Any = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """Return cached financials immediately; refresh in background if older than TTL."""
    clean_symbol = symbol.strip().upper()
    cached = get_cached_financials(clean_symbol)
    if cached is not None:
        data, updated_at = cached
        if (time.time() - updated_at) >= ttl_seconds:
            if background_tasks is not None:
                background_tasks.add_task(refresh_stock_financials, clean_symbol)
            else:
                threading.Thread(
                    target=refresh_stock_financials,
                    args=(clean_symbol,),
                    daemon=True,
                ).start()
        return data

    data = fetch_stock_financials(clean_symbol)
    if not data.get("error"):
        save_cached_financials(clean_symbol, data)
    return data
