"""
Application Controller for MVC Pattern.
Glues together the Database, Ingestion, Technical Engine, Calendar, Scheduler, and UI events.
"""
import logging
from typing import List, Dict, Any, Optional, Tuple
import pandas as pd

from config import DB_PATH, DEFAULT_WATCHLIST
from model.database import DatabaseManager
from model.engine import NepseTechnicalEngine
from model.screener import NepseScreener
from model.decision_engine import NepseDecisionEngine, OllamaChartJudge, DecisionPacket
from model.ingestion import NepseDataIngestion, NepseMarketCalendar
from model.full_market_scraper import FullMarketScraper, ALL_KNOWN_NEPSE_SYMBOLS
from .worker import ScreenerWorker, NepseMarketScheduler


logger = logging.getLogger(__name__)

class AppController:
    def __init__(self, db_path=DB_PATH):
        self.db = DatabaseManager(db_path)
        self.ingestion = NepseDataIngestion()
        self.screener = NepseScreener()
        self.decision_engine = NepseDecisionEngine(
            ollama_judge=OllamaChartJudge(model="qwen3.5:8b")
        )
        self.calendar = NepseMarketCalendar()
        self.full_market_scraper = FullMarketScraper(self.db)
        self.worker: Optional[ScreenerWorker] = None
        self.scheduler: Optional[NepseMarketScheduler] = None
        self._init_system()

    def _init_system(self):
        existing_watchlist = self.db.get_watchlist()
        if not existing_watchlist:
            logger.info("Initializing database with default watchlist: %s", DEFAULT_WATCHLIST)
            self.db.register_tickers(ALL_KNOWN_NEPSE_SYMBOLS)
            for sym in DEFAULT_WATCHLIST:
                should_trigger = (sym in ["SHIVM", "NHPC"])
                seed_df = self.ingestion.generate_synthetic_history(
                    sym, n_days=260, base_price=420.0, trigger_signal=should_trigger
                )
                self.db.upsert_eod_data(sym, seed_df)

    def get_watchlist(self) -> List[str]:
        return self.db.get_watchlist()

    def add_ticker_to_watchlist(self, symbol: str):
        sym = symbol.upper().strip()
        if sym:
            self.db.register_tickers([sym])
            hist = self.db.get_historical_eod(sym)
            if hist.empty:
                seed_df = self.ingestion.generate_synthetic_history(sym, n_days=260, base_price=350.0)
                self.db.upsert_eod_data(sym, seed_df)

    def get_historical_data(self, symbol: str, limit: int = 250) -> pd.DataFrame:
        raw_df = self.db.get_historical_eod(symbol, limit=limit)
        if raw_df.empty:
            return raw_df
        return NepseTechnicalEngine.enrich_dataframe(raw_df)

    def process_single_ticker_pipeline(self, symbol: str) -> Dict[str, Any]:
        df = self.db.get_historical_eod(symbol)
        if df.empty or len(df) < 25:
            last_price = float(df['close'].iloc[-1]) if not df.empty else 300.0
            base_df = self.ingestion.generate_synthetic_history(symbol, n_days=260, base_price=last_price)
            self.db.upsert_eod_data(symbol, base_df)
            df = self.db.get_historical_eod(symbol)

        enriched = NepseTechnicalEngine.enrich_dataframe(df)
        result = self.screener.evaluate_latest_bar(symbol, enriched)
        self.db.save_signals([result])
        return result

    def run_screener_async(
        self,
        symbols: Optional[List[str]] = None,
        on_started: Optional[callable] = None,
        on_ticker_done: Optional[callable] = None,
        on_progress: Optional[callable] = None,
        on_finished: Optional[callable] = None,
        on_error: Optional[callable] = None
    ) -> ScreenerWorker:
        target_symbols = symbols or self.get_watchlist()
        self.worker = ScreenerWorker(target_symbols, self.process_single_ticker_pipeline)

        if on_started:
            self.worker.started_screening.connect(on_started)
        if on_ticker_done:
            self.worker.ticker_processed.connect(on_ticker_done)
        if on_progress:
            self.worker.progress_updated.connect(on_progress)
        if on_finished:
            self.worker.finished_screening.connect(on_finished)
        if on_error:
            self.worker.error_occurred.connect(on_error)

        self.worker.start()
        return self.worker

    def start_automated_scheduler(
        self,
        on_status: Optional[callable] = None,
        on_ticker: Optional[callable] = None,
        on_cycle_finished: Optional[callable] = None,
        on_holiday: Optional[callable] = None,
        poll_interval_minutes: int = 1,
        stop_when_closed: bool = False
    ) -> NepseMarketScheduler:
        if self.scheduler and self.scheduler.isRunning():
            logger.info("Scheduler already active.")
            return self.scheduler

        self.scheduler = NepseMarketScheduler(self, poll_interval_minutes=poll_interval_minutes, stop_when_closed=stop_when_closed)

        if on_status:
            self.scheduler.status_updated.connect(on_status)
        if on_ticker:
            self.scheduler.ticker_scraped.connect(on_ticker)
        if on_cycle_finished:
            self.scheduler.cycle_finished.connect(on_cycle_finished)
        if on_holiday:
            self.scheduler.holiday_or_closed.connect(on_holiday)

        self.scheduler.start()
        return self.scheduler

    def stop_automated_scheduler(self):
        if self.scheduler:
            self.scheduler.stop()
            self.scheduler = None

    def start_scheduler(
        self,
        poll_interval_minutes: int = 1,
        on_status=None,
        on_ticker=None,
        on_cycle_finished=None,
        on_holiday=None,
        stop_when_closed: bool = False
    ):
        return self.start_automated_scheduler(
            on_status=on_status,
            on_ticker=on_ticker,
            on_cycle_finished=on_cycle_finished,
            on_holiday=on_holiday,
            poll_interval_minutes=poll_interval_minutes,
            stop_when_closed=stop_when_closed
        )

    def stop_scheduler(self):
        return self.stop_automated_scheduler()

    def is_scheduler_running(self) -> bool:
        return bool(self.scheduler and self.scheduler.isRunning())


    def get_market_status(self) -> Tuple[bool, str]:
        return self.calendar.is_market_open_now()

    def sync_all_nepse_stocks(self) -> Tuple[int, str]:
        return self.full_market_scraper.sync_all_stocks_to_database(self.db)

    def get_latest_signals_df(self) -> pd.DataFrame:
        return self.db.get_latest_signals()

    def sync_from_cloud(self) -> Tuple[bool, str]:
        """Pulls latest market database and daily-retrained ML probability model from GitHub."""
        import json
        import urllib.request
        from config import GITHUB_RAW_DB_URL, GITHUB_RAW_MODEL_URL, DB_PATH
        from model.ingestion import sync_database_from_github
        from model.probabilistic_model import CalibratedNepseModel, DEFAULT_MODEL_PATH

        try:
            success, msg = sync_database_from_github(GITHUB_RAW_DB_URL, DB_PATH)
            if not success:
                return success, msg

            self.db._init_db()
            try:
                self.db.resolve_decision_outcomes()
            except Exception:
                pass

            # Also pull the latest daily-retrained probability weights and hot-reload
            try:
                req = urllib.request.Request(
                    GITHUB_RAW_MODEL_URL,
                    headers={"User-Agent": "NEPSE-Algorithmic-Screener"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        raw_bytes = resp.read()
                        json.loads(raw_bytes.decode("utf-8"))  # validate JSON before writing
                        DEFAULT_MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
                        tmp_path = DEFAULT_MODEL_PATH.with_suffix(".json.tmp")
                        tmp_path.write_bytes(raw_bytes)
                        tmp_path.replace(DEFAULT_MODEL_PATH)
                        model = CalibratedNepseModel.load(DEFAULT_MODEL_PATH)
                        self.decision_engine.ml_predictor = model.predict_proba_dict
                        msg = f"{msg} + AI probability model updated."
            except Exception as model_err:
                logger.warning("Cloud ML model sync skipped: %s", model_err)

            return True, msg
        except Exception as e:
            return False, str(e)

    def get_auto_sync_startup(self) -> bool:
        try:
            from config import get_auto_sync_on_startup
            return get_auto_sync_on_startup()
        except Exception:
            return False

    def set_auto_sync_startup(self, enabled: bool):
        try:
            from config import set_auto_sync_on_startup
            set_auto_sync_on_startup(enabled)
        except Exception:
            pass

    def sync_daily_market_psychology(self) -> Tuple[int, str]:
        """Calculates and saves today's market breadth and Fear & Greed index."""
        from model.engine import NepsePsychologyEngine
        engine = NepsePsychologyEngine(self.db)
        saved = engine.backfill_history(limit_days=5)
        return saved, f"Updated market breadth & psychology ({saved} sessions)."

    def sync_daily_news(self) -> Tuple[int, str]:
        """Scrapes latest headlines and saves to daily_news."""
        from model.market_scraper import NepseNewsScraper
        scraper = NepseNewsScraper(self.db)
        count = scraper.scrape_and_save_all_news()
        return count, f"Collected and saved {count} news articles."

    def is_ollama_available(self) -> bool:
        """Checks if a local Ollama server is reachable for Qwen 3.5 judgment."""
        judge = getattr(self.decision_engine, "ollama_judge", None)
        return bool(judge and judge.is_available())

    def evaluate_decision(
        self,
        symbol: str,
        use_ollama: bool = False,
        log_to_ledger: bool = False,
        chart_image_b64: Optional[str] = None,
    ) -> DecisionPacket:
        """
        Runs the Jev-style probabilistic decision engine on a symbol's chart
        history, market psychology, and recent NEPSE news headlines.
        """
        df = self.get_historical_data(symbol)
        psychology = None
        try:
            psy_df = self.db.get_market_psychology(limit=1)
            if psy_df is not None and not psy_df.empty:
                psychology = psy_df.iloc[0].to_dict()
        except Exception:
            psychology = None

        headlines = []
        if use_ollama:
            try:
                news_df = self.db.get_recent_news(limit=5)
                if news_df is not None and not news_df.empty and "title" in news_df.columns:
                    headlines = [str(t) for t in news_df["title"].dropna().tolist()[:5]]
            except Exception:
                headlines = []

        fundamentals = None
        floorsheet = None
        recent_lessons: List[str] = []
        try:
            fundamentals = self.db.get_latest_fundamentals(symbol)
            floorsheet = self.db.get_latest_floorsheet(symbol)
            lesson_rows = self.db.get_recent_failure_lessons(symbol=symbol, limit=3)
            recent_lessons = [r.get("lesson_summary", "") for r in lesson_rows if r.get("lesson_summary")]
        except Exception:
            pass

        pkt = self.decision_engine.evaluate(
            symbol,
            df,
            psychology=psychology,
            headlines=headlines,
            use_ollama=use_ollama,
            fundamentals=fundamentals,
            floorsheet=floorsheet,
            recent_lessons=recent_lessons,
            chart_image_b64=chart_image_b64,
        )

        if (log_to_ledger or use_ollama) and df is not None and not df.empty:
            try:
                last_row = df.iloc[-1]
                dec_date = str(last_row.get("date", ""))[:10]
                entry_close = float(last_row.get("close", 0.0))
                if dec_date and entry_close > 0:
                    probs = pkt.action.probabilities
                    self.db.log_decision(
                        symbol=pkt.symbol,
                        decision_date=dec_date,
                        action=pkt.action.selected,
                        prob_buy=probs.get("BUY", 0.0),
                        prob_hold=probs.get("HOLD", 0.0),
                        prob_sell=probs.get("SELL", 0.0),
                        setup_score=pkt.setup_quality.score,
                        backend=pkt.backend,
                        entry_close=entry_close,
                        risk_gate_passed=pkt.risk_gate.passed,
                        ollama_rationale=pkt.ollama_rationale,
                    )
            except Exception as e:
                logger.warning("Failed to log decision for %s: %s", symbol, e)

        return pkt

    def get_decision_calibration_stats(self) -> Dict[str, Any]:
        """Resolves pending ledger outcomes and returns live hit-rate & Brier stats."""
        return self.db.resolve_decision_outcomes()

    def retrain_probability_model(
        self,
        horizon_days: int = 5,
        up_threshold: float = 0.04,
        down_threshold: float = -0.04,
    ) -> Dict[str, Any]:
        """
        Walk-forward retrains the calibrated NEPSE probability model on the
        current local database, saves weights, and hot-reloads the decision engine.
        """
        from model.probabilistic_model import (
            DEFAULT_MODEL_PATH,
            train_and_save_from_db,
        )

        model = train_and_save_from_db(
            db_path=self.db._effective_path,
            out_path=DEFAULT_MODEL_PATH,
            horizon_days=horizon_days,
            up_threshold=up_threshold,
            down_threshold=down_threshold,
        )
        self.decision_engine.ml_predictor = model.predict_proba_dict
        return dict(model.metrics)

    def sync_floorsheet_and_fundamentals(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """Scrapes daily NEPSE floorsheet broker metrics and optional symbol fundamentals."""
        from model.fundamentals_floorsheet_scraper import (
            NepseFloorsheetScraper,
            NepseFundamentalsScraper,
        )

        fs_scraper = NepseFloorsheetScraper(self.db)
        fs_count, fs_msg = fs_scraper.scrape_and_save_floorsheet()

        fund_record = None
        if symbol:
            fund_scraper = NepseFundamentalsScraper(self.db)
            fund_record = fund_scraper.fetch_symbol_fundamentals(symbol)

        return {
            "floorsheet_count": fs_count,
            "floorsheet_msg": fs_msg,
            "fundamentals_updated": fund_record is not None,
        }

    def run_swing_postmortem(self, use_ollama: bool = False) -> Dict[str, Any]:
        """Grades past swing predictions and runs failure autopsies into failure_lessons."""
        from model.postmortem_engine import SwingPostMortemEngine

        pm = SwingPostMortemEngine(
            self.db,
            ollama_judge=getattr(self.decision_engine, "ollama_judge", None),
        )
        return pm.run_autopsy(use_ollama=use_ollama)
