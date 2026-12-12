# NEPSE Algorithmic Screener & Quantitative Dashboard

[![Release](https://img.shields.io/github/v/release/August1879/NEPSE-Algorithmic-Screener?color=2ea44f&label=release)](https://github.com/August1879/NEPSE-Algorithmic-Screener/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![UI](https://img.shields.io/badge/UI-PyQt6%20%2B%20TradingView-41CD52)](https://www.riverbankcomputing.com/software/pyqt/)
[![AI](https://img.shields.io/badge/Local%20AI-Ollama%20(Qwen3%20%2F%20Qwen2.5--VL)-7C3AED)](https://ollama.com/)

A local-first desktop and CLI quantitative screener for the **Nepal Stock Exchange (NEPSE)**. It combines calibrated walk-forward machine learning, local Ollama LLM/Vision verification, MeroLagani fundamentals and floorsheet manipulation checks, dual-engine charting (Matplotlib + TradingView Lightweight Charts), and automated daily GitHub Actions data/model syncing.

---

## Key Capabilities

### 1. Calibrated Probabilistic Decision Engine (`BUY / HOLD / SELL`)
- **Pure NumPy + SciPy ML Core**: L2-regularized multinomial logistic regression with temperature scaling (`model/probabilistic_model.py`) trained on balanced 5-day close-to-close `±3.5%` return barriers — zero heavy ML dependencies (`scikit-learn`, `PyTorch`, or `LightGBM` are not required).
- **50/50 Hybrid Calibration & Abstain Rule**: Blends calibrated ML probabilities with deterministic technical scoring (`statistical_v1`), applying a directional conviction threshold (`>= 8%` spread and `>= HOLD`) and a 20-day liquidity risk gate (`max(volume, vol_mean_20) >= 5,000`) to filter out odd-lot noise.
- **5-Day Outcome Grading**: Logs predictions to the SQLite `decision_ledger` and grades realized 5-trading-day outcomes automatically.

### 2. Local Ollama AI Verification (Fast Text + Vision Chart)
- **Ask Qwen3 (Fast)**: Runs structured technical feature analysis via local Ollama (auto-prioritizing fast non-thinking/text models such as `qwen3:8b`).
- **Vision Chart**: Captures the active Matplotlib candlestick/RSI/volume chart as a PNG and passes it to a local multimodal vision model (auto-prioritizing `qwen2.5vl:7b`) for visual pattern confirmation.
- **Live Before → After Verdict Panel**: Displays exact `ML Only → Qwen Raw → Final Blended (+/-%)` probability diffs, reasoning, and latency directly above the chart, with automatic truncated-JSON recovery and graceful fallback to local ML when Ollama is offline.

### 3. Fundamentals, Floorsheet & Swing Post-Mortem Loop
- **Fundamentals & Floorsheet Scraper (`model/fundamentals_floorsheet_scraper.py`)**: Pulls MeroLagani valuation metrics (`EPS`, `P/E`, `P/B`, `Book Value`, `Dividends`, `ROE`) alongside floorsheet broker concentration (`top_buyer_share`, `top_seller_share`) and wash-trade / circular-trading risk indicators.
- **Failure Autopsy Engine (`model/postmortem_engine.py`)**: Grades losing or trapped swing setups, classifies trap risk, records structured lessons into `failure_lessons`, and guards model retraining with a Champion/Challenger walk-forward validation gate.

### 4. Dual-Engine Charting, Market Psychology & Daily News
- **Classic (Matplotlib) & Interactive (TradingView Lightweight Charts)** views with 50/200 SMA overlays, swing peak/valley markers, RSI(14), and 20-day volume anomaly (`+2σ`) thresholds, plus one-click **Open in Browser** export.
- **Market Psychology & News Tabs**: Tracks NEPSE market breadth, fear/greed scoring, and aggregated daily financial headlines.

### 5. Automated Cloud Sync & Safe Windows Auto-Updater
- **Startup Cloud Sync**: Pulls the latest `data/nepse_cache.db` and `data/nepse_prob_model.json` weights from GitHub on startup (configurable in **Settings Sync**).
- **DB-Preserving Auto-Updater**: Checks GitHub Releases (with a rate-limit-free web redirect fallback on HTTP 403), closes lingering `QtWebEngineProcess.exe` processes, and updates binaries via `robocopy` while preserving local `nepse_cache.db` and `settings.json`.

---

## Quick Start

### Option A: Windows Standalone App (Recommended)
1. Download the latest `NEPSE_Algorithmic_Screener_Windows.zip` from [GitHub Releases](https://github.com/August1879/NEPSE-Algorithmic-Screener/releases).
2. Extract the archive to a writable folder (e.g., `D:\NEPSE_Algorithmic_Screener`).
3. Run `NEPSE_Algorithmic_Screener.exe`.

### Option B: Run from Source (Python 3.11+)
```bash
git clone https://github.com/August1879/NEPSE-Algorithmic-Screener.git
cd NEPSE-Algorithmic-Screener
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

### Optional: Enable Local Ollama AI (`Ask Qwen3` & `Vision Chart`)
Install [Ollama](https://ollama.com/), ensure the local server is running (`ollama serve` on `http://localhost:11434`), and pull the recommended models:

```bash
# Fast text technical judge (~5.2 GB)
ollama pull qwen3:8b

# Multimodal chart vision judge (~6.0 GB)
ollama pull qwen2.5vl:7b
```

The app automatically discovers installed Ollama tags and routes **Ask Qwen3 (Fast)** and **Vision Chart** to the best available local model.

---

## CLI Reference

### Main Screener (`main.py`)
```bash
# Launch desktop GUI (default)
python main.py

# Headless CLI scan (watchlist or full NEPSE market)
python main.py --cli
python main.py --cli --all

# Add a ticker to the watchlist before running
python main.py --cli --add NABIL

# Run automated live polling daemon during NEPSE hours (Sun–Thu, 11:00–15:00 NPT)
python main.py --schedule --interval 5 --stop-on-close

# Export a Matplotlib PNG chart or open an interactive TradingView chart
python main.py --export-chart ADBL
python main.py --tradingview SHIVM
```

### Train / Calibrate the Probability Model (`train_probability_model.py`)
```bash
# Default: 5-day horizon, ±3.5% balanced barriers
python train_probability_model.py

# Custom barriers or database path
python train_probability_model.py --horizon 5 --up-pct 3.5 --down-pct 3.5 --db data/nepse_cache.db --out data/nepse_prob_model.json
```

### Inspect SQLite Data (`read_data.py`)
```bash
python read_data.py --overview
python read_data.py --stock ADBL
python read_data.py --signals
python read_data.py --psychology
python read_data.py --news
python read_data.py --export signals
```

---

## Architecture & Project Layout

```text
NEPSE-Algorithmic-Screener/
├── main.py                              # GUI & CLI entrypoint
├── config.py                            # Technical thresholds, NPT schedule, sync URLs
├── train_probability_model.py           # Walk-forward ML training & calibration CLI
├── read_data.py                         # SQLite database inspector & CSV exporter
├── test_file_integrity.py               # 91-check repo & runtime integrity suite
├── controller/
│   ├── controller.py                    # MVC orchestration, decision evaluation, cloud sync
│   ├── worker.py                        # Background scraping & screening QThreads
│   └── scheduler.py                     # Session scheduling helpers
├── model/
│   ├── decision_engine.py               # Jev-style decision packet, Risk Gate, Ollama judge
│   ├── probabilistic_model.py           # Pure NumPy/SciPy L2 multinomial logistic model
│   ├── postmortem_engine.py             # Trap/wash-trade detection & failure autopsies
│   ├── fundamentals_floorsheet_scraper.py # MeroLagani fundamentals & floorsheet scraper
│   ├── engine.py / screener.py          # Technical indicators (RSI, SMA, Volume Z-Score)
│   ├── database.py                      # SQLite schema & CRUD persistence
│   ├── ingestion.py / full_market_scraper.py / market_scraper.py
│   └── updater.py                       # GitHub Releases checker & robocopy updater
├── view/
│   ├── gui.py                           # PyQt6 dashboard, verdict diff panel, tabs
│   ├── chart_canvas.py                  # Matplotlib & TradingView Lightweight Charts
│   ├── loading_screen.py                # Startup splash screen
│   └── updater_dialog.py                # In-app update dialog
├── data/
│   ├── nepse_cache.db                   # Local SQLite database
│   └── nepse_prob_model.json            # Calibrated ML weights & temperature scalar
├── tests/                               # Unit tests (decision engine, ML, postmortem, screener)
└── .github/workflows/
    ├── nepse_auto_scraper.yml           # Daily Sun–Thu 11:00 NPT scrape + ML retrain
    └── build_windows_exe.yml            # PyInstaller Windows build, smoke test & Release
```

### SQLite Database Tables (`data/nepse_cache.db`)
| Table | Purpose |
| :--- | :--- |
| `tickers` | Listed NEPSE symbols, company metadata, and watchlist state |
| `eod_prices` | End-of-day OHLCV historical candles |
| `intraday_prices` | Intraday live session price snapshots |
| `signals` | Computed RSI(14), 50/200 SMA, volume Z-score, and setup flags |
| `decision_ledger` | Logged `BUY / HOLD / SELL` probabilities and 5-day realized grades |
| `fundamentals` | MeroLagani `EPS`, `P/E`, `P/B`, `Book Value`, `Dividends`, and `ROE` |
| `floorsheet_summary` | Broker concentration ratios and wash-trade risk metrics |
| `failure_lessons` | Post-mortem autopsy records for losing or trapped swing signals |
| `market_psychology` | Daily market breadth and fear/greed sentiment snapshots |
| `daily_news` | Aggregated Nepal financial news headlines |

---

## Testing & Verification

Run the unit test suite and repository integrity checker:

```bash
python -m unittest discover -s tests -v
python test_file_integrity.py
```

---

## Disclaimer

This software is built for **quantitative research, technical analysis, and educational purposes only**. It does not constitute financial, investment, or trading advice. Always perform independent due diligence before making investment decisions on the Nepal Stock Exchange (NEPSE).