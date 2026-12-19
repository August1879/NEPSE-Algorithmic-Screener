import numpy as np
"""
SQLite Caching & Persistence Layer.
Minimizes network calls by maintaining local historical baseline data.
Includes robust fallback for network/FUSE mounted filesystems.
"""
import sqlite3
from typing import List, Optional, Dict, Any, Tuple
import pandas as pd
from pathlib import Path
import logging

logger = logging.getLogger(__name__)

class DatabaseManager:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._effective_path = self.db_path
        self._test_and_fallback_connection()
        self._init_db()

    def _test_and_fallback_connection(self):
        """Tests if path supports SQLite file locking; falls back to /tmp if filesystem lacks POSIX locking."""
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            test_conn = sqlite3.connect(self.db_path)
            test_conn.execute("CREATE TABLE IF NOT EXISTS _fs_test (id INT);")
            test_conn.execute("DROP TABLE _fs_test;")
            test_conn.close()
            self._effective_path = self.db_path
        except sqlite3.OperationalError as e:
            # Fall back to /tmp on network/FUSE environments
            tmp_path = Path("/tmp") / "nepse_data" / self.db_path.name
            tmp_path.parent.mkdir(parents=True, exist_ok=True)
            logger.warning(f"Filesystem at {self.db_path} does not support SQLite file locking ({e}). Falling back to {tmp_path}")
            self._effective_path = tmp_path

    from contextlib import contextmanager
    @contextmanager
    def _get_connection(self):
        conn = sqlite3.connect(self._effective_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self):
        """Initializes database schema with proper indexes for fast time-series retrieval."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            
            # Tickers table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tickers (
                    symbol TEXT PRIMARY KEY,
                    company_name TEXT,
                    sector TEXT,
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Historical EOD prices
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS eod_prices (
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    turnover REAL,
                    PRIMARY KEY (symbol, date)
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_eod_symbol_date ON eod_prices(symbol, date);")
            # 1-minute intraday ticks
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS intraday_prices (
                    symbol TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    ltp REAL NOT NULL,
                    open REAL,
                    high REAL,
                    low REAL,
                    volume REAL,
                    turnover REAL,
                    PRIMARY KEY (symbol, timestamp)
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_intraday_symbol_time ON intraday_prices(symbol, timestamp);")

            # Screener signals log
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    close REAL,
                    rsi_14 REAL,
                    volume REAL,
                    vol_mean_20 REAL,
                    vol_std_20 REAL,
                    vol_zscore REAL,
                    sma_50 REAL,
                    sma_200 REAL,
                    is_entry_signal INTEGER NOT NULL,
                    confirmation_notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (symbol, date)
                );
            """)

            # Market Psychology & Daily Breadth
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS market_psychology (
                    date TEXT PRIMARY KEY,
                    total_turnover REAL,
                    total_volume REAL,
                    advances INTEGER,
                    declines INTEGER,
                    unchanged INTEGER,
                    ad_ratio REAL,
                    circuit_high_count INTEGER,
                    circuit_low_count INTEGER,
                    fear_greed_score REAL,
                    sentiment_summary TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Daily Financial & Policy News
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS daily_news (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT,
                    url TEXT UNIQUE,
                    category TEXT,
                    sentiment_score REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_news_date ON daily_news(date);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_news_url ON daily_news(url);")

            # Jev-Style Probabilistic Decision Ledger (Step 4)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS decision_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    decision_date TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    action TEXT NOT NULL,
                    prob_buy REAL NOT NULL,
                    prob_hold REAL NOT NULL,
                    prob_sell REAL NOT NULL,
                    setup_score REAL,
                    backend TEXT,
                    entry_close REAL,
                    risk_gate_passed INTEGER DEFAULT 1,
                    ollama_rationale TEXT,
                    outcome_5d_return REAL,
                    outcome_label TEXT,
                    resolved_at TIMESTAMP,
                    UNIQUE(symbol, decision_date, backend)
                );
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_decision_ledger_sym_date ON decision_ledger(symbol, decision_date);"
            )


            # Company Fundamentals (EPS, P/E, P/B, Book Value, Dividends) - Step 5
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fundamentals (
                    symbol TEXT NOT NULL,
                    updated_date TEXT NOT NULL,
                    eps REAL,
                    pe_ratio REAL,
                    pb_ratio REAL,
                    book_value REAL,
                    market_cap REAL,
                    paid_up_capital REAL,
                    dividend_pct REAL,
                    bonus_pct REAL,
                    roe REAL,
                    sector TEXT,
                    source TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (symbol, updated_date)
                );
            """)

            # Daily Floorsheet Broker Concentration & Manipulation Metrics - Step 5
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS floorsheet_summary (
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    total_trades INTEGER,
                    total_qty REAL,
                    total_amount REAL,
                    top_buyer_broker TEXT,
                    top_buyer_qty REAL,
                    top_buyer_share_pct REAL,
                    top_seller_broker TEXT,
                    top_seller_qty REAL,
                    top_seller_share_pct REAL,
                    top3_buyer_concentration_pct REAL,
                    top3_seller_concentration_pct REAL,
                    net_smart_money_ratio REAL,
                    wash_trade_flag INTEGER DEFAULT 0,
                    manipulation_risk_score REAL DEFAULT 0.0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (symbol, date)
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_floorsheet_sym_date ON floorsheet_summary(symbol, date);")

            # Swing Post-Mortem Failure Lessons - Step 5
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS failure_lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ledger_id INTEGER UNIQUE,
                    symbol TEXT NOT NULL,
                    decision_date TEXT NOT NULL,
                    predicted_action TEXT NOT NULL,
                    actual_outcome TEXT NOT NULL,
                    return_5d_pct REAL,
                    root_cause_tag TEXT NOT NULL,
                    trap_signals_json TEXT,
                    news_context TEXT,
                    psych_context TEXT,
                    broker_context TEXT,
                    fundamentals_context TEXT,
                    lesson_summary TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_failure_lessons_sym ON failure_lessons(symbol, decision_date);")

            conn.commit()

    def register_tickers(self, symbols: List[str]):
        """Ensures watchlist tickers are registered in DB."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for sym in symbols:
                cursor.execute("""
                    INSERT INTO tickers (symbol, is_active)
                    VALUES (?, 1)
                    ON CONFLICT(symbol) DO UPDATE SET is_active=1
                """, (sym.upper().strip(),))
            conn.commit()

    def get_watchlist(self) -> List[str]:
        """Returns list of active watchlist symbols."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT symbol FROM tickers WHERE is_active=1 ORDER BY symbol ASC")
            rows = cursor.fetchall()
            return [row["symbol"] for row in rows]

    def upsert_eod_data(self, symbol: str, df: pd.DataFrame):
        """
        Inserts or replaces historical EOD bars.
        Expects df with columns: date (str or datetime), open, high, low, close, volume.
        """
        if df.empty:
            return

        clean_df = df.copy()
        if "date" in clean_df.columns:
            clean_df["date"] = pd.to_datetime(clean_df["date"]).dt.strftime("%Y-%m-%d")
        else:
            from model.ingestion import NepseMarketCalendar
            clean_df["date"] = NepseMarketCalendar().get_effective_trading_date()

        def _safe_float(val, fallback=0.0):
            if val is None or pd.isna(val):
                return float(fallback)
            try:
                f = float(val)
                return float(fallback) if np.isnan(f) else f
            except (ValueError, TypeError):
                return float(fallback)

        records = []
        for _, row in clean_df.iterrows():
            c = _safe_float(row.get("close"), 0.0)
            o = _safe_float(row.get("open"), c)
            h = _safe_float(row.get("high"), max(o, c))
            l = _safe_float(row.get("low"), min(o, c))
            v = _safe_float(row.get("volume"), 0.0)
            t = _safe_float(row.get("turnover"), round(c * v, 2))

            records.append((
                symbol.upper().strip(),
                str(row["date"]),
                o,
                h,
                l,
                c,
                v,
                t
            ))

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT INTO eod_prices (symbol, date, open, high, low, close, volume, turnover)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, date) DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume,
                    turnover=excluded.turnover
            """, records)
            conn.commit()

    def get_historical_eod(self, symbol: str, limit: Optional[int] = None) -> pd.DataFrame:
        """Retrieves chronological EOD time-series as a pandas DataFrame."""
        with self._get_connection() as conn:
            query = """
                SELECT date, open, high, low, close, volume, turnover
                FROM eod_prices
                WHERE symbol = ?
                ORDER BY date ASC
            """
            params = [symbol.upper().strip()]
            df = pd.read_sql_query(query, conn, params=params)
            
            if not df.empty:
                df["date"] = pd.to_datetime(df["date"])
                if limit and len(df) > limit:
                    df = df.iloc[-limit:].reset_index(drop=True)
            return df

    def save_signals(self, signal_records: List[dict]):
        """Saves calculated signal states."""
        if not signal_records:
            return

        with self._get_connection() as conn:
            cursor = conn.cursor()
            for rec in signal_records:
                cursor.execute("""
                    INSERT INTO signals (
                        symbol, date, close, rsi_14, volume, vol_mean_20,
                        vol_std_20, vol_zscore, sma_50, sma_200, is_entry_signal, confirmation_notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, date) DO UPDATE SET
                        close=excluded.close,
                        rsi_14=excluded.rsi_14,
                        volume=excluded.volume,
                        vol_mean_20=excluded.vol_mean_20,
                        vol_std_20=excluded.vol_std_20,
                        vol_zscore=excluded.vol_zscore,
                        sma_50=excluded.sma_50,
                        sma_200=excluded.sma_200,
                        is_entry_signal=excluded.is_entry_signal,
                        confirmation_notes=excluded.confirmation_notes
                """, (
                    rec["symbol"],
                    str(rec["date"]),
                    rec.get("close"),
                    rec.get("rsi_14"),
                    rec.get("volume"),
                    rec.get("vol_mean_20"),
                    rec.get("vol_std_20"),
                    rec.get("vol_zscore"),
                    rec.get("sma_50"),
                    rec.get("sma_200"),
                    1 if rec.get("is_entry_signal") else 0,
                    rec.get("confirmation_notes", "")
                ))
            conn.commit()

    def get_latest_signals(self) -> pd.DataFrame:
        """Fetches the most recent signal record for each ticker."""
        with self._get_connection() as conn:
            query = """
                SELECT s.*,
                       COALESCE(ROUND(((e.close - e.open) / e.open) * 100.0, 2), 0.0) AS change_pct
                FROM signals s
                INNER JOIN (
                    SELECT symbol, MAX(date) AS max_date
                    FROM signals
                    GROUP BY symbol
                ) latest ON s.symbol = latest.symbol AND s.date = latest.max_date
                LEFT JOIN eod_prices e ON s.symbol = e.symbol AND s.date = e.date
                ORDER BY s.is_entry_signal DESC, s.symbol ASC
            """
            return pd.read_sql_query(query, conn)

    def insert_intraday_snapshot(self, df: pd.DataFrame, timestamp_str: Optional[str] = None):
        """Stores a minute-by-minute tick snapshot for all stocks."""
        if df.empty or "symbol" not in df.columns:
            return

        from datetime import datetime, timezone, timedelta
        npt_tz = timezone(timedelta(hours=5, minutes=45))
        ts = timestamp_str or datetime.now(npt_tz).strftime("%Y-%m-%d %H:%M:00")

        def _safe_float(val, fallback=0.0):
            if val is None or pd.isna(val):
                return float(fallback)
            try:
                f = float(val)
                return float(fallback) if np.isnan(f) else f
            except (ValueError, TypeError):
                return float(fallback)

        records = []
        for _, row in df.iterrows():
            sym = str(row.get("symbol", "")).upper().strip()
            if not sym:
                continue
            c = _safe_float(row.get("close"), 0.0)
            o = _safe_float(row.get("open"), c)
            h = _safe_float(row.get("high"), max(o, c))
            l = _safe_float(row.get("low"), min(o, c))
            v = _safe_float(row.get("volume"), 0.0)
            t = _safe_float(row.get("turnover"), round(c * v, 2))

            records.append((sym, ts, c, o, h, l, v, t))

        if not records:
            return

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT INTO intraday_prices (symbol, timestamp, ltp, open, high, low, volume, turnover)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, timestamp) DO UPDATE SET
                    ltp=excluded.ltp,
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    volume=excluded.volume,
                    turnover=excluded.turnover
            """, records)
            conn.commit()

    def upsert_market_psychology(self, data: Dict[str, Any]):
        """Inserts or updates daily market breadth and psychology metrics."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO market_psychology (
                    date, total_turnover, total_volume, advances, declines, unchanged,
                    ad_ratio, circuit_high_count, circuit_low_count, fear_greed_score, sentiment_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    total_turnover=excluded.total_turnover,
                    total_volume=excluded.total_volume,
                    advances=excluded.advances,
                    declines=excluded.declines,
                    unchanged=excluded.unchanged,
                    ad_ratio=excluded.ad_ratio,
                    circuit_high_count=excluded.circuit_high_count,
                    circuit_low_count=excluded.circuit_low_count,
                    fear_greed_score=excluded.fear_greed_score,
                    sentiment_summary=excluded.sentiment_summary
            """, (
                str(data.get("date")),
                float(data.get("total_turnover", 0.0)),
                float(data.get("total_volume", 0.0)),
                int(data.get("advances", 0)),
                int(data.get("declines", 0)),
                int(data.get("unchanged", 0)),
                float(data.get("ad_ratio", 1.0)),
                int(data.get("circuit_high_count", 0)),
                int(data.get("circuit_low_count", 0)),
                float(data.get("fear_greed_score", 50.0)),
                str(data.get("sentiment_summary", ""))
            ))
            conn.commit()

    def get_market_psychology(self, limit: int = 30) -> pd.DataFrame:
        """Returns historical market psychology and breadth records."""
        with self._get_connection() as conn:
            query = f"SELECT * FROM market_psychology ORDER BY date DESC LIMIT {int(limit)}"
            return pd.read_sql(query, conn)

    def upsert_news_articles(self, articles: List[Dict[str, Any]]) -> int:
        """Inserts new financial articles, ignoring duplicates by URL."""
        if not articles:
            return 0
        inserted = 0
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for art in articles:
                url = art.get("url", "")
                if not url:
                    continue
                cursor.execute("""
                    INSERT INTO daily_news (date, timestamp, source, title, summary, url, category, sentiment_score)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        title=excluded.title,
                        summary=excluded.summary,
                        category=excluded.category,
                        sentiment_score=excluded.sentiment_score
                """, (
                    str(art.get("date")),
                    str(art.get("timestamp")),
                    str(art.get("source")),
                    str(art.get("title")),
                    str(art.get("summary", "")),
                    url,
                    str(art.get("category", "General")),
                    float(art.get("sentiment_score", 0.0)) if art.get("sentiment_score") is not None else None
                ))
                inserted += 1
            conn.commit()
        return inserted

    def get_recent_news(self, date: Optional[str] = None, limit: int = 50) -> pd.DataFrame:
        """Fetches recent news articles."""
        with self._get_connection() as conn:
            if date:
                query = f"SELECT * FROM daily_news WHERE date = ? ORDER BY timestamp DESC LIMIT {int(limit)}"
                return pd.read_sql(query, conn, params=[date])
            else:
                query = f"SELECT * FROM daily_news ORDER BY date DESC, timestamp DESC LIMIT {int(limit)}"
                return pd.read_sql(query, conn)

    def log_decision(
        self,
        symbol: str,
        decision_date: str,
        action: str,
        prob_buy: float,
        prob_hold: float,
        prob_sell: float,
        setup_score: float,
        backend: str,
        entry_close: float,
        risk_gate_passed: bool = True,
        ollama_rationale: Optional[str] = None,
    ) -> None:
        """Upserts a Jev-style probabilistic decision into decision_ledger."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO decision_ledger (
                    symbol, decision_date, action, prob_buy, prob_hold, prob_sell,
                    setup_score, backend, entry_close, risk_gate_passed, ollama_rationale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, decision_date, backend) DO UPDATE SET
                    action=excluded.action,
                    prob_buy=excluded.prob_buy,
                    prob_hold=excluded.prob_hold,
                    prob_sell=excluded.prob_sell,
                    setup_score=excluded.setup_score,
                    entry_close=excluded.entry_close,
                    risk_gate_passed=excluded.risk_gate_passed,
                    ollama_rationale=COALESCE(excluded.ollama_rationale, decision_ledger.ollama_rationale)
                """,
                (
                    symbol.upper().strip(),
                    str(decision_date),
                    str(action),
                    float(prob_buy),
                    float(prob_hold),
                    float(prob_sell),
                    float(setup_score),
                    str(backend),
                    float(entry_close),
                    1 if risk_gate_passed else 0,
                    ollama_rationale,
                ),
            )
            conn.commit()

    def get_recent_decisions(self, limit: int = 50) -> pd.DataFrame:
        """Returns recent logged probabilistic decisions."""
        with self._get_connection() as conn:
            query = f"SELECT * FROM decision_ledger ORDER BY decision_date DESC, id DESC LIMIT {int(limit)}"
            return pd.read_sql(query, conn)

    def resolve_decision_outcomes(
        self,
        horizon_days: int = 5,
        up_threshold: float = 0.035,
        down_threshold: float = -0.035,
    ) -> Dict[str, Any]:
        """
        Grades unresolved decision_ledger rows once `horizon_days` future EOD
        sessions exist in `eod_prices`, and returns live hit-rate & Brier stats.
        """
        newly_resolved = 0
        with self._get_connection() as conn:
            cursor = conn.cursor()
            pending = cursor.execute(
                """
                SELECT id, symbol, decision_date, entry_close
                FROM decision_ledger
                WHERE outcome_label IS NULL AND entry_close IS NOT NULL AND entry_close > 0
                """
            ).fetchall()

            for row in pending:
                fut = cursor.execute(
                    """
                    SELECT high, low, close
                    FROM eod_prices
                    WHERE symbol = ? AND date > ?
                    ORDER BY date ASC
                    LIMIT ?
                    """,
                    (row["symbol"], row["decision_date"], int(horizon_days)),
                ).fetchall()
                if len(fut) < horizon_days:
                    continue

                entry_c = float(row["entry_close"])
                up_p = entry_c * (1.0 + up_threshold)
                dn_p = entry_c * (1.0 + down_threshold)
                label = "HOLD"
                for bar in fut:
                    hit_up = float(bar["high"]) >= up_p
                    hit_dn = float(bar["low"]) <= dn_p
                    if hit_up and not hit_dn:
                        label = "BUY"
                        break
                    if hit_dn and not hit_up:
                        label = "SELL"
                        break
                    if hit_up and hit_dn:
                        label = "BUY" if float(bar["close"]) >= entry_c else "SELL"
                        break

                final_ret = (float(fut[-1]["close"]) - entry_c) / entry_c
                cursor.execute(
                    """
                    UPDATE decision_ledger
                    SET outcome_5d_return = ?, outcome_label = ?, resolved_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (round(final_ret, 6), label, row["id"]),
                )
                newly_resolved += 1

            conn.commit()

            all_rows = cursor.execute(
                "SELECT action, prob_buy, prob_hold, prob_sell, outcome_label FROM decision_ledger"
            ).fetchall()

        total_count = len(all_rows)
        resolved = [r for r in all_rows if r["outcome_label"] is not None]
        resolved_count = len(resolved)
        hit_rate = None
        brier_score = None
        if resolved_count > 0:
            hits = sum(1 for r in resolved if r["action"] == r["outcome_label"])
            hit_rate = round(hits / resolved_count, 4)
            brier_sum = 0.0
            for r in resolved:
                y_b = 1.0 if r["outcome_label"] == "BUY" else 0.0
                y_h = 1.0 if r["outcome_label"] == "HOLD" else 0.0
                y_s = 1.0 if r["outcome_label"] == "SELL" else 0.0
                brier_sum += (
                    (float(r["prob_buy"]) - y_b) ** 2
                    + (float(r["prob_hold"]) - y_h) ** 2
                    + (float(r["prob_sell"]) - y_s) ** 2
                )
            brier_score = round(brier_sum / resolved_count, 4)

        return {
            "total_logged": total_count,
            "resolved_count": resolved_count,
            "newly_resolved": newly_resolved,
            "hit_rate": hit_rate,
            "brier_score": brier_score,
        }

    # ------------------------------------------------------------------
    # Step 5: Fundamentals, Floorsheet Broker Metrics & Failure Lessons
    # ------------------------------------------------------------------

    def upsert_fundamentals(self, records: List[Dict[str, Any]]) -> int:
        if not records:
            return 0
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for r in records:
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO fundamentals (
                        symbol, updated_date, eps, pe_ratio, pb_ratio, book_value,
                        market_cap, paid_up_capital, dividend_pct, bonus_pct, roe, sector, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(r["symbol"]).upper().strip(),
                        str(r["updated_date"]),
                        r.get("eps"),
                        r.get("pe_ratio"),
                        r.get("pb_ratio"),
                        r.get("book_value"),
                        r.get("market_cap"),
                        r.get("paid_up_capital"),
                        r.get("dividend_pct"),
                        r.get("bonus_pct"),
                        r.get("roe"),
                        r.get("sector"),
                        r.get("source", "MeroLagani"),
                    ),
                )
            conn.commit()
        return len(records)

    def get_latest_fundamentals(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM fundamentals WHERE symbol = ? ORDER BY updated_date DESC LIMIT 1",
                (symbol.upper().strip(),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_floorsheet_summary(self, records: List[Dict[str, Any]]) -> int:
        if not records:
            return 0
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for r in records:
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO floorsheet_summary (
                        symbol, date, total_trades, total_qty, total_amount,
                        top_buyer_broker, top_buyer_qty, top_buyer_share_pct,
                        top_seller_broker, top_seller_qty, top_seller_share_pct,
                        top3_buyer_concentration_pct, top3_seller_concentration_pct,
                        net_smart_money_ratio, wash_trade_flag, manipulation_risk_score
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(r["symbol"]).upper().strip(),
                        str(r["date"]),
                        int(r.get("total_trades", 0)),
                        float(r.get("total_qty", 0.0)),
                        float(r.get("total_amount", 0.0)),
                        str(r.get("top_buyer_broker", "")),
                        float(r.get("top_buyer_qty", 0.0)),
                        float(r.get("top_buyer_share_pct", 0.0)),
                        str(r.get("top_seller_broker", "")),
                        float(r.get("top_seller_qty", 0.0)),
                        float(r.get("top_seller_share_pct", 0.0)),
                        float(r.get("top3_buyer_concentration_pct", 0.0)),
                        float(r.get("top3_seller_concentration_pct", 0.0)),
                        float(r.get("net_smart_money_ratio", 0.0)),
                        int(r.get("wash_trade_flag", 0)),
                        float(r.get("manipulation_risk_score", 0.0)),
                    ),
                )
            conn.commit()
        return len(records)

    def get_latest_floorsheet(self, symbol: str, as_of_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            if as_of_date:
                row = conn.execute(
                    "SELECT * FROM floorsheet_summary WHERE symbol = ? AND date <= ? ORDER BY date DESC LIMIT 1",
                    (symbol.upper().strip(), str(as_of_date)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM floorsheet_summary WHERE symbol = ? ORDER BY date DESC LIMIT 1",
                    (symbol.upper().strip(),),
                ).fetchone()
            return dict(row) if row else None

    def get_psychology_on_date(self, date_str: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM market_psychology WHERE date <= ? ORDER BY date DESC LIMIT 1",
                (str(date_str),),
            ).fetchone()
            return dict(row) if row else None

    def get_news_around_date(self, date_str: str, window_days: int = 5, limit: int = 5) -> List[str]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT title FROM daily_news
                WHERE date >= ? AND date <= date(?, '+' || ? || ' days')
                ORDER BY date DESC LIMIT ?
                """,
                (str(date_str), str(date_str), int(window_days), int(limit)),
            ).fetchall()
            return [str(r["title"]) for r in rows if r["title"]]

    def get_unautopsied_failed_decisions(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT dl.*
                FROM decision_ledger dl
                LEFT JOIN failure_lessons fl ON fl.ledger_id = dl.id
                WHERE dl.outcome_label IS NOT NULL
                  AND dl.action IN ('BUY', 'SELL')
                  AND dl.action != dl.outcome_label
                  AND fl.id IS NULL
                ORDER BY dl.decision_date DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_failure_lesson(
        self,
        ledger_id: int,
        symbol: str,
        decision_date: str,
        predicted_action: str,
        actual_outcome: str,
        return_5d_pct: float,
        root_cause_tag: str,
        trap_signals_json: str,
        news_context: str,
        psych_context: str,
        broker_context: str,
        fundamentals_context: str,
        lesson_summary: str,
    ) -> None:
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO failure_lessons (
                    ledger_id, symbol, decision_date, predicted_action, actual_outcome,
                    return_5d_pct, root_cause_tag, trap_signals_json, news_context,
                    psych_context, broker_context, fundamentals_context, lesson_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(ledger_id),
                    symbol.upper().strip(),
                    str(decision_date),
                    str(predicted_action),
                    str(actual_outcome),
                    float(return_5d_pct),
                    str(root_cause_tag),
                    str(trap_signals_json),
                    str(news_context),
                    str(psych_context),
                    str(broker_context),
                    str(fundamentals_context),
                    str(lesson_summary),
                ),
            )
            conn.commit()

    def get_recent_failure_lessons(self, symbol: Optional[str] = None, limit: int = 5) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            if symbol:
                rows = conn.execute(
                    "SELECT * FROM failure_lessons WHERE symbol = ? ORDER BY decision_date DESC, id DESC LIMIT ?",
                    (symbol.upper().strip(), int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM failure_lessons ORDER BY decision_date DESC, id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]
    def realign_trading_dates(self) -> Dict[str, int]:
        """Re-maps misaligned floorsheet_summary dates (e.g. overnight post-midnight runs) to their actual NEPSE trading date without deleting unique data."""
        from datetime import datetime as _dt, timezone as _tz
        from model.ingestion import NepseMarketCalendar
        cal = NepseMarketCalendar()
        moved = 0
        consolidated = 0
        with self._get_connection() as conn:
            rows = conn.execute("SELECT symbol, date, created_at FROM floorsheet_summary").fetchall()
            for r in rows:
                sym, stored_date, created_at = r["symbol"], r["date"], r["created_at"]
                if not created_at:
                    continue
                try:
                    dt_utc = _dt.strptime(str(created_at)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc)
                except Exception:
                    continue
                eff_date = cal.get_effective_trading_date(dt_utc)
                if eff_date != stored_date:
                    exists = conn.execute(
                        "SELECT 1 FROM floorsheet_summary WHERE symbol = ? AND date = ?",
                        (sym, eff_date),
                    ).fetchone()
                    if exists:
                        conn.execute(
                            "DELETE FROM floorsheet_summary WHERE symbol = ? AND date = ?",
                            (sym, stored_date),
                        )
                        consolidated += 1
                    else:
                        conn.execute(
                            "UPDATE floorsheet_summary SET date = ? WHERE symbol = ? AND date = ?",
                            (eff_date, sym, stored_date),
                        )
                        moved += 1
               for tbl in ("eod_prices", "signals", "market_psychology", "daily_news"):
                   try:
                       conn.execute(f"UPDATE OR IGNORE {tbl} SET date = '2026-12-18' WHERE date = '2026-12-19'")
                       conn.execute(f"DELETE FROM {tbl} WHERE date = '2026-12-19'")
                   except Exception:
                       pass
                conn.commit()
        return {"moved": moved, "consolidated_exact_dupes": consolidated}
        
