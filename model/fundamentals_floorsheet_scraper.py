"""
NEPSE Fundamentals (EPS, P/E, P/B, Book Value, Dividends) & Floorsheet Broker
Concentration / Smart-Money Scraper (Step 5).

Uses only standard library + BeautifulSoup + pandas (zero new dependencies).
Designed to detect broker cornering, wash-trade self-matching, and fundamental
valuation stretch alongside technical chart signals.
"""
from __future__ import annotations

import logging
import re
import urllib.request
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


def _now_npt_date() -> str:
    try:
        from model.ingestion import NepseMarketCalendar
        return NepseMarketCalendar().get_effective_trading_date()
    except Exception:
        npt_tz = timezone(timedelta(hours=5, minutes=45))
        return datetime.now(npt_tz).strftime("%Y-%m-%d")


def _parse_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("%", "")
    # Extract first signed float (handles strings like "24.50 (FY 81/82)")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def parse_merolagani_fundamentals_html(symbol: str, html: str, updated_date: Optional[str] = None) -> Dict[str, Any]:
    """
    Parses key fundamental ratios from MeroLagani CompanyDetail HTML.
    Returns a normalized dict ready for `DatabaseManager.upsert_fundamentals`.
    """
    soup = BeautifulSoup(html, "html.parser")
    kv: Dict[str, str] = {}

    for row in soup.find_all("tr"):
        th = row.find("th")
        td = row.find("td")
        if th and td:
            k = re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower()
            v = re.sub(r"\s+", " ", td.get_text(" ", strip=True))
            kv[k] = v

    def _find(*needles: str) -> Optional[float]:
        for k, v in kv.items():
            if any(n in k for n in needles):
                parsed = _parse_float(v)
                if parsed is not None:
                    return parsed
        return None

    sector = None
    for k, v in kv.items():
        if "sector" in k:
            sector = v.strip()
            break

    return {
        "symbol": symbol.upper().strip(),
        "updated_date": updated_date or _now_npt_date(),
        "eps": _find("eps"),
        "pe_ratio": _find("p/e", "pe ratio"),
        "pb_ratio": _find("pbv", "p/b", "price to book"),
        "book_value": _find("book value"),
        "market_cap": _find("market capitalization", "market cap"),
        "paid_up_capital": _find("paid up capital", "shares outstanding"),
        "dividend_pct": _find("cash dividend", "dividend"),
        "bonus_pct": _find("bonus"),
        "roe": _find("roe", "return on equity"),
        "sector": sector,
        "source": "MeroLagani",
    }


def parse_floorsheet_html(html: str) -> pd.DataFrame:
    """
    Parses raw floorsheet rows (symbol, buyer_broker, seller_broker, qty, rate, amount)
    from MeroLagani or ShareSansar HTML tables.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []

    for table in soup.find_all("table"):
        headers = [re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower() for th in table.find_all("th")]
        if not headers:
            continue
        if not (any("buyer" in h for h in headers) and any("seller" in h for h in headers)):
            continue

        def _col_idx(*needles: str) -> Optional[int]:
            for idx, h in enumerate(headers):
                if any(n in h for n in needles):
                    return idx
            return None

        sym_i = _col_idx("symbol", "stock")
        buy_i = _col_idx("buyer")
        sell_i = _col_idx("seller")
        qty_i = _col_idx("quantity", "qty")
        amt_i = _col_idx("amount")

        if None in (sym_i, buy_i, sell_i, qty_i):
            continue

        for tr in table.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) <= max(sym_i, buy_i, sell_i, qty_i):
                continue
            sym = tds[sym_i].upper().strip()
            buyer = tds[buy_i].strip()
            seller = tds[sell_i].strip()
            qty = _parse_float(tds[qty_i]) or 0.0
            amt = (_parse_float(tds[amt_i]) or 0.0) if (amt_i is not None and amt_i < len(tds)) else 0.0
            if sym and qty > 0:
                rows.append(
                    {
                        "symbol": sym,
                        "buyer_broker": buyer,
                        "seller_broker": seller,
                        "quantity": qty,
                        "amount": amt,
                    }
                )
        if rows:
            break

    return pd.DataFrame(rows)


def aggregate_floorsheet_df(df: pd.DataFrame, trade_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Aggregates raw floorsheet trades into per-ticker broker concentration,
    wash-trade self-matching flags, and a 0.0-1.0 manipulation risk score.
    """
    if df is None or df.empty:
        return []

    date_str = trade_date or _now_npt_date()
    summaries: List[Dict[str, Any]] = []

    for sym, grp in df.groupby("symbol", sort=False):
        total_trades = int(len(grp))
        total_qty = float(grp["quantity"].sum())
        total_amt = float(grp["amount"].sum()) if "amount" in grp.columns else 0.0
        if total_qty <= 0:
            continue

        buy_by_broker = grp.groupby("buyer_broker")["quantity"].sum().sort_values(ascending=False)
        sell_by_broker = grp.groupby("seller_broker")["quantity"].sum().sort_values(ascending=False)

        top_buyer = str(buy_by_broker.index[0])
        top_buyer_qty = float(buy_by_broker.iloc[0])
        top_buyer_pct = round((top_buyer_qty / total_qty) * 100.0, 2)
        top3_buyer_pct = round((float(buy_by_broker.head(3).sum()) / total_qty) * 100.0, 2)

        top_seller = str(sell_by_broker.index[0])
        top_seller_qty = float(sell_by_broker.iloc[0])
        top_seller_pct = round((top_seller_qty / total_qty) * 100.0, 2)
        top3_seller_pct = round((float(sell_by_broker.head(3).sum()) / total_qty) * 100.0, 2)

        # Wash-trade heuristic: same broker dominates both buy and sell sides on same ticker
        same_broker_matching = (
            top_buyer == top_seller
            and top_buyer_pct >= 20.0
            and top_seller_pct >= 20.0
        )
        # Also detect direct self-matched rows (buyer_broker == seller_broker)
        self_match_qty = float(grp.loc[grp["buyer_broker"] == grp["seller_broker"], "quantity"].sum())
        self_match_pct = (self_match_qty / total_qty) * 100.0
        wash_flag = 1 if (same_broker_matching or self_match_pct >= 15.0) else 0

        # Net smart-money accumulation: positive when top-3 buyers are more concentrated than top-3 sellers
        net_smart_ratio = round((top3_buyer_pct - top3_seller_pct) / 100.0, 4)

        # Manipulation risk score (0.0 to 1.0):
        # High single-broker cornering (>35%), wash matching, or extreme top-3 concentration (>70%)
        risk = 0.0
        if max(top_buyer_pct, top_seller_pct) >= 35.0:
            risk += 0.35
        elif max(top_buyer_pct, top_seller_pct) >= 25.0:
            risk += 0.18
        if max(top3_buyer_pct, top3_seller_pct) >= 70.0:
            risk += 0.25
        if wash_flag:
            risk += 0.40
        risk = round(min(1.0, risk), 4)

        summaries.append(
            {
                "symbol": str(sym).upper().strip(),
                "date": date_str,
                "total_trades": total_trades,
                "total_qty": round(total_qty, 2),
                "total_amount": round(total_amt, 2),
                "top_buyer_broker": top_buyer,
                "top_buyer_qty": round(top_buyer_qty, 2),
                "top_buyer_share_pct": top_buyer_pct,
                "top_seller_broker": top_seller,
                "top_seller_qty": round(top_seller_qty, 2),
                "top_seller_share_pct": top_seller_pct,
                "top3_buyer_concentration_pct": top3_buyer_pct,
                "top3_seller_concentration_pct": top3_seller_pct,
                "net_smart_money_ratio": net_smart_ratio,
                "wash_trade_flag": wash_flag,
                "manipulation_risk_score": risk,
            }
        )

    return summaries


class NepseFundamentalsScraper:
    """Scrapes per-ticker fundamental ratios (EPS, P/E, P/B, ROE, Dividends)."""

    def __init__(self, db_manager=None, timeout: int = 12):
        self.db = db_manager
        self.timeout = timeout

    def fetch_symbol_fundamentals(self, symbol: str) -> Optional[Dict[str, Any]]:
        sym = symbol.upper().strip()
        url = f"https://merolagani.com/CompanyDetail.aspx?symbol={sym}"
        try:
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    return None
                html = resp.read().decode("utf-8", errors="ignore")
            record = parse_merolagani_fundamentals_html(sym, html)
            if self.db is not None and any(
                record.get(k) is not None for k in ("eps", "pe_ratio", "pb_ratio", "book_value")
            ):
                self.db.upsert_fundamentals([record])
            return record
        except Exception as e:
            logger.warning("Fundamentals scrape failed for %s: %s", sym, e)
            return None


class NepseFloorsheetScraper:
    """Scrapes NEPSE floorsheet and computes broker concentration & manipulation metrics."""

    ENDPOINTS = [
        "https://merolagani.com/Floorsheet.aspx",
        "https://www.sharesansar.com/floorsheet",
    ]

    def __init__(self, db_manager=None, timeout: int = 15):
        self.db = db_manager
        self.timeout = timeout

    def scrape_and_save_floorsheet(self) -> Tuple[int, str]:
        for url in self.ENDPOINTS:
            try:
                req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if resp.status != 200:
                        continue
                    html = resp.read().decode("utf-8", errors="ignore")
                raw_df = parse_floorsheet_html(html)
                if raw_df.empty:
                    continue
                summaries = aggregate_floorsheet_df(raw_df)
                if summaries and self.db is not None:
                    self.db.upsert_floorsheet_summary(summaries)
                return len(summaries), f"Saved floorsheet broker metrics for {len(summaries)} tickers."
            except Exception as e:
                logger.warning("Floorsheet scrape failed on %s: %s", url, e)
        return 0, "Floorsheet portals unavailable or market closed."
