# NSE AI PRO V18/V20 — STRICT AUDIT + PERFORMANCE FOLLOW-UP PATCHES
# Preserves the existing scanner architecture, tabs, agents, data sources and ledgers.
# Includes consistent sweep direction semantics, strict BUY/SELL-only accuracy,
# explicit EXPIRED tracking, positive 1H/15M trend alignment, wick-based sweep
# confirmation, nullable 1M RVOL, completed-candle safety delay, and bounded
# event deduplication with a 15-minute per-symbol/direction cooldown for Final BUY/SELL only.
# ATR comparison is diagnostic only: live stop/target calculations remain 1.5 x 15M ATR.
# PRE-BIG, SWEEP and WATCH remain informational and cannot independently create trades.
"""
AI Multi-Agent Scanner for NSE AI PRO V18 — ADVANCED BIG MOVEMENT
Yahoo Finance batch edition — advanced movement + false-breakout audit + Live Dashboard.

- scanner.py only supplies the NSE / F&O symbol universe; this module combines both loaders without modifying scanner.py.
- Yahoo Finance supplies all OHLCV candles and technical-analysis data.
- Yahoo Finance is the only market-data provider; no external broker depth/API depth dependency.
- Data Quality Gate + 15M Market Regime context before the 17-agent decision.
- 17 OHLCV rule-based agents on completed 5M, 15M and 1H candles; live BUY/SELL requires 1H liquidity sweep + next completed 5M confirmation; entry = 5M confirm close and no opposite 1H trend.
- Directional UP/DOWN early pre-move watch using completed 5M candles + 15M alignment.
- Separate 20-candle 1M compression / volume buildup / breakout detector.
- Advanced Big Movement module: compression, directional pressure, breakout failure risk, retest and continuation context.
- 5M PRE-BIG requires at least 13 completed candles in the current NSE session (12-bar base + completed trigger candle).
- AI model vote fractions are labelled MODEL ESTIMATES, never probabilities without calibrated out-of-sample trade backtesting.
- Optional Yahoo headline context for the strongest technical shortlist.
- Live Dashboard: one-minute display refresh, immutable signal events, and 1/5/10/15/30-minute Yahoo price snapshots.
- Additive Pine-compatible 15M liquidity pivots/sweeps with separate pivot, confirmation, and sweep timestamps.
- 1H liquidity → 5M early sweep signal is timestamped on the exact completed sweep candle; next 5M confirmation remains separate.
- Compatible entry point: show_ai_multi_agent_scanner(client=None)

requirements.txt:
    yfinance>=0.2.50
    openpyxl>=3.1.0
    scikit-learn>=1.4.0  # optional at import; required to train the Real AI Brain
"""

import io
import html
import json
import copy
import math
import os
import pickle
import re
import sqlite3
import threading
from contextlib import contextmanager
import time
import uuid
from pathlib import Path
from collections import OrderedDict
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import streamlit as st

try:
    import yfinance as yf
except Exception:
    yf = None

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = pd.Timedelta(hours=9, minutes=15)
SESSION_CLOSE = pd.Timedelta(hours=15, minutes=30)
# NSE 2026 equity holidays. Update this set when NSE publishes each new calendar.
# Source: NSE India - Market Timings & Holidays (2026 Equities calendar).
NSE_HOLIDAYS = {
    "2026-01-15", "2026-01-26", "2026-03-03", "2026-03-26",
    "2026-03-31", "2026-04-03", "2026-04-14", "2026-05-01",
    "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02",
    "2026-10-20", "2026-11-10", "2026-11-24", "2026-12-25",
}

def _load_extra_holidays():
    """Load extra NSE holidays from sibling nse_holidays.json and NSE_EXTRA_HOLIDAYS env."""
    extra = set()
    try:
        path = Path(__file__).with_name("nse_holidays.json")
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                extra |= {str(x).strip() for x in payload if str(x).strip()}
    except Exception:
        pass
    env = os.getenv("NSE_EXTRA_HOLIDAYS", "")
    extra |= {x.strip() for x in env.split(",") if x.strip()}
    return extra

NSE_HOLIDAYS |= _load_extra_holidays()

INDEX_NAMES = {
    "NIFTY", "NIFTY50", "BANKNIFTY", "NIFTYBANK", "FINNIFTY",
    "MIDCPNIFTY", "NIFTYNEXT50", "SENSEX", "BANKEX",
}
TIMEFRAMES = {"5M": ("5m", 5), "15M": ("15m", 15), "1H": ("60m", 60)}
EARLY_TIMEFRAME = ("1m", 1)  # separate 1-minute feed; does not alter the 17-agent timeframes
AGENT_NAMES = [
    "Accumulation", "Distribution", "Liquidity Sweep", "Volume Expansion",
    "VWAP", "EMA Trend", "RSI Momentum", "Fair Value Gap",
    "HH/HL Structure", "LH/LL Structure", "Pre-Big Movement", "Chart Pattern",
    "Volume Analysis", "SMC Structure", "Order Block",
    "Buy/Sell Pressure", "Momentum Divergence",
]
SIGNAL_PRIORITY = {
    "BUY": 0, "SELL": 0, "PRE-BIG BUY": 1, "PRE-BIG SELL": 1,
    "WAIT": 2, "NO DATA": 3,
}
_YF_LOCK = threading.Lock()
_SCAN_WORKERS = {}
_SCAN_WORKERS_LOCK = threading.Lock()


# Thread-safe TTL cache for background Yahoo workers. Streamlit's cache_data
# is intentionally not used from worker threads.
_TTL_CACHE = OrderedDict()
_TTL_CACHE_LOCK = threading.Lock()
_TTL_CACHE_MAX_ITEMS = 32


def _ttl_cache_get(key, ttl_seconds):
    now = time.time()
    with _TTL_CACHE_LOCK:
        item = _TTL_CACHE.get(key)
        if item is None:
            return None
        saved_at, value = item
        if now - saved_at >= ttl_seconds:
            _TTL_CACHE.pop(key, None)
            return None
        _TTL_CACHE.move_to_end(key)
        return value.copy(deep=True) if isinstance(value, pd.DataFrame) else copy.deepcopy(value)


def _ttl_cache_set(key, value):
    with _TTL_CACHE_LOCK:
        # DataFrame cache entries are not mutated by consumers; each read returns
        # an isolated deep copy. Avoid an extra full-frame copy while inserting.
        stored = value.copy(deep=False) if isinstance(value, pd.DataFrame) else copy.deepcopy(value)
        _TTL_CACHE[key] = (time.time(), stored)
        _TTL_CACHE.move_to_end(key)
        while len(_TTL_CACHE) > _TTL_CACHE_MAX_ITEMS:
            _TTL_CACHE.popitem(last=False)


# SQLite candle memory: persists completed Yahoo candles between Streamlit reruns.
# On hosted ephemeral filesystems, use a persistent mounted disk for survival across redeploys.
MEMORY_DB_PATH = Path(__file__).with_name("ai_multi_agent_candle_memory.sqlite3")

_MEMORY_INIT_LOCK = threading.Lock()
_MEMORY_INITIALIZED = False


@contextmanager
def _memory_connect():
    """Yield a SQLite connection, commit/rollback, and always close it."""
    global _MEMORY_INITIALIZED
    conn = sqlite3.connect(str(MEMORY_DB_PATH), timeout=20)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        if not _MEMORY_INITIALIZED:
            with _MEMORY_INIT_LOCK:
                if not _MEMORY_INITIALIZED:
                    conn.execute("""CREATE TABLE IF NOT EXISTS candles (
                        symbol TEXT NOT NULL, timeframe TEXT NOT NULL, candle_time TEXT NOT NULL,
                        open REAL, high REAL, low REAL, close REAL, volume REAL, saved_at TEXT,
                        PRIMARY KEY(symbol, timeframe, candle_time))""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS scan_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, scanned_at TEXT NOT NULL,
                        symbol TEXT NOT NULL, final_signal TEXT, direction_movement TEXT,
                        last_price REAL, yahoo_signal_time TEXT)""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS scan_jobs (
                        job_id TEXT PRIMARY KEY, status TEXT NOT NULL, config_json TEXT NOT NULL,
                        total_symbols INTEGER NOT NULL DEFAULT 0,
                        completed_symbols INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                        error TEXT)""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS scan_job_rows (
                        job_id TEXT NOT NULL, symbol TEXT NOT NULL, ticker TEXT NOT NULL,
                        payload BLOB NOT NULL, saved_at TEXT NOT NULL,
                        PRIMARY KEY(job_id, symbol))""")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_scan_jobs_status ON scan_jobs(status, updated_at)")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_scan_history_time ON scan_history(scanned_at)")
                    # Durable event ledger for the Live Dashboard. A signal event is
                    # immutable; later price updates are stored separately as snapshots.
                    conn.execute("""CREATE TABLE IF NOT EXISTS signal_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_key TEXT NOT NULL UNIQUE,
                        symbol TEXT NOT NULL,
                        yahoo_symbol TEXT,
                        signal_type TEXT NOT NULL,
                        direction TEXT,
                        signal_price REAL,
                        signal_time_ist TEXT NOT NULL,
                        created_at_ist TEXT NOT NULL,
                        current_price REAL,
                        current_price_time_ist TEXT,
                        data_status TEXT DEFAULT 'WAITING',
                        status TEXT DEFAULT 'ACTIVE',
                        stop_price REAL,
                        target_price REAL,
                        outcome TEXT DEFAULT 'PENDING',
                        outcome_time_ist TEXT,
                        risk_reward REAL DEFAULT 1.5
                    )""")
                    # Safe additive migration: old SQLite databases keep all existing rows.
                    signal_columns = {r[1] for r in conn.execute("PRAGMA table_info(signal_events)").fetchall()}
                    for col_name, col_type in (
                        ("stop_price", "REAL"), ("target_price", "REAL"),
                        ("outcome", "TEXT DEFAULT 'PENDING'"),
                        ("outcome_time_ist", "TEXT"), ("risk_reward", "REAL DEFAULT 1.5"),
                        # Patch A: preserve the market conditions that existed at signal time.
                        ("regime", "TEXT"), ("rvol_at_signal", "REAL"),
                        ("nifty_trend", "TEXT"), ("liq_strength", "TEXT"),
                        ("signal_hour", "INTEGER"), ("htf_trend", "TEXT"),
                    ):
                        if col_name not in signal_columns:
                            conn.execute(f"ALTER TABLE signal_events ADD COLUMN {col_name} {col_type}")
                    conn.execute("""CREATE TABLE IF NOT EXISTS signal_price_snapshots (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id INTEGER NOT NULL,
                        elapsed_minutes INTEGER NOT NULL,
                        price REAL NOT NULL,
                        price_time_ist TEXT NOT NULL,
                        change_pct REAL,
                        FOREIGN KEY(event_id) REFERENCES signal_events(event_id),
                        UNIQUE(event_id, elapsed_minutes)
                    )""")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_events_created ON signal_events(created_at_ist)")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_events_status ON signal_events(status, symbol)")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_snapshots_event ON signal_price_snapshots(event_id)")
                    # Research-only comparison: same entry and target, two independent ATR stops.
                    # This table never changes the live signal_events stop/target or Final BUY/SELL.
                    conn.execute("""CREATE TABLE IF NOT EXISTS signal_atr_research_outcomes (
                        event_id INTEGER PRIMARY KEY,
                        symbol TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        entry_price REAL NOT NULL,
                        signal_time_ist TEXT NOT NULL,
                        stop_5m REAL,
                        stop_15m REAL,
                        shared_target REAL,
                        outcome_5m TEXT DEFAULT 'PENDING',
                        outcome_15m TEXT DEFAULT 'PENDING',
                        outcome_5m_time_ist TEXT,
                        outcome_15m_time_ist TEXT,
                        updated_at_ist TEXT NOT NULL,
                        target_5m REAL,
                        target_15m REAL,
                        FOREIGN KEY(event_id) REFERENCES signal_events(event_id)
                    )""")
                    # Additive migration: preserve existing research rows and add independent 1.5R targets.
                    research_columns = {r[1] for r in conn.execute("PRAGMA table_info(signal_atr_research_outcomes)").fetchall()}
                    added_research_targets = False
                    for col_name in ("target_5m", "target_15m"):
                        if col_name not in research_columns:
                            conn.execute(f"ALTER TABLE signal_atr_research_outcomes ADD COLUMN {col_name} REAL")
                            added_research_targets = True
                    if added_research_targets:
                        # Historical WIN/LOSS/MISSED values used the old shared target; do not
                        # mislabel them as results from the new independent-target experiment.
                        conn.execute("""UPDATE signal_atr_research_outcomes SET
                            outcome_5m=CASE WHEN outcome_5m='PENDING' THEN outcome_5m ELSE 'LEGACY_SHARED_TARGET' END,
                            outcome_15m=CASE WHEN outcome_15m='PENDING' THEN outcome_15m ELSE 'LEGACY_SHARED_TARGET' END""")
                    # Backfill legacy research rows from their own stop distance; old shared_target is not reused.
                    legacy_rows = conn.execute("""SELECT event_id,direction,entry_price,stop_5m,stop_15m,target_5m,target_15m
                        FROM signal_atr_research_outcomes WHERE target_5m IS NULL OR target_15m IS NULL""").fetchall()
                    for rid, direction, entry, stop5, stop15, target5, target15 in legacy_rows:
                        entry = float(entry or 0)
                        side = str(direction or '').upper()
                        if entry <= 0:
                            continue
                        if target5 is None and stop5 is not None:
                            risk5 = abs(entry - float(stop5))
                            target5 = entry + 1.5*risk5 if side == 'UP' else entry - 1.5*risk5
                        if target15 is None and stop15 is not None:
                            risk15 = abs(entry - float(stop15))
                            target15 = entry + 1.5*risk15 if side == 'UP' else entry - 1.5*risk15
                        conn.execute("UPDATE signal_atr_research_outcomes SET target_5m=?,target_15m=? WHERE event_id=?",
                                     (target5, target15, rid))
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_atr_research_pending ON signal_atr_research_outcomes(outcome_5m, outcome_15m)")
                    # Separate immutable ledger for liquidity levels and confirmed sweeps.
                    # Kept separate from signal_events so existing Active/Fresh counters do not change.
                    conn.execute("""CREATE TABLE IF NOT EXISTS liquidity_sweep_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_key TEXT NOT NULL UNIQUE,
                        symbol TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        level REAL,
                        direction TEXT,
                        signal_time_ist TEXT NOT NULL,
                        captured_at_ist TEXT NOT NULL,
                        candle_volume REAL,
                        average_volume REAL,
                        rvol REAL
                    )""")
                    liq_columns = {r[1] for r in conn.execute("PRAGMA table_info(liquidity_sweep_events)").fetchall()}
                    for col_name in ("candle_volume", "average_volume", "rvol"):
                        if col_name not in liq_columns:
                            conn.execute(f"ALTER TABLE liquidity_sweep_events ADD COLUMN {col_name} REAL")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_liquidity_events_time ON liquidity_sweep_events(signal_time_ist)")
                    # Separate Pine-compatible 15M pivot/sweep ledger; existing event tables remain untouched.
                    conn.execute("""CREATE TABLE IF NOT EXISTS pine_15m_liquidity_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_key TEXT NOT NULL UNIQUE,
                        symbol TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        direction TEXT,
                        level REAL,
                        level_time_ist TEXT,
                        confirmed_time_ist TEXT,
                        sweep_time_ist TEXT,
                        captured_at_ist TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'WATCH'
                    )""")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_pine15_liq_time ON pine_15m_liquidity_events(captured_at_ist)")
                    conn.execute("""CREATE TABLE IF NOT EXISTS volume_expansion_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_key TEXT NOT NULL UNIQUE,
                        symbol TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        candle_volume REAL,
                        average_volume REAL,
                        rvol REAL,
                        last_price REAL,
                        signal_time_ist TEXT NOT NULL,
                        captured_at_ist TEXT NOT NULL
                    )""")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_volume_events_time ON volume_expansion_events(signal_time_ist)")
                    # One-time cleanup of legacy partial 15:15 1H bars saved by older versions.
                    conn.execute("DELETE FROM candles WHERE timeframe='1H' AND substr(candle_time,12,5)='15:15'")
                    conn.commit()
                    _MEMORY_INITIALIZED = True
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _save_candle_memory(batch, per_tf):
    now_text = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
    records = []
    for original, ticker in batch:
        for tf, frame_map in per_tf.items():
            frame = frame_map.get(ticker)
            if frame is None or frame.empty:
                continue
            for r in frame[["Time", "Open", "High", "Low", "Close", "Volume"]].itertuples(index=False, name=None):
                ts = pd.Timestamp(r[0])
                if ts.tzinfo is None:
                    ts = ts.tz_localize(IST)
                else:
                    ts = ts.tz_convert(IST)
                records.append((str(original), tf, ts.isoformat(),
                                float(r[1]), float(r[2]), float(r[3]),
                                float(r[4]), float(r[5]), now_text))
    if not records:
        return 0
    with _memory_connect() as conn:
        conn.executemany("""INSERT INTO candles
            (symbol,timeframe,candle_time,open,high,low,close,volume,saved_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(symbol,timeframe,candle_time) DO UPDATE SET
            open=excluded.open, high=excluded.high, low=excluded.low,
            close=excluded.close, volume=excluded.volume, saved_at=excluded.saved_at""", records)
        # Bound local DB growth: retain 8 days of optional 1M bars and 65 days
        # of 5M/15M/1H bars (more than the longest configured Yahoo lookback).
        cutoff_1m = (pd.Timestamp.now(tz=IST) - pd.Timedelta(days=8)).isoformat()
        cutoff_core = (pd.Timestamp.now(tz=IST) - pd.Timedelta(days=65)).isoformat()
        conn.execute("DELETE FROM candles WHERE timeframe='1M' AND candle_time < ?", (cutoff_1m,))
        conn.execute("DELETE FROM candles WHERE timeframe!='1M' AND candle_time < ?", (cutoff_core,))
    return len(records)


def _load_candle_memory(symbol, timeframe):
    """Load previously saved candles for one source symbol/timeframe."""
    try:
        with _memory_connect() as conn:
            rows = conn.execute(
                """SELECT candle_time, open, high, low, close, volume
                   FROM candles WHERE symbol=? AND timeframe=? ORDER BY candle_time""",
                (str(symbol), str(timeframe)),
            ).fetchall()
        if not rows:
            return pd.DataFrame(columns=["Time", "Open", "High", "Low", "Close", "Volume"])
        frame = pd.DataFrame(rows, columns=["Time", "Open", "High", "Low", "Close", "Volume"])
        frame["Time"] = pd.to_datetime(frame["Time"], errors="coerce", utc=True).dt.tz_convert(IST)
        for col in ("Open", "High", "Low", "Close", "Volume"):
            frame[col] = pd.to_numeric(frame[col], errors="coerce")
        frame = frame.dropna(subset=["Time", "Open", "High", "Low", "Close", "Volume"])
        return frame.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
    except Exception:
        return pd.DataFrame(columns=["Time", "Open", "High", "Low", "Close", "Volume"])


def _load_candle_memory_batch(symbols, timeframe):
    """Load one timeframe for a batch using one SQLite query/connection."""
    empty_cols = ["Time", "Open", "High", "Low", "Close", "Volume"]
    symbols = [str(s) for s in symbols]
    if not symbols:
        return {}
    try:
        placeholders = ",".join("?" for _ in symbols)
        with _memory_connect() as conn:
            rows = conn.execute(
                f"""SELECT symbol, candle_time, open, high, low, close, volume
                    FROM candles
                    WHERE timeframe=? AND symbol IN ({placeholders})
                    ORDER BY symbol, candle_time""",
                [str(timeframe)] + symbols,
            ).fetchall()
        grouped = {s: [] for s in symbols}
        for row in rows:
            grouped.setdefault(row[0], []).append(row[1:])
        output = {}
        for symbol in symbols:
            data = grouped.get(symbol, [])
            if not data:
                output[symbol] = pd.DataFrame(columns=empty_cols)
                continue
            frame = pd.DataFrame(data, columns=empty_cols)
            frame["Time"] = pd.to_datetime(frame["Time"], errors="coerce", utc=True).dt.tz_convert(IST)
            for col in ("Open", "High", "Low", "Close", "Volume"):
                frame[col] = pd.to_numeric(frame[col], errors="coerce")
            frame = frame.dropna(subset=empty_cols)
            output[symbol] = (
                frame.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
            )
        return output
    except Exception:
        return {s: pd.DataFrame(columns=empty_cols) for s in symbols}


def _merge_candle_frames(cached, fresh):
    """Merge stored and fresh Yahoo candles; fresh overlapping bars take precedence."""
    parts = [x for x in (cached, fresh) if isinstance(x, pd.DataFrame) and not x.empty]
    if not parts:
        return pd.DataFrame(columns=["Time", "Open", "High", "Low", "Close", "Volume"])
    merged = pd.concat(parts, ignore_index=True)
    merged["Time"] = pd.to_datetime(merged["Time"], errors="coerce", utc=True).dt.tz_convert(IST)
    return (merged.dropna(subset=["Time"]).sort_values("Time")
            .drop_duplicates("Time", keep="last").reset_index(drop=True))


def _save_scan_history(result, scanned_at):
    if result is None or result.empty:
        return 0
    rows = [(scanned_at, str(r.get("Symbol", "")), str(r.get("Final Signal", "")),
             str(r.get("Direction Movement", "")),
             _safe_num(r.get("Last Price"), 0), str(r.get("Signal Time (IST)", "")))
            for _, r in result.iterrows()]
    with _memory_connect() as conn:
        conn.executemany("""INSERT INTO scan_history
            (scanned_at,symbol,final_signal,direction_movement,last_price,yahoo_signal_time)
            VALUES (?,?,?,?,?,?)""", rows)
        # Keep the latest 180 days; old candle history has its own retention policy.
        conn.execute("DELETE FROM scan_history WHERE scanned_at < ?",
                     ((pd.Timestamp.now(tz=IST) - pd.Timedelta(days=180)).strftime("%Y-%m-%d %H:%M:%S"),))
    return len(rows)


def _memory_stats():
    try:
        with _memory_connect() as conn:
            candles = conn.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
            scans = conn.execute("SELECT COUNT(*) FROM scan_history").fetchone()[0]
            symbols = conn.execute("SELECT COUNT(DISTINCT symbol) FROM candles").fetchone()[0]
        return candles, scans, symbols
    except Exception:
        return 0, 0, 0


# Live Dashboard configuration. Dashboard refresh is separate from a full market scan.
LIVE_DASHBOARD_REFRESH_SECONDS = 60
LIVE_TRACKING_MINUTES = (1, 5, 10, 15, 30)
LIVE_EVENT_MAX_AGE_MINUTES = 180
LIVE_YAHOO_BATCH_SIZE = 50
_LIVE_PRICE_REFRESH_LOCK = threading.Lock()
_LIVE_PRICE_LAST_REFRESH_MONOTONIC = 0.0
_LIVE_LIQUIDITY_REFRESH_LOCK = threading.Lock()
_LIVE_YF_LOCK = _YF_LOCK  # shared lock prevents concurrent yfinance downloads
_LIVE_LIQUIDITY_LAST_REFRESH_MONOTONIC = 0.0


def _as_ist_timestamp(value):
    """Parse timestamps safely and return a timezone-aware IST Timestamp."""
    try:
        if isinstance(value, str):
            value = re.sub(r"\s*IST\s*$", "", value.strip())
        ts = pd.Timestamp(value)
        if pd.isna(ts):
            return None
        if ts.tzinfo is None:
            return ts.tz_localize(IST)
        return ts.tz_convert(IST)
    except Exception:
        return None


# Final BUY/SELL entries must still be actionable when captured.
SIGNAL_MAX_AGE_MINUTES = 20
# Keep the wider window for informational sweep/watch events and snapshots.
OTHER_EVENT_MAX_AGE_MINUTES = 45


def _is_fresh_signal_time(stamp, now=None, max_age_minutes=OTHER_EVENT_MAX_AGE_MINUTES):
    if stamp is None:
        return False
    now = _as_ist_timestamp(now) if now is not None else pd.Timestamp.now(tz=IST)
    if now is None:
        now = pd.Timestamp.now(tz=IST)
    parsed_stamp = _as_ist_timestamp(stamp)
    if parsed_stamp is None:
        return False
    age = (now - parsed_stamp).total_seconds() / 60.0
    return -2.0 <= age <= max_age_minutes


def _risk_levels_for_event(row, direction, entry):
    """Return stop/target using the existing scanner stop when valid, else 1.5 x 15M ATR."""
    stop = _safe_num(row.get("Stop Loss"), np.nan)
    if not np.isfinite(stop) or stop <= 0 or (direction == "UP" and stop >= entry) or (direction == "DOWN" and stop <= entry):
        atr = _safe_num(row.get("15M ATR"), np.nan)
        if not np.isfinite(atr) or atr <= 0:
            return None, None
        stop = entry - 1.5 * atr if direction == "UP" else entry + 1.5 * atr
    risk = abs(entry - stop)
    if risk <= 0:
        return None, None
    target = entry + 1.5 * risk if direction == "UP" else entry - 1.5 * risk
    return float(stop), float(target)


def _prune_event_ledgers(signal_days=90, liquidity_days=14):
    """Bound local event-ledger growth while retaining recent accuracy history."""
    _ensure_patch_tables()  # FIX 1: liquidity_touch_events must exist before DELETE
    now = pd.Timestamp.now(tz=IST)
    sig_cut = (now - pd.Timedelta(days=signal_days)).isoformat(timespec="seconds")
    liq_cut = (now - pd.Timedelta(days=liquidity_days)).isoformat(timespec="seconds")
    with _memory_connect() as conn:
        conn.execute("""DELETE FROM signal_price_snapshots WHERE event_id IN
                        (SELECT event_id FROM signal_events WHERE created_at_ist<?)""", (sig_cut,))
        # Delete child research rows before parent signal rows. The research table
        # intentionally has no ON DELETE CASCADE for compatibility with old DBs.
        conn.execute("""DELETE FROM signal_atr_research_outcomes WHERE event_id IN
                        (SELECT event_id FROM signal_events WHERE created_at_ist<?)""", (sig_cut,))
        conn.execute("DELETE FROM signal_events WHERE created_at_ist<?", (sig_cut,))
        conn.execute("DELETE FROM liquidity_sweep_events WHERE captured_at_ist<?", (liq_cut,))
        conn.execute("DELETE FROM volume_expansion_events WHERE captured_at_ist<?", (liq_cut,))
        conn.execute("DELETE FROM pine_15m_liquidity_events WHERE captured_at_ist<?", (liq_cut,))
        conn.execute("DELETE FROM liquidity_touch_events WHERE captured_at_ist<?", (liq_cut,))


def _drop_recent_duplicate_events(conn, rows, minutes=15):
    """Deduplicate same-direction events per symbol using the actual signal-candle time.

    Both existing ledger rows and rows in this batch use signal_time_ist (row[6]);
    created_at_ist is deliberately not used because capture/batch time is not signal time.
    """
    if not rows:
        return []
    now = pd.Timestamp.now(tz=IST)
    today_start = now.normalize().isoformat(timespec="seconds")
    cooldown = max(0, int(minutes))

    # Timestamps are stored as offset-aware IST ISO strings by this application.
    # Parse them to Timestamp objects before comparison rather than comparing text.
    existing = conn.execute(
        """SELECT symbol, direction, signal_time_ist FROM signal_events
           WHERE signal_time_ist >= ? AND status != 'WATCH'
             AND UPPER(signal_type) IN ('BUY', 'SELL')""",
        (today_start,),
    ).fetchall()
    last_seen = {}
    for symbol, direction, signal_text in existing:
        stamp = _as_ist_timestamp(signal_text)
        if stamp is None or not direction:
            continue
        key = (str(symbol), str(direction).strip().upper())
        if key not in last_seen or stamp > last_seen[key]:
            last_seen[key] = stamp

    kept = []
    # Oldest signal candle first; BUY/BUY CONFIRMED share UP cooldown, SELL variants share DOWN.
    def _row_signal_stamp(item):
        return _as_ist_timestamp(item[6] if len(item) > 6 else None) or now

    for row in sorted(rows, key=_row_signal_stamp):
        symbol = str(row[1])
        direction = str(row[4] or "").strip().upper()
        event_time = _row_signal_stamp(row)
        key = (symbol, direction)
        previous = last_seen.get(key)
        if previous is not None and event_time - previous < pd.Timedelta(minutes=cooldown):
            continue
        kept.append(row)
        last_seen[key] = event_time
    return kept



def _capture_liquidity_sweep_events(result, reference_time=None):
    """Persist liquidity pivot times and confirmed sweep candle times without changing signal counters."""
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    rows = []
    frames = [
        ("5M", "5M Buy-side Liquidity", "5M Buy-side Liquidity Time (IST)",
         "5M Sell-side Liquidity", "5M Sell-side Liquidity Time (IST)",
         "5M Upside Sweep", "5M Upside Sweep Time (IST)",
         "5M Downside Sweep", "5M Downside Sweep Time (IST)"),
        ("15M", "15M Buy-side Liquidity", "15M Buy-side Liquidity Time (IST)",
         "15M Sell-side Liquidity", "15M Sell-side Liquidity Time (IST)",
         "15M Upside Sweep", "15M Upside Sweep Time (IST)",
         "15M Downside Sweep", "15M Downside Sweep Time (IST)"),
        ("1H", "1H Buy-side Liquidity", "1H Buy-side Liquidity Time (IST)",
         "1H Sell-side Liquidity", "1H Sell-side Liquidity Time (IST)",
         "1H Upside Sweep", "1H Upside Sweep Time (IST)",
         "1H Downside Sweep", "1H Downside Sweep Time (IST)"),
    ]
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "") or "").strip()
        if not symbol:
            continue
        for tf, buy_col, buy_time_col, sell_col, sell_time_col, up_col, up_time_col, down_col, down_time_col in frames:
            # The unprefixed fields are the scanner's primary 15M view.
            if tf == "15M":
                buy_col, buy_time_col = "Buy-side Liquidity", "Buy-side Liquidity Time (IST)"
                sell_col, sell_time_col = "Sell-side Liquidity", "Sell-side Liquidity Time (IST)"
                up_col, up_time_col = "Upside Sweep", "Upside Sweep Time (IST)"
                down_col, down_time_col = "Downside Sweep", "Downside Sweep Time (IST)"
            for event_type, level_col, time_col, direction in (
                ("BUY LIQUIDITY", buy_col, buy_time_col, "BUY"),
                ("SELL LIQUIDITY", sell_col, sell_time_col, "SELL"),
                # SWEEP UP takes the buy-side liquidity above price.
                ("SWEEP UP", buy_col, up_time_col, "DOWN"),
                # SWEEP DOWN takes sell-side liquidity and has bullish context.
                ("SWEEP DOWN", sell_col, down_time_col, "UP"),
            ):
                if event_type == "SWEEP UP" and str(row.get(up_col, "NO")).upper() != "YES":
                    continue
                if event_type == "SWEEP DOWN" and str(row.get(down_col, "NO")).upper() != "YES":
                    continue
                stamp = _as_ist_timestamp(row.get(time_col))
                if stamp is None:
                    continue
                level = _safe_num(row.get(level_col), np.nan) if level_col else np.nan
                if event_type.endswith("LIQUIDITY") and not np.isfinite(level):
                    continue
                stamp_text = stamp.isoformat(timespec="seconds")
                event_key = f"{symbol}|{tf}|{event_type}|{stamp_text}|{level if np.isfinite(level) else ''}"
                rows.append((event_key, symbol, tf, event_type,
                             float(level) if np.isfinite(level) else None,
                             direction, stamp_text, now_text,
                             _safe_num(row.get(f"{tf} Candle Volume"), 0.0),
                             _safe_num(row.get(f"{tf} Average Volume 20"), 0.0),
                             _safe_num(row.get(f"{tf} RVOL"), 0.0)))
    if not rows:
        return 0
    with _memory_connect() as conn:
        before = conn.total_changes
        conn.executemany("""INSERT OR IGNORE INTO liquidity_sweep_events
            (event_key,symbol,timeframe,event_type,level,direction,signal_time_ist,captured_at_ist,candle_volume,average_volume,rvol)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", rows)
        inserted = conn.total_changes - before
        # Promote confirmed 15M sweep events into the same live accuracy ledger.
        sweep_rows = []
        for _, row in result.iterrows():
            if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
                continue
            symbol = str(row.get("Symbol", "") or "").strip()
            if not symbol:
                continue
            for sweep_name, flag_col, time_col, direction in (
                ("SWEEP UP", "Upside Sweep", "Upside Sweep Time (IST)", "DOWN"),
                ("SWEEP DOWN", "Downside Sweep", "Downside Sweep Time (IST)", "UP"),
            ):
                if str(row.get(flag_col, "NO")).upper() != "YES":
                    continue
                stamp = _as_ist_timestamp(row.get(time_col))
                entry = _safe_num(row.get("15M Close"), _safe_num(row.get("Last Price"), 0.0))
                if stamp is None or entry <= 0 or not _is_fresh_signal_time(stamp, now=reference_time):
                    continue
                stop, target = _risk_levels_for_event(row, direction, entry)
                stamp_text = stamp.isoformat(timespec="seconds")
                event_key = f"{symbol}|{sweep_name}|{stamp_text}"
                sweep_rows.append((event_key, symbol, str(row.get("Yahoo Symbol", "") or "").strip(),
                    sweep_name, direction, entry, stamp_text, now_text, now_text, stop, target))
        # Sweep observations are WATCH-only context records; event_key already
        # deduplicates identical observations, so BUY/SELL trade cooldown is not used.
        if sweep_rows:
            conn.executemany("""INSERT OR IGNORE INTO signal_events
                (event_key,symbol,yahoo_symbol,signal_type,direction,signal_price,
                 signal_time_ist,created_at_ist,current_price_time_ist,stop_price,target_price,
                 risk_reward,data_status,status,outcome)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,1.5,'SWEEP WATCH','WATCH','NOT A TRADE')""", sweep_rows)
        return conn.total_changes - before




def _load_volume_expansion_events(limit=500):
    try:
        with _memory_connect() as conn:
            return pd.read_sql_query("""SELECT symbol,timeframe,direction,candle_volume,average_volume,rvol,last_price,
                signal_time_ist,captured_at_ist FROM volume_expansion_events
                ORDER BY signal_time_ist DESC LIMIT ?""", conn, params=(int(limit),))
    except Exception:
        return pd.DataFrame()


def _load_liquidity_sweep_events(limit=500):
    try:
        with _memory_connect() as conn:
            return pd.read_sql_query("""SELECT symbol,timeframe,event_type,level,direction,candle_volume,average_volume,rvol,
                signal_time_ist,captured_at_ist FROM liquidity_sweep_events
                ORDER BY signal_time_ist DESC LIMIT ?""", conn, params=(int(limit),))
    except Exception:
        return pd.DataFrame()


def _norm_direction(value):
    """FIX 4: show BUY/UP and SELL/DOWN consistently (display only; DB unchanged)."""
    v = str(value or "").strip().upper()
    if v in ("BUY", "UP"):
        return "UP"
    if v in ("SELL", "DOWN"):
        return "DOWN"
    return v or "WAIT"


def _render_live_liquidity_sweep_panel():
    """Show persisted liquidity/sweep event times on the existing Live Market Dashboard."""
    st.markdown("#### 💧 BUY / SELL LIQUIDITY + SWEEP SIGNAL TIMES (IST)")
    liq = _load_liquidity_sweep_events()
    if liq.empty:
        st.info("Liquidity/Sweep timestamps ఇంకా save కాలేదు. Scannerను కనీసం ఒకసారి run చేసిన తర్వాత ఇక్కడ కనిపిస్తాయి.")
        return
    liq = liq.copy()
    liq["Signal Time (IST)"] = pd.to_datetime(liq["signal_time_ist"], errors="coerce", utc=True).dt.tz_convert(IST).dt.strftime("%Y-%m-%d %H:%M:%S IST")
    liq["Liquidity Level"] = liq["level"].map(lambda x: f"{x:.2f}" if pd.notna(x) else "—")
    liq["direction"] = liq["direction"].map(_norm_direction)  # FIX 4
    liq = liq.rename(columns={"symbol":"Stock", "timeframe":"Timeframe", "event_type":"Signal", "direction":"Direction"})
    liq = liq.rename(columns={"candle_volume":"Candle Volume", "average_volume":"Average Volume (20)", "rvol":"RVOL"})
    view_cols = ["Stock", "Timeframe", "Signal", "Direction", "Liquidity Level", "Candle Volume", "Average Volume (20)", "RVOL", "Signal Time (IST)"]
    sweeps = liq[liq["Signal"].isin(["SWEEP UP", "SWEEP DOWN"])]
    levels = liq[liq["Signal"].isin(["BUY LIQUIDITY", "SELL LIQUIDITY"])]
    st.markdown("**Confirmed Sweep Signals**")
    if sweeps.empty:
        st.caption("ఇప్పటివరకు confirmed Sweep Up / Sweep Down event లేదు.")
    else:
        st.dataframe(sweeps[view_cols].head(100), hide_index=True, **_stretch())
    st.markdown("**BUY / SELL Liquidity Levels**")
    st.dataframe(levels[view_cols].head(150), hide_index=True, **_stretch())
    st.caption("Liquidity Time = pivot candle close time • Sweep Time = sweep confirm అయిన completed candle close time • Times are IST.")


def _load_live_signal_events(limit=10000):
    """Load recent event ledger rows and their fixed-interval snapshots."""
    try:
        with _memory_connect() as conn:
            events = pd.read_sql_query("""SELECT event_id,event_key,symbol,yahoo_symbol,
                signal_type,direction,signal_price,signal_time_ist,created_at_ist,
                current_price,current_price_time_ist,data_status,status,stop_price,target_price,
                outcome,outcome_time_ist,risk_reward
                FROM signal_events ORDER BY created_at_ist DESC LIMIT ?""", conn, params=(int(limit),))
            snapshots = pd.read_sql_query("""SELECT event_id,elapsed_minutes,price,
                price_time_ist,change_pct FROM signal_price_snapshots
                ORDER BY event_id,elapsed_minutes""", conn)
        return events, snapshots
    except Exception:
        return pd.DataFrame(), pd.DataFrame()


def _count_missed_confirmations(conn, today_start, minutes=15):
    """Count aged 1H→5M EARLY WATCH events without a matching Final BUY/SELL."""
    watch = conn.execute("""SELECT symbol,direction,signal_time_ist FROM signal_events
        WHERE UPPER(status)='WATCH' AND signal_type LIKE '1H→5M EARLY%'
          AND signal_time_ist>=?""", (today_start,)).fetchall()
    final = conn.execute("""SELECT symbol,direction,signal_time_ist FROM signal_events
        WHERE UPPER(signal_type) IN ('BUY','SELL') AND signal_time_ist>=?""",
        (today_start,)).fetchall()
    now = pd.Timestamp.now(tz=IST)
    final_events = []
    for symbol, direction, stamp_text in final:
        stamp = _as_ist_timestamp(stamp_text)
        if stamp is not None:
            final_events.append((str(symbol), str(direction or '').strip().upper(), stamp))
    missed = 0
    for symbol, direction, stamp_text in watch:
        start = _as_ist_timestamp(stamp_text)
        if start is None or (now - start).total_seconds() < (int(minutes) + 5) * 60:
            continue  # allow the full confirmation window plus scan-latency buffer
        key_symbol = str(symbol)
        key_direction = str(direction or '').strip().upper()
        confirmed = any(
            fsymbol == key_symbol and fdir == key_direction
            and 0 <= (final_stamp - start).total_seconds() <= int(minutes) * 60
            for fsymbol, fdir, final_stamp in final_events
        )
        if not confirmed:
            missed += 1
    return missed


def _refresh_live_signal_prices():
    """Refresh only symbols with active signal events; never launches a full NSE scan."""
    global _LIVE_PRICE_LAST_REFRESH_MONOTONIC
    if yf is None:
        return {"updated": 0, "error": None, "symbols": 0, "skipped": True}
    with _LIVE_PRICE_REFRESH_LOCK:
        monotonic_now = time.monotonic()
        if monotonic_now - _LIVE_PRICE_LAST_REFRESH_MONOTONIC < 55:
            return {"updated": 0, "error": None, "symbols": 0, "skipped": True}
        _LIVE_PRICE_LAST_REFRESH_MONOTONIC = monotonic_now
    now = datetime.now(IST)
    cutoff = (now - pd.Timedelta(minutes=LIVE_EVENT_MAX_AGE_MINUTES)).isoformat(timespec="seconds")
    with _memory_connect() as conn:
        active = pd.read_sql_query("""SELECT s.event_id,s.symbol,s.yahoo_symbol,s.signal_price,s.signal_time_ist,
            s.created_at_ist,s.direction,s.stop_price,s.target_price,s.status,
            r.stop_5m AS research_stop_5m,r.stop_15m AS research_stop_15m,
            r.target_5m AS research_target_5m,r.target_15m AS research_target_15m,
            r.outcome_5m AS research_outcome_5m,r.outcome_15m AS research_outcome_15m
            FROM signal_events s LEFT JOIN signal_atr_research_outcomes r ON r.event_id=s.event_id
            WHERE ((s.status='ACTIVE') OR (r.outcome_5m='PENDING') OR (r.outcome_15m='PENDING'))
              AND s.created_at_ist>=?
            ORDER BY s.created_at_ist DESC""", conn, params=(cutoff,))
        conn.execute("UPDATE signal_events SET status='EXPIRED' WHERE status='ACTIVE' AND created_at_ist<?", (cutoff,))
        conn.execute("""UPDATE signal_atr_research_outcomes SET
            outcome_5m=CASE WHEN outcome_5m='PENDING' THEN 'EXPIRED' ELSE outcome_5m END,
            outcome_15m=CASE WHEN outcome_15m='PENDING' THEN 'EXPIRED' ELSE outcome_15m END,
            updated_at_ist=? WHERE event_id IN
            (SELECT event_id FROM signal_events WHERE created_at_ist<?)""", (datetime.now(IST).isoformat(timespec="seconds"), cutoff))
    if active.empty:
        return {"updated": 0, "error": None, "symbols": 0}

    ticker_map = {}
    for _, item in active.iterrows():
        ticker = str(item.get("yahoo_symbol") or "").strip()
        if not ticker:
            ticker = _to_yahoo_symbol(str(item.get("symbol", "")))
        if ticker:
            ticker_map[ticker] = str(item.get("symbol", ""))
    tickers = list(ticker_map)
    if not tickers:
        return {"updated": 0, "error": "No valid Yahoo symbols in active events.", "symbols": 0}

    updated = 0
    try:
        # Yahoo 1-minute history is used only for the event-ledger symbols.
        # Chunking limits oversized requests; provider throttling can still occur.
        for start in range(0, len(tickers), LIVE_YAHOO_BATCH_SIZE):
            batch = tuple(tickers[start:start + LIVE_YAHOO_BATCH_SIZE])
            if not _YF_LOCK.acquire(timeout=3):
                return {"updated": updated, "error": None, "symbols": len(tickers), "skipped": True}
            try:
                data = yf.download(
                    tickers=list(batch), period="1d", interval="1m",
                    auto_adjust=False, actions=False, progress=False,
                    threads=False, group_by="ticker", timeout=20,
                )
            finally:
                _YF_LOCK.release()
            if data is None or data.empty:
                continue
            for ticker in batch:
                frame = _extract_one_ticker(data, ticker)
                if frame is None or frame.empty or "Close" not in frame.columns:
                    continue
                close = pd.to_numeric(frame["Close"], errors="coerce")
                if close.dropna().empty:
                    continue
                index = pd.to_datetime(frame.index, errors="coerce")
                if getattr(index, "tz", None) is None:
                    index = index.tz_localize(IST)
                else:
                    index = index.tz_convert(IST)
                prices = pd.DataFrame({"time": index, "price": close.to_numpy(),
                    "high": pd.to_numeric(frame["High"], errors="coerce").to_numpy() if "High" in frame else close.to_numpy(),
                    "low": pd.to_numeric(frame["Low"], errors="coerce").to_numpy() if "Low" in frame else close.to_numpy()}).dropna(subset=["time", "price"])
                prices = prices[prices["price"] > 0].sort_values("time")
                if prices.empty:
                    continue
                # Yahoo 1M timestamps mark the start of each minute. A bar is
                # complete once its minute has ended plus the safety buffer.
                # This retains the final 15:29 candle after market close.
                evaluation_now = pd.Timestamp.now(tz=IST) - pd.Timedelta(seconds=5)
                completed_1m_prices = prices[
                    (prices["time"] + pd.Timedelta(minutes=1)) <= evaluation_now
                ].copy()
                latest = prices.iloc[-1]
                latest_time = pd.Timestamp(latest["time"]).isoformat(timespec="seconds")
                latest_price = float(latest["price"])
                ticker_events = active[active["yahoo_symbol"].astype(str) == ticker]
                if ticker_events.empty:
                    ticker_events = active[active["symbol"].astype(str) == ticker_map.get(ticker, "")]

                with _memory_connect() as conn:
                    for _, event in ticker_events.iterrows():
                        event_id = int(event["event_id"])
                        signal_price = _safe_num(event.get("signal_price"), 0.0)
                        conn.execute("""UPDATE signal_events SET current_price=?,
                            current_price_time_ist=?,data_status='YAHOO 1M' WHERE event_id=?""",
                            (latest_price, latest_time, event_id))
                        updated += 1
                        # Resolve target/stop from 1M high/low after signal time.
                        stop_price = _safe_num(event.get("stop_price"), np.nan)
                        target_price = _safe_num(event.get("target_price"), np.nan)
                        direction = str(event.get("direction", "")).upper()
                        created = _as_ist_timestamp(event.get("created_at_ist"))
                        signal_stamp = _as_ist_timestamp(event.get("signal_time_ist"))
                        # Main live outcome remains unchanged and is evaluated only while ACTIVE.
                        main_status = str(event.get("status", "ACTIVE")).upper()
                        if main_status == "ACTIVE" and signal_stamp is not None and np.isfinite(stop_price) and np.isfinite(target_price):
                            # Evaluate every completed 1M bar after the signal candle,
                            # including bars before the dashboard captured the event.
                            anchor = signal_stamp
                            # Keep the latest (potentially still-forming) 1M bar
                            # for live price display, but never use it to lock WIN/LOSS.
                            outcome_prices = completed_1m_prices
                            future_bars = outcome_prices[outcome_prices["time"] >= anchor]
                            resolved = None
                            resolved_time = None
                            for _, bar in future_bars.iterrows():
                                hi, lo = float(bar["high"]), float(bar["low"])
                                if direction == "UP":
                                    hit_stop, hit_target = lo <= stop_price, hi >= target_price
                                else:
                                    hit_stop, hit_target = hi >= stop_price, lo <= target_price
                                if hit_stop or hit_target:
                                    # If both levels fall inside one 1M candle, count LOSS conservatively.
                                    resolved = "LOSS" if hit_stop else "WIN"
                                    resolved_time = pd.Timestamp(bar["time"]).isoformat(timespec="seconds")
                                    break
                            if resolved and created is not None and resolved_time is not None:
                                resolved_stamp = _as_ist_timestamp(resolved_time)
                                if resolved_stamp is not None and resolved_stamp <= created:
                                    resolved = "MISSED"  # target/stop already reached before event capture
                            if resolved:
                                conn.execute("UPDATE signal_events SET outcome=?,status=?,outcome_time_ist=? WHERE event_id=? AND outcome='PENDING'",
                                    (resolved, resolved, resolved_time, event_id))
                        # Independent research tracks: each ATR stop gets its own 1.5R target.
                        # Both start from the same entry/time and use completed 1M bars + conservative tie rule.
                        if signal_stamp is not None:
                            outcome_prices = completed_1m_prices
                            research_bars = outcome_prices[outcome_prices["time"] >= signal_stamp]
                            research_specs = (
                                ("5m", _safe_num(event.get("research_stop_5m"), np.nan),
                                 _safe_num(event.get("research_target_5m"), np.nan), str(event.get("research_outcome_5m", ""))),
                                ("15m", _safe_num(event.get("research_stop_15m"), np.nan),
                                 _safe_num(event.get("research_target_15m"), np.nan), str(event.get("research_outcome_15m", ""))),
                            )
                            for tf_label, research_stop, research_target, research_status in research_specs:
                                if (research_status != "PENDING" or not np.isfinite(research_stop)
                                        or research_stop <= 0 or not np.isfinite(research_target) or research_target <= 0):
                                    continue
                                research_result = None
                                research_time = None
                                for _, research_bar in research_bars.iterrows():
                                    r_hi, r_lo = float(research_bar["high"]), float(research_bar["low"])
                                    if direction == "UP":
                                        r_stop_hit, r_target_hit = r_lo <= research_stop, r_hi >= research_target
                                    else:
                                        r_stop_hit, r_target_hit = r_hi >= research_stop, r_lo <= research_target
                                    if r_stop_hit or r_target_hit:
                                        research_result = "LOSS" if r_stop_hit else "WIN"
                                        research_time = pd.Timestamp(research_bar["time"]).isoformat(timespec="seconds")
                                        break
                                if research_result and created is not None and research_time:
                                    research_stamp = _as_ist_timestamp(research_time)
                                    if research_stamp is not None and research_stamp <= created:
                                        research_result = "MISSED"
                                    conn.execute(f"""UPDATE signal_atr_research_outcomes SET
                                        outcome_{tf_label}=?,outcome_{tf_label}_time_ist=?,updated_at_ist=?
                                        WHERE event_id=? AND outcome_{tf_label}='PENDING'""",
                                        (research_result, research_time, datetime.now(IST).isoformat(timespec="seconds"), event_id))
                        if created is None or main_status != "ACTIVE":
                            continue
                        for target in LIVE_TRACKING_MINUTES:
                            target_time = created + pd.Timedelta(minutes=target)
                            if target_time > pd.Timestamp(latest["time"]):
                                continue  # checkpoint has not been reached yet
                            diffs = (prices["time"] - target_time).abs()
                            nearest_idx = diffs.idxmin()
                            if pd.isna(nearest_idx) or float(diffs.loc[nearest_idx].total_seconds()) > 120:
                                continue
                            snap = prices.loc[nearest_idx]
                            snap_price = float(snap["price"])
                            snap_time = pd.Timestamp(snap["time"]).isoformat(timespec="seconds")
                            sign = -1.0 if str(direction).upper() == "DOWN" else 1.0
                            change_pct = (sign * ((snap_price / signal_price) - 1.0) * 100.0
                                          if signal_price > 0 else None)
                            conn.execute("""INSERT OR IGNORE INTO signal_price_snapshots
                                (event_id,elapsed_minutes,price,price_time_ist,change_pct)
                                VALUES (?,?,?,?,?)""",
                                (event_id, int(target), snap_price, snap_time, change_pct))
        return {"updated": updated, "error": None, "symbols": len(tickers)}
    except Exception as exc:
        return {"updated": updated, "error": str(exc)[:300], "symbols": len(tickers)}


def _render_live_volume_expansion_panel():
    """Display completed 5M/15M/1H candles with volume >= 2x prior 20-bar average."""
    st.markdown("#### 🔊 LIVE HIGH VOLUME STOCKS — RVOL ≥ 2.0x")
    vol = _load_volume_expansion_events()
    if vol.empty:
        st.info("2x లేదా అంతకంటే ఎక్కువ Relative Volume ఉన్న completed-candle signals ఇంకా save కాలేదు. Fresh scan run చేయండి.")
        return
    vol = vol.copy()
    vol["Signal Time (IST)"] = pd.to_datetime(vol["signal_time_ist"], errors="coerce", utc=True).dt.tz_convert(IST).dt.strftime("%Y-%m-%d %H:%M:%S IST")
    vol = vol.rename(columns={"symbol":"Stock", "timeframe":"Timeframe", "direction":"Candle Direction",
        "candle_volume":"Candle Volume", "average_volume":"Average Volume (20)",
        "rvol":"RVOL", "last_price":"LTP"})
    vol["Volume Signal"] = np.where(vol["Candle Direction"].eq("BUY"), "BUY VOLUME WATCH", "SELL VOLUME WATCH")
    cols = ["Stock", "Timeframe", "LTP", "Candle Direction", "Candle Volume", "Average Volume (20)", "RVOL", "Volume Signal", "Signal Time (IST)"]
    st.dataframe(vol[cols].head(150), hide_index=True, **_stretch())
    st.caption("Alert threshold: completed candle volume ≥ 2.0 × average of the previous 20 completed candles. RVOL 2.0–2.99x = strong; ≥3x = extreme. Candle-body direction is a watch only, not proof of executed buying/selling.")



def _ensure_lbm_table():
    """Create the additive BIG MOVE + 1H liquidity + sweep event ledger."""
    with _memory_connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS liq_bigmove_events (
            event_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, setup TEXT NOT NULL,
            direction TEXT, move_votes INTEGER, price REAL, liq_side TEXT,
            liq_level REAL, dist_pct REAL, sweep_time_ist TEXT, confirm_time_ist TEXT,
            candle_time_ist TEXT NOT NULL, rvol REAL,
            captured_at_ist TEXT NOT NULL, last_seen_ist TEXT NOT NULL)""")


def _capture_liq_bigmove_events(result, reference_time=None, max_dist=0.5):
    """Save 1H-liquidity + big-move + sweep setups after a fresh 5M close."""
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    _ensure_lbm_table()
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    today = _today_text()
    rows = []
    for _, r in result.iterrows():
        if str(r.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(r.get("Symbol", "") or "").strip()
        candle = _as_ist_timestamp(r.get("5M Candle Close (IST)"))
        if not symbol or candle is None or not _candle_is_recent(candle, 10, now=reference_time):
            continue
        price = _safe_num(r.get("Last Price"), 0.0)
        if price <= 0:
            continue
        t = lambda k: str(r.get(k, "") or "").upper()
        votes = {"UP": 0, "DOWN": 0}
        for s in ("UP", "DOWN"):
            votes[s] += int(t("PRE-BIG Direction") == s and "WATCH" in t("PRE-BIG Status"))
            votes[s] += int(t("Early Compression Direction") == s and "WATCH" in t("Early Compression Status"))
            votes[s] += int(t("Pre-Move Direction") == s and "WATCH" in t("Directional Pre-Move"))
            votes[s] += int(t("Big Move V2 Direction") == s)
            votes[s] += int(t("Advanced Big Move") == "PRE-BIG WATCH" and t("Big Move Direction") == s)
            votes[s] += int(f"IMPULSE BUILDING {s}" in t("Impulse Status"))
        move_dir = ("UP" if votes["UP"] >= 1 and votes["UP"] > votes["DOWN"] else
                    "DOWN" if votes["DOWN"] >= 1 and votes["DOWN"] > votes["UP"] else "")
        buy = _safe_num(r.get("1H Buy-side Liquidity"), np.nan)
        sell = _safe_num(r.get("1H Sell-side Liquidity"), np.nan)
        bd = abs(buy - price) / price * 100 if np.isfinite(buy) else np.inf
        sd = abs(price - sell) / price * 100 if np.isfinite(sell) else np.inf
        side, level, dist = ("BUY-SIDE", buy, bd) if bd <= sd else ("SELL-SIDE", sell, sd)
        early = t("1H→5M Early Signal")
        sweep_time = _as_ist_timestamp(r.get("1H→5M Sweep Candle Time (IST)"))
        confirm_time = _as_ist_timestamp(r.get("1H→5M Confirm Candle Time (IST)"))
        confirmed = t("1H→5M Confirmation") == "CONFIRMED" and t("1H→5M Signal") in ("BUY", "SELL")
        rvol = _safe_num(r.get("5M RVOL"), _safe_num(r.get("5M RVOL SMA20"), 0.0))
        cand = None
        if confirmed and confirm_time is not None and _candle_is_recent(confirm_time, 15, now=reference_time):
            d = "UP" if t("1H→5M Signal") == "BUY" else "DOWN"
            cand = ("SWEEP + 5M CONFIRMED", d, confirm_time, f"{symbol}|CONF|{confirm_time.isoformat()}")
        elif early.startswith(("EARLY BUY", "EARLY SELL")) and sweep_time is not None and _candle_is_recent(sweep_time, 15, now=reference_time):
            d = "UP" if early.startswith("EARLY BUY") else "DOWN"
            cand = ("1H SWEEP — WAIT 5M CONFIRM", d, sweep_time, f"{symbol}|SWEEP|{sweep_time.isoformat()}")
        elif move_dir and dist <= max_dist:
            cand = ("NEAR 1H LIQUIDITY + BIG MOVE WATCH", move_dir, candle, f"{symbol}|NEAR|{move_dir}|{today}")
        if cand is None:
            continue
        setup, d, ev_time, key = cand
        rows.append((key, symbol, setup, d, max(votes.values()), price, side,
                     float(level) if np.isfinite(level) else None,
                     round(float(dist), 3) if np.isfinite(dist) else None,
                     sweep_time.isoformat(timespec="seconds") if sweep_time is not None else None,
                     confirm_time.isoformat(timespec="seconds") if confirm_time is not None else None,
                     ev_time.isoformat(timespec="seconds"), rvol, now_text, now_text))
    if not rows:
        return 0
    with _memory_connect() as conn:
        conn.executemany("""INSERT INTO liq_bigmove_events
            (event_key,symbol,setup,direction,move_votes,price,liq_side,liq_level,dist_pct,
             sweep_time_ist,confirm_time_ist,candle_time_ist,rvol,captured_at_ist,last_seen_ist)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(event_key) DO UPDATE SET price=excluded.price, move_votes=excluded.move_votes,
              dist_pct=excluded.dist_pct, rvol=excluded.rvol, last_seen_ist=excluded.last_seen_ist""", rows)
        conn.execute("DELETE FROM liq_bigmove_events WHERE captured_at_ist < ?",
                     ((pd.Timestamp.now(tz=IST) - pd.Timedelta(days=14)).isoformat(timespec="seconds"),))
    return len(rows)


def _render_liq_bigmove_dashboard():
    """Render today's BIG MOVE + 1H liquidity + sweep watch rows."""
    st.markdown("#### 🎯 BIG MOVE + 1H LIQUIDITY + SWEEP — 5M CLOSE SIGNALS")
    _ensure_lbm_table()
    df = _load_today_table("""SELECT symbol,setup,direction,move_votes,price,liq_side,liq_level,dist_pct,
        sweep_time_ist,confirm_time_ist,candle_time_ist,rvol,last_seen_ist FROM liq_bigmove_events
        WHERE substr(candle_time_ist,1,10)=? ORDER BY candle_time_ist DESC LIMIT 500""", (_today_text(),))
    if df.empty:
        st.info("ఇంకా ఏ stock షరతులకు సరిపోలలేదు. ప్రతి 5M candle close తర్వాత scan పూర్తయ్యాక ఇక్కడ కనిపిస్తాయి.")
        return
    df = df.copy()
    df["Signal Time (IST)"] = _hhmmss(df["candle_time_ist"])
    df["Sweep Time"] = _hhmmss(df["sweep_time_ist"]).fillna("—")
    df["Confirm Time"] = _hhmmss(df["confirm_time_ist"]).fillna("—")
    df["Last Seen"] = _hhmmss(df["last_seen_ist"])
    df["Setup Rank"] = df["setup"].map({"SWEEP + 5M CONFIRMED": 0, "1H SWEEP — WAIT 5M CONFIRM": 1}).fillna(2)
    df = df.sort_values(["Setup Rank", "candle_time_ist"], ascending=[True, False])
    df = df.rename(columns={"symbol": "Stock", "setup": "Setup", "direction": "Big Move",
                            "move_votes": "Votes", "price": "LTP", "liq_side": "1H Side",
                            "liq_level": "1H Level", "dist_pct": "Dist %", "rvol": "RVOL"})
    cols = ["Signal Time (IST)", "Stock", "Setup", "Big Move", "Votes", "LTP", "1H Side",
            "1H Level", "Dist %", "Sweep Time", "Confirm Time", "RVOL", "Last Seen"]
    st.dataframe(df[cols].head(200), hide_index=True, **_stretch())
    st.caption("Signal Time = సంబంధిత 5M candle close సమయం. ఇవి watch setups; entry కోసం 'SWEEP + 5M CONFIRMED' మరియు Final Signal BUY/SELL చూడండి.")


def _render_atr_research_summary():
    """Show independent 5M-ATR and 15M-ATR research outcomes; never affects live signals."""
    _ensure_patch_tables()
    try:
        with _memory_connect() as conn:
            grouped = pd.read_sql_query("""SELECT outcome_5m, outcome_15m, COUNT(*) AS events
                FROM signal_atr_research_outcomes GROUP BY outcome_5m, outcome_15m
                ORDER BY outcome_5m, outcome_15m""", conn)
            detail = pd.read_sql_query("""SELECT
                outcome_5m, COUNT(*) AS events,
                SUM(CASE WHEN outcome_5m='WIN' THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN outcome_5m='LOSS' THEN 1 ELSE 0 END) AS losses
                FROM signal_atr_research_outcomes GROUP BY outcome_5m""", conn)
            detail15 = pd.read_sql_query("""SELECT
                outcome_15m, COUNT(*) AS events,
                SUM(CASE WHEN outcome_15m='WIN' THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN outcome_15m='LOSS' THEN 1 ELSE 0 END) AS losses
                FROM signal_atr_research_outcomes GROUP BY outcome_15m""", conn)
    except Exception as exc:
        st.caption(f"ATR Research metrics unavailable: {str(exc)[:120]}")
        return
    st.markdown("#### 🧪 ATR STOP RESEARCH — INDEPENDENT 1.5R TARGETS")
    if grouped.empty:
        st.info("ATR research outcomes ఇంకా లేవు. కొత్త Final BUY/SELL events capture అయిన తర్వాత ఇక్కడ metrics కనిపిస్తాయి.")
        return
    def _stats(frame, key):
        wins = int(pd.to_numeric(frame.get("wins", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
        losses = int(pd.to_numeric(frame.get("losses", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
        resolved = wins + losses
        rate = (wins / resolved * 100.0) if resolved else None
        def count(label):
            match = frame[frame[key].astype(str).str.upper() == label]
            return int(match["events"].sum()) if not match.empty else 0
        return wins, losses, rate, count("PENDING"), count("EXPIRED"), count("MISSED"), count("UNAVAILABLE"), count("LEGACY_SHARED_TARGET")
    a, b = st.columns(2)
    for col, frame, key, label in ((a, detail, "outcome_5m", "5M ATR"), (b, detail15, "outcome_15m", "15M ATR")):
        wins, losses, rate, pending, expired, missed, unavailable, legacy = _stats(frame, key)
        col.metric(f"{label} Win Rate", f"{rate:.1f}%" if rate is not None else "N/A",
                   f"{wins} WIN / {losses} LOSS")
        col.caption(f"PENDING {pending} • EXPIRED {expired} • MISSED {missed} • UNAVAILABLE {unavailable} • LEGACY {legacy}")
    st.dataframe(grouped.rename(columns={"outcome_5m":"5M ATR Result", "outcome_15m":"15M ATR Result", "events":"Event Count"}),
                 hide_index=True, **_stretch())
    st.caption("Win rate = WIN ÷ (WIN + LOSS). PENDING, EXPIRED, MISSED, UNAVAILABLE and LEGACY_SHARED_TARGET are shown separately and excluded. LEGACY rows were evaluated under the former shared-target experiment. New events use each track's own 1.5R target; same 1M candle touching stop and target is LOSS. The 5M ATR stop is usually tighter and more sensitive to 1M noise; compare it as a separate research experiment, not as proof that the live 15M ATR stop is better or worse. Research only — live Stop Loss / Target / Final BUY/SELL are unchanged.")


def _render_live_dashboard_body():
    """Render dashboard using SQLite; price refresh is throttled by the fragment clock."""
    refresh_result = _refresh_live_signal_prices()
    liquidity_refresh = _refresh_live_liquidity_touches(max_symbols=100)
    events, snapshots = _load_live_signal_events()
    st.subheader("📡 LIVE MARKET DASHBOARD")
    st.caption("Dashboard refresh: 60 seconds • Independent 1M liquidity-touch polling (nearest 100 saved levels) • Full Big Move scan remains separate")
    _render_live_liquidity_touch_monitor(liquidity_refresh)
    _render_liq_bigmove_dashboard()
    if refresh_result.get("error"):
        st.warning(f"Yahoo price update issue: {refresh_result['error']}. Last saved prices are retained and labelled by age.")

    with st.expander("📚 మరిన్ని live boards (Feed, Volume, Liquidity, Pine 15M, ATR)", expanded=False):
        _render_live_stock_boards()
        _render_pine_15m_liquidity_panel()
        _render_atr_research_summary()
    if events.empty:
        cols = st.columns(4)
        for col, label in zip(cols, ("Active Signals", "Fresh Signals", "Breakout Events", "Tracked Stocks")):
            col.metric(label, "0")
        st.info("No signal events saved yet. Run the V18 scanner once; newly detected signals will appear here and remain in SQLite.")
        st.divider()
        return

    now = pd.Timestamp.now(tz=IST)
    events["_created"] = pd.to_datetime(events["created_at_ist"], errors="coerce", utc=True).dt.tz_convert(IST)
    events["_age_min"] = (now - events["_created"]).dt.total_seconds() / 60.0
    events["_age_min"] = events["_age_min"].clip(lower=0)
    events["Signal Age"] = events["_age_min"].map(lambda x: f"{int(x)} min" if pd.notna(x) else "UNKNOWN")
    _raw_chg = np.where(
        pd.to_numeric(events["signal_price"], errors="coerce") > 0,
        (pd.to_numeric(events["current_price"], errors="coerce") /
         pd.to_numeric(events["signal_price"], errors="coerce") - 1.0) * 100.0,
        np.nan,
    )
    _sign = np.where(events["direction"].astype(str).str.upper() == "DOWN", -1.0, 1.0)
    events["Price Change %"] = _raw_chg * _sign  # positive = in favour of the signal
    update_times = pd.to_datetime(events["current_price_time_ist"], errors="coerce", utc=True).dt.tz_convert(IST)
    update_age = (now - update_times).dt.total_seconds() / 60.0
    events["Price Data Status"] = np.where(
        update_times.isna() | pd.to_numeric(events["current_price"], errors="coerce").isna(), "NO DATA",
        np.where(update_age <= 3, "YAHOO UPDATED", np.where(update_age <= 10, "DELAYED", "STALE")),
    )
    # Historical accuracy uses only resolved WIN/LOSS outcomes; PENDING/EXPIRED are excluded.
    resolved = events[events["outcome"].isin(["WIN", "LOSS"])].copy()
    st.markdown("#### 🎯 LIVE SIGNAL ACCURACY — 1:1.5 RISK / REWARD")
    accuracy_types = ["BUY", "SELL"]
    expired_count = int((events["status"].astype(str).str.upper() == "EXPIRED").sum())
    missed_count = int((events["outcome"].astype(str).str.upper() == "MISSED").sum())
    with _memory_connect() as conn:
        missed_confirm_count = _count_missed_confirmations(
            conn, datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds"),
            minutes=15)
    sweep_watch_count = int(events["signal_type"].astype(str).str.upper().isin(["SWEEP UP", "SWEEP DOWN"]).sum())
    acc_cols = st.columns(2)
    for col, label in zip(acc_cols, accuracy_types):
        subset = resolved[resolved["signal_type"].astype(str).str.upper().eq(label)]
        count = len(subset)
        wins = int((subset["outcome"] == "WIN").sum())
        accuracy = (wins / count * 100.0) if count else 0.0
        col.metric(label, f"{accuracy:.1f}%" if count else "N/A", f"{wins}/{count} WIN")
    expired_pct = (expired_count / len(events) * 100.0) if len(events) else 0.0
    st.caption(f"Final BUY/SELL accuracy only: exact BUY/SELL event types; WIN ÷ (WIN + LOSS) × 100. EXPIRED: {expired_count} ({expired_pct:.1f}% of tracked events), shown separately and not treated as losses. MISSED trade captures: {missed_count}. MISSED 1H→5M confirmations: {missed_confirm_count} (aged EARLY WATCH rows with no same-symbol/direction Final BUY/SELL within 15 minutes; 5-minute scan-latency buffer). Sweep-only WATCH events: {sweep_watch_count} (excluded from accuracy). PENDING, EXPIRED, MISSED and data-missing signals are excluded from the win-rate denominator. Same 1-minute candle touching both Target and Stop Loss is conservatively counted as LOSS.")

    active = events[events["status"] == "ACTIVE"].copy()
    fresh = active[active["_age_min"] <= 5].copy()
    breakout_mask = events["signal_type"].astype(str).str.contains(
        "BREAKOUT|BREAKDOWN|BUY CONFIRMED|SELL CONFIRMED", case=False, regex=True
    )
    existing_breakouts = events[breakout_mask].copy()
    cols = st.columns(4)
    cols[0].metric("Active Signals", f"{len(active):,}")
    cols[1].metric("Fresh Signals ≤ 5m", f"{len(fresh):,}")
    cols[2].metric("Breakout / Breakdown Events", f"{len(existing_breakouts):,}")
    cols[3].metric("Tracked Stocks", f"{events['symbol'].nunique():,}")

    display_cols = ["symbol", "signal_type", "signal_price", "stop_price", "target_price",
                    "current_price", "Price Change %", "outcome", "created_at_ist",
                    "Signal Age", "Price Data Status", "status"]
    labels = {"symbol": "Stock", "signal_type": "Signal", "signal_price": "Entry",
              "stop_price": "Stop Loss", "target_price": "Target (1:1.5)",
              "current_price": "Current Price", "outcome": "Result",
              "created_at_ist": "Detected Time (IST)", "status": "Event Status"}
    st.markdown("#### 🔴 LIVE BUY / SELL / SWEEP SIGNALS")
    live_status = events["status"].astype(str).str.upper().isin(["ACTIVE", "WATCH"])
    live_type = events["signal_type"].astype(str).str.upper().str.contains(
        r"^(BUY|SELL|SWEEP UP|SWEEP DOWN)", regex=True, na=False
    )
    live_signal_rows = events[live_status & live_type].copy()
    if live_signal_rows.empty:
        st.caption("ప్రస్తుతం BUY / SELL లేదా WATCH-only SWEEP UP / SWEEP DOWN events లేవు.")
    else:
        st.dataframe(live_signal_rows[display_cols].head(150).rename(columns=labels),
                     hide_index=True, **_stretch())

    st.markdown("#### 🟢 FRESH SIGNALS")
    if fresh.empty:
        st.caption("No signal detected in the last 5 minutes.")
    else:
        st.dataframe(fresh[display_cols].rename(columns=labels).head(100), hide_index=True, **_stretch())

    st.markdown("#### ⚡ EXISTING BREAKOUT / BREAKDOWN STOCKS")
    if existing_breakouts.empty:
        st.caption("No confirmed breakout / breakdown event has been recorded yet.")
    else:
        st.dataframe(existing_breakouts[display_cols].rename(columns=labels).head(150), hide_index=True, **_stretch())

    st.markdown("#### 📈 ALL RECENT SIGNALS + PRICE TRACKING")
    recent = events.head(150).copy()
    if snapshots.empty:
        st.caption("Price snapshots will populate when Yahoo 1M candles become available at the 1/5/10/15/30-minute checkpoints.")
    else:
        snap_view = snapshots[snapshots["event_id"].isin(recent["event_id"])].copy()
        if not snap_view.empty:
            pivot = snap_view.pivot_table(index="event_id", columns="elapsed_minutes", values="price", aggfunc="last")
            pivot.columns = [f"Price +{int(c)}m" for c in pivot.columns]
            recent = recent.merge(pivot, left_on="event_id", right_index=True, how="left")
    track_cols = ["symbol", "signal_type", "signal_price", "stop_price", "target_price",
                  "current_price", "Price Change %", "outcome", "Signal Age", "Price Data Status"] + [c for c in recent.columns if c.startswith("Price +")]
    st.dataframe(recent[track_cols].rename(columns=labels), hide_index=True, **_stretch())

    with st.expander("Signal event detail — candle time and snapshot timestamps"):
        detail_cols = ["symbol", "signal_type", "signal_time_ist", "created_at_ist", "yahoo_symbol",
                       "stop_price", "target_price", "risk_reward", "outcome", "outcome_time_ist", "data_status", "status"]
        st.dataframe(events[detail_cols].head(100), hide_index=True, **_stretch())
        st.caption("Signal candle time is the completed 15M candle timestamp from V18. Detected Time is when this scanner run first recorded the event; 1/5/10/15/30-minute tracking is measured from Detected Time.")
    st.caption(f"Last dashboard refresh: {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')} • Updated event rows: {refresh_result.get('updated', 0)} • Yahoo symbols requested: {refresh_result.get('symbols', 0)}")
    st.divider()


def _render_live_dashboard():
    """One-minute Streamlit fragment; falls back to a normal render on older versions."""
    if hasattr(st, "fragment"):
        @st.fragment(run_every="60s")
        def _live_dashboard_fragment():
            _render_live_dashboard_body()
        _live_dashboard_fragment()
    else:
        st.info("Automatic 60-second dashboard refresh needs Streamlit fragments. Showing the latest saved dashboard data.")
        _render_live_dashboard_body()


def _is_market_hours(now=None):
    """NSE regular-session clock, excluding weekends and configured holidays."""
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    if now.weekday() >= 5 or now.strftime("%Y-%m-%d") in NSE_HOLIDAYS:
        return False
    return (now.hour, now.minute) >= (9, 15) and (now.hour, now.minute) < (15, 30)

def _show_blink_score_table(df, score_col="Best Stock Score", threshold=80, height=None):
    """Fast native Streamlit table with direction and high-score row colours.

    BUY/UP rows are green, SELL/DOWN rows are red. Scores at/above the
    threshold receive stronger colour. Native st.dataframe is used to avoid
    the slow large-HTML-table rendering problem. CSS blinking is not reliably
    supported by Streamlit's dataframe grid renderer.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        st.info("No rows to display.")
        return

    # Pandas Styler requires unique row and column labels. Report builders can
    # overlap selected columns; normalize only this display copy, not scan data.
    display_df = df.copy()
    display_df = display_df.loc[:, ~display_df.columns.duplicated(keep="first")]
    display_df = display_df.loc[~display_df.index.duplicated(keep="first")].reset_index(drop=True)
    direction_cols = [c for c in ("Final Signal", "Action Signal", "Best Stock Side",
                                  "PRE-BIG Direction", "Pre-Move Direction",
                                  "Big Move Direction", "Direction") if c in display_df.columns]

    def _style_rows(row):
        score = pd.to_numeric(pd.Series([row.get(score_col)]), errors="coerce").iloc[0] if score_col in row.index else float("nan")
        # Inspect each column's leading label only. WAIT — reason text may contain
        # BUY/SELL words (e.g. failed checks), which must not colour the row as directional.
        labels = [str(row.get(c, "") or "").strip().upper() for c in direction_cols]
        high_score = pd.notna(score) and float(score) >= float(threshold)
        is_buy = any(
            re.match(r"^(BUY(?:\s+CONFIRMED)?|PRE-BIG BUY|BULLISH|UP(?:\b|\s))", x)
            for x in labels
        )
        is_sell = any(
            re.match(r"^(SELL(?:\s+CONFIRMED)?|PRE-BIG SELL|BEARISH|DOWN(?:\b|\s)|BREAKDOWN)", x)
            or x.startswith("SWEEP UP")
            for x in labels
        )
        # A neutral WAIT/NO DATA row is not directional even if a descriptive
        # action field contains opposite-side diagnostic text.
        leading = [x.split("—", 1)[0].split(":", 1)[0].strip() for x in labels]
        if all(x.startswith(("WAIT", "NO DATA", "NOT QUALIFIED", "REJECT")) for x in leading if x):
            is_buy = is_sell = False

        if is_sell and high_score:
            style = "background-color: #991b1b; color: #ffffff; font-weight: 700;"
        elif is_sell:
            style = "background-color: #fee2e2; color: #7f1d1d;"
        elif is_buy and high_score:
            style = "background-color: #166534; color: #ffffff; font-weight: 700;"
        elif is_buy:
            style = "background-color: #dcfce7; color: #14532d;"
        elif high_score:
            style = "background-color: #fef3c7; color: #78350f; font-weight: 700;"
        else:
            return [""] * len(row)

        styles = [style] * len(row)
        if score_col in row.index and high_score:
            styles[list(row.index).index(score_col)] += " text-align: center; font-weight: 800;"
        return styles

    try:
        styled_df = display_df.style.apply(_style_rows, axis=1)
        st.dataframe(styled_df, hide_index=True, height=height, **_stretch())
    except (KeyError, ValueError, TypeError) as exc:
        # Styling is cosmetic; a Styler incompatibility must not crash scanner.
        try:
            st.warning(f"Score-table styling skipped; showing the plain table. ({type(exc).__name__})")
            st.dataframe(display_df, hide_index=True, height=height, **_stretch())
        except Exception:
            st.dataframe(display_df, hide_index=True, **_stretch())


def _stretch():
    try:
        major, minor = (int(x) for x in st.__version__.split(".")[:2])
        if (major, minor) >= (1, 49):
            return {"width": "stretch"}
    except Exception:
        pass
    return {"use_container_width": True}


def _normalise_symbols(values):
    if values is None:
        return []
    if isinstance(values, pd.DataFrame):
        for col in ("symbol", "Symbol", "tradingsymbol"):
            if col in values.columns:
                values = values[col].dropna().astype(str).tolist()
                break
        else:
            return []
    if isinstance(values, dict):
        values = values.get("symbols", values.get("data", []))
    if isinstance(values, str):
        values = [values]
    result, seen = [], set()
    for item in values:
        if isinstance(item, dict):
            item = (item.get("symbol") or item.get("Symbol")
                    or item.get("tradingsymbol"))
        if item:
            symbol = str(item).strip()
            if symbol and symbol not in seen:
                seen.add(symbol)
                result.append(symbol)
    return result


def _clean_base(symbol):
    value = str(symbol).strip().upper()
    for prefix in ("NSE:", "BSE:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    for suffix in ("-INDEX", "-EQ", "-BE", "_EQ"):
        if value.endswith(suffix):
            value = value[:-len(suffix)]
    return value


def _is_index_symbol(symbol):
    raw = str(symbol).upper()
    if raw.endswith("-INDEX"):
        return True
    return _clean_base(symbol).split("_")[0] in INDEX_NAMES


def _to_yahoo_symbol(symbol):
    value = _clean_base(symbol)
    if value.endswith((".NS", ".BO")):
        return value
    return f"{value}.NS"


def _flatten_single_ticker_columns(df):
    """Flatten columns only after ticker extraction; keep OHLCV labels."""
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        # For a single ticker, select the level containing standard OHLCV names.
        wanted = {"open", "high", "low", "close", "volume"}
        chosen = None
        for level in range(out.columns.nlevels):
            vals = {str(x).strip().lower() for x in out.columns.get_level_values(level)}
            if len(wanted.intersection(vals)) >= 4:
                chosen = level
                break
        if chosen is None:
            return pd.DataFrame()
        out.columns = out.columns.get_level_values(chosen)
    out.columns = [str(c).strip().capitalize() for c in out.columns]
    return out


def _closed_candles(df, minutes):
    """
    Clean one ticker's OHLCV data and retain only completed NSE-session bars.
    Regular bars must end by 15:30. The final 15-minute partial interval is
    excluded from the 60M feed so its low volume cannot distort 60M indicators.
    """
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame()

    out = _flatten_single_ticker_columns(df)
    if out.empty:
        return pd.DataFrame()
    if "Time" not in out.columns:
        out["Time"] = out.index

    out["Time"] = pd.to_datetime(out["Time"], errors="coerce")
    out = out.dropna(subset=["Time"]).copy()
    if out.empty:
        return pd.DataFrame()

    try:
        if out["Time"].dt.tz is None:
            out["Time"] = out["Time"].dt.tz_localize(
                IST, ambiguous="NaT", nonexistent="shift_forward"
            )
        else:
            out["Time"] = out["Time"].dt.tz_convert(IST)
    except (TypeError, AttributeError, ValueError):
        return pd.DataFrame()

    out = out.dropna(subset=["Time"]).sort_values("Time")
    out = out.drop_duplicates(subset=["Time"], keep="last").copy()

    required = ["Open", "High", "Low", "Close", "Volume"]
    if any(c not in out.columns for c in required):
        return pd.DataFrame()
    for col in required:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=required).copy()

    # Reject malformed candles, zero/negative prices and negative volume.
    max_oc = out[["Open", "Close"]].max(axis=1)
    min_oc = out[["Open", "Close"]].min(axis=1)
    valid_ohlc = (
        (out["Open"] > 0) & (out["High"] > 0) &
        (out["Low"] > 0) & (out["Close"] > 0) &
        (out["High"] >= max_oc) & (out["Low"] <= min_oc) &
        (out["High"] >= out["Low"]) & (out["Volume"] >= 0)
    )
    out = out.loc[valid_ohlc].copy()
    if out.empty:
        return pd.DataFrame()

    now = pd.Timestamp.now(tz=IST)
    tod = out["Time"] - out["Time"].dt.normalize()
    session_start = tod >= SESSION_OPEN
    session_before_close = tod < SESSION_CLOSE
    same_day_end = out["Time"] + pd.to_timedelta(minutes, unit="m")

    # A 15:15-starting 60M bar contains only 15 minutes of trading volume.
    # Exclude it rather than comparing it with full 60M bars (distorted RVOL).
    final_partial_60m = (minutes == 60) & (tod == pd.Timedelta(hours=15, minutes=15))
    session_end = out["Time"].dt.normalize() + SESSION_CLOSE
    valid_end = (same_day_end <= session_end) & (~final_partial_60m)
    # Yahoo can update the just-closed bar a few seconds after its nominal end.
    # Keep a 5-second safety buffer before treating any interval as completed.
    completed = same_day_end <= (now - pd.Timedelta(seconds=5))

    out = out.loc[session_start & session_before_close & valid_end & completed].copy()
    return out.reset_index(drop=True)


def _download_yahoo_batch_cached(tickers_tuple, interval, period):
    key = ("yahoo_batch", tuple(tickers_tuple), str(interval), str(period))
    cached = _ttl_cache_get(key, 180)
    if cached is not None:
        return cached
    if yf is None:
        raise RuntimeError("yfinance is not installed. Add yfinance>=0.2.50.")
    with _YF_LOCK:
        data = yf.download(
            tickers=list(tickers_tuple), period=period, interval=interval,
            auto_adjust=False, actions=False, progress=False, threads=8,
            group_by="ticker", timeout=20,
        )
    if data is None or data.empty:
        raise RuntimeError(f"Yahoo returned no data for {interval}.")
    _ttl_cache_set(key, data)
    return data.copy(deep=True)


def _yahoo_is_healthy():
    """Probe Yahoo directly; deliberately bypass the normal 180-second batch cache."""
    if yf is None:
        return False
    try:
        with _YF_LOCK:
            data = yf.download(
                "RELIANCE.NS", period="5d", interval="5m",
                auto_adjust=False, actions=False, progress=False,
                threads=False, timeout=10,
            )
        return isinstance(data, pd.DataFrame) and not data.empty
    except Exception:
        return False

def _extract_one_ticker(batch_df, ticker):
    if batch_df is None or batch_df.empty:
        return pd.DataFrame()
    if not isinstance(batch_df.columns, pd.MultiIndex):
        return batch_df.copy()
    target = ticker.upper()
    for level in range(batch_df.columns.nlevels):
        values = batch_df.columns.get_level_values(level).unique()
        for value in values:
            if str(value).upper() == target:
                try:
                    part = batch_df.xs(value, axis=1, level=level, drop_level=True)
                    return _flatten_single_ticker_columns(part)
                except Exception:
                    continue
    return pd.DataFrame()


def _safe_num(value, default=0.0):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def _slot_volume_baseline(df, fallback, min_obs=5, max_days=10):
    """Average prior-session volume at the same clock slot; fall back to rolling average."""
    try:
        if df is None or df.empty or not {"Time", "Volume"}.issubset(df.columns):
            return fallback
        times = pd.to_datetime(df["Time"], errors="coerce")
        latest = times.iloc[-1]
        if pd.isna(latest):
            return fallback
        mask = ((times.dt.hour == latest.hour) & (times.dt.minute == latest.minute)
                & (times.dt.date < latest.date()))
        vols = pd.to_numeric(df.loc[mask, "Volume"], errors="coerce").dropna().tail(max_days)
        if len(vols) >= min_obs and float(vols.mean()) > 0:
            return float(vols.mean())
    except Exception:
        pass
    return fallback


def _rsi(close, period=14):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    value = 100 - (100 / (1 + rs))
    value = value.where(~((loss == 0) & (gain > 0)), 100.0)
    return value.where(~((loss == 0) & (gain == 0)), 50.0)


def _vwap_last_session(df):
    if df.empty:
        return np.nan
    x = df.copy()
    x["_date"] = x["Time"].dt.date
    x = x[x["_date"] == x["_date"].iloc[-1]]
    typical = (x["High"] + x["Low"] + x["Close"]) / 3
    volume = x["Volume"].clip(lower=0)
    total = volume.sum()
    if total <= 0:
        return np.nan
    return _safe_num((typical * volume).sum() / total, np.nan)


def _agent_result(direction="WAIT", score=0, reason="No clear setup"):
    return {"direction": direction, "score": int(score), "reason": reason}


def _liquidity_levels_and_sweeps(df, lookback=30, timeframe_minutes=15):
    """Detect liquidity levels and confirmed sweeps with their candle-close times in IST."""
    empty = {
        "Buy-side Liquidity": None, "Sell-side Liquidity": None,
        "Buy-side Liquidity Time (IST)": None, "Sell-side Liquidity Time (IST)": None,
        "Equal High Liquidity": "NO", "Equal Low Liquidity": "NO",
        "Upside Sweep": "NO", "Downside Sweep": "NO",
        "Upside Sweep Time (IST)": None, "Downside Sweep Time (IST)": None,
        "Liquidity Sweep Detail": "NO DATA",
        "Candle Volume": None, "Average Volume 20": None, "RVOL": None,
        "Volume Signal": "NO DATA", "Candle Direction": "WAIT",
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if (df is None or not isinstance(df, pd.DataFrame) or not required.issubset(df.columns)
            or len(df) < max(lookback + 1, 25)):
        return empty
    d = df.tail(lookback + 1).reset_index(drop=True)
    prior, last = d.iloc[:-1], d.iloc[-1]
    highs = prior["High"].astype(float).to_numpy()
    lows = prior["Low"].astype(float).to_numpy()
    close_prev = float(prior["Close"].iloc[-1])
    close_now = _safe_num(last["Close"])
    swing_highs, swing_lows = [], []
    for i in range(1, len(prior)-1):
        if highs[i] >= highs[i-1] and highs[i] > highs[i+1]:
            swing_highs.append((i, highs[i]))
        if lows[i] <= lows[i-1] and lows[i] < lows[i+1]:
            swing_lows.append((i, lows[i]))
    above = [x for x in swing_highs if x[1] > close_prev]
    below = [x for x in swing_lows if x[1] < close_prev]
    if above:
        buy_idx, buy_liq = min(above, key=lambda item: item[1])      # nearest swing high above price
    elif swing_highs:
        buy_idx, buy_liq = max(swing_highs, key=lambda item: item[1])
    else:
        buy_idx = int(np.argmax(highs)); buy_liq = float(highs[buy_idx])
    if below:
        sell_idx, sell_liq = max(below, key=lambda item: item[1])    # nearest swing low below price
    elif swing_lows:
        sell_idx, sell_liq = min(swing_lows, key=lambda item: item[1])
    else:
        sell_idx = int(np.argmin(lows)); sell_liq = float(lows[sell_idx])
    # FIX 3: ATR-based tolerance (0.15 x ATR14) with a 0.03% price floor
    _pc = prior["Close"].astype(float).shift(1)
    _tr = pd.concat([
        (prior["High"] - prior["Low"]).astype(float),
        (prior["High"].astype(float) - _pc).abs(),
        (prior["Low"].astype(float) - _pc).abs(),
    ], axis=1).max(axis=1)
    _atr = _safe_num(_tr.tail(14).mean(), 0.0)
    eq_tol = max(0.15 * _atr, abs(close_prev) * 0.0003, 1e-9)
    equal_high = any(abs(a[1]-b[1]) <= eq_tol for i, a in enumerate(swing_highs) for b in swing_highs[i+1:])
    equal_low = any(abs(a[1]-b[1]) <= eq_tol for i, a in enumerate(swing_lows) for b in swing_lows[i+1:])
    high, low = _safe_num(last["High"]), _safe_num(last["Low"])
    opn = _safe_num(last["Open"])
    span = max(high-low, 1e-9)
    upper_wick, lower_wick = high-max(opn, close_now), min(opn, close_now)-low
    vol_avg = _safe_num(prior["Volume"].tail(20).mean(), 0.0)
    # Use full cached history so same-time slots from prior sessions are available.
    vol_avg = _slot_volume_baseline(df, vol_avg)
    rvol = _safe_num(last["Volume"] / vol_avg, 0.0) if vol_avg > 0 else 0.0
    candle_volume = _safe_num(last["Volume"], 0.0)
    candle_direction = "BUY" if close_now > opn else "SELL" if close_now < opn else "NEUTRAL"
    volume_signal = (
        "HIGH VOLUME BUY" if rvol >= BIG_VOL_RVOL_MIN and candle_direction == "BUY" else
        "HIGH VOLUME SELL" if rvol >= BIG_VOL_RVOL_MIN and candle_direction == "SELL" else
        f"BELOW {BIG_VOL_RVOL_MIN:.1f}X THRESHOLD"
    )
    upside = bool(high > buy_liq and close_now < buy_liq and upper_wick/span >= .30
                  and close_now < opn and rvol >= 1.05)
    downside = bool(low < sell_liq and close_now > sell_liq and lower_wick/span >= .30
                    and close_now > opn and rvol >= 1.05)

    def _close_time(value):
        try:
            ts = pd.Timestamp(value)
            ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
            if timeframe_minutes == 60 and ts.hour == 15 and ts.minute == 15:
                ts = ts.normalize() + SESSION_CLOSE
            else:
                ts += pd.Timedelta(minutes=int(timeframe_minutes))
            return ts.strftime("%Y-%m-%d %H:%M:%S IST")
        except Exception:
            return None

    buy_time = _close_time(prior["Time"].iloc[buy_idx])
    sell_time = _close_time(prior["Time"].iloc[sell_idx])
    trigger_time = _close_time(last["Time"])
    if upside and downside:
        detail = "BOTH-SIDE SWEEP — WAIT FOR NEXT CANDLE"
    elif upside:
        detail = "SWEEP UP: BUY-SIDE LIQUIDITY TAKEN; BEARISH REJECTION"
    elif downside:
        detail = "SWEEP DOWN: SELL-SIDE LIQUIDITY TAKEN; BULLISH REJECTION"
    else:
        detail = "NO CONFIRMED SWEEP"
    return {
        "Buy-side Liquidity": round(buy_liq, 2), "Sell-side Liquidity": round(sell_liq, 2),
        "Buy-side Liquidity Time (IST)": buy_time, "Sell-side Liquidity Time (IST)": sell_time,
        "Equal High Liquidity": "YES" if equal_high else "NO",
        "Equal Low Liquidity": "YES" if equal_low else "NO",
        "Upside Sweep": "YES" if upside else "NO", "Downside Sweep": "YES" if downside else "NO",
        "Upside Sweep Time (IST)": trigger_time if upside else None,
        "Downside Sweep Time (IST)": trigger_time if downside else None,
        "Liquidity Sweep Detail": detail,
        "Candle Volume": round(candle_volume, 2),
        "Average Volume 20": round(vol_avg, 2) if vol_avg > 0 else None,
        "RVOL": round(rvol, 2),
        "Volume Signal": volume_signal,
        "Candle Direction": candle_direction,
    }


def _pine_15m_liquidity_engine(df, pivot_len=5, atr_len=14, equal_atr_tolerance=0.15, reference_time=None):
    """Pine-style 15M liquidity engine with today's completed-candle sweeps.

    Pivot levels may originate on an earlier session and remain valid. Sweep
    timestamps are emitted only for completed 15M candles dated today (IST).
    A pivot becomes usable only after its right-hand confirmation candle closes;
    the same confirmation candle is never reused as a sweep candle.
    """
    empty = {
        "Pine 15M Buy-side Liquidity": None, "Pine 15M Sell-side Liquidity": None,
        "Pine 15M Buy Level Time (IST)": None, "Pine 15M Sell Level Time (IST)": None,
        "Pine 15M Buy Pivot Confirmed (IST)": None, "Pine 15M Sell Pivot Confirmed (IST)": None,
        "Pine 15M Equal High": "NO", "Pine 15M Equal Low": "NO",
        "Pine 15M Buy-side Swept": "NO", "Pine 15M Sell-side Swept": "NO",
        "Pine 15M Buy-side Sweep Time (IST)": None, "Pine 15M Sell-side Sweep Time (IST)": None,
        "Pine 15M Sweep Detail": "NO DATA", "Pine 15M Signal Status": "NO DATA",
        "Pine 15M Candle Volume": None, "Pine 15M Average Volume 20": None,
        "Pine 15M RVOL": None,
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if not isinstance(df, pd.DataFrame) or not required.issubset(df.columns):
        return empty

    now = _as_ist_timestamp(reference_time) or pd.Timestamp.now(tz=IST)
    today = now.date()
    d = df[["Time", "Open", "High", "Low", "Close", "Volume"]].copy()
    d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
    for col in ("Open", "High", "Low", "Close", "Volume"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna().sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
    if d.empty:
        return empty

    # Normalize candle timestamps to IST and discard any still-open 15M candle.
    def as_ist(value):
        ts = pd.Timestamp(value)
        return ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)

    d["_time_ist"] = d["Time"].map(as_ist)
    d["_close_ist"] = d["_time_ist"] + pd.Timedelta(minutes=15)
    d = d[d["_close_ist"] <= now].reset_index(drop=True)
    if d.empty:
        return empty

    min_pivot_bars = 2 * pivot_len + 1
    if len(d) < min_pivot_bars:
        out = dict(empty)
        out["Pine 15M Signal Status"] = f"NEED {min_pivot_bars} COMPLETED 15M CANDLES FOR PIVOT; HAVE {len(d)}"
        return out

    prev_close = d["Close"].shift(1)
    tr = pd.concat([(d["High"]-d["Low"]), (d["High"]-prev_close).abs(),
                    (d["Low"]-prev_close).abs()], axis=1).max(axis=1)
    atr_series = tr.ewm(alpha=1.0/atr_len, adjust=False, min_periods=atr_len).mean()
    atr_now = _safe_num(atr_series.iloc[-1], 0.0)

    piv_hi, piv_lo = [], []
    highs, lows = d["High"].to_numpy(float), d["Low"].to_numpy(float)
    for center in range(pivot_len, len(d)-pivot_len):
        left_h, right_h = highs[center-pivot_len:center], highs[center+1:center+pivot_len+1]
        left_l, right_l = lows[center-pivot_len:center], lows[center+1:center+pivot_len+1]
        if highs[center] >= np.max(left_h) and highs[center] > np.max(right_h):
            piv_hi.append((center, float(highs[center]), center+pivot_len))
        if lows[center] <= np.min(left_l) and lows[center] < np.min(right_l):
            piv_lo.append((center, float(lows[center]), center+pivot_len))

    last_hi = piv_hi[-1] if piv_hi else None
    prev_hi = piv_hi[-2] if len(piv_hi) >= 2 else None
    last_lo = piv_lo[-1] if piv_lo else None
    prev_lo = piv_lo[-2] if len(piv_lo) >= 2 else None

    # Replay candles chronologically. Track the latest confirmed, not-yet-swept
    # pivot on each side so a sweep earlier today is not missed by a later scan.
    hi_by_confirm = {}
    lo_by_confirm = {}
    for p in piv_hi:
        hi_by_confirm.setdefault(p[2], []).append(p)
    for p in piv_lo:
        lo_by_confirm.setdefault(p[2], []).append(p)
    active_hi = active_lo = None
    today_buy_sweep = today_sell_sweep = None
    for i in range(len(d)):
        # Confirmation candle must have closed before a later candle can sweep it.
        for p in hi_by_confirm.get(i-1, []):
            active_hi = {"pivot": p, "used": False}
        for p in lo_by_confirm.get(i-1, []):
            active_lo = {"pivot": p, "used": False}
        row = d.iloc[i]
        opn_i, high_i, low_i, close_i = (_safe_num(row[k]) for k in ("Open", "High", "Low", "Close"))
        body_i = abs(close_i-opn_i)
        upper_i = high_i-max(opn_i, close_i)
        lower_i = min(opn_i, close_i)-low_i
        stamp_i = row["_time_ist"]
        if stamp_i.date() != today:
            continue
        if active_hi and not active_hi["used"]:
            level_hi = active_hi["pivot"][1]
            if high_i > level_hi and close_i < level_hi and upper_i > body_i:
                today_buy_sweep = (level_hi, row["_close_ist"])
                active_hi["used"] = True
        if active_lo and not active_lo["used"]:
            level_lo = active_lo["pivot"][1]
            if low_i < level_lo and close_i > level_lo and lower_i > body_i:
                today_sell_sweep = (level_lo, row["_close_ist"])
                active_lo["used"] = True

    last = d.iloc[-1]
    opn, high, low, close = (_safe_num(last[k]) for k in ("Open", "High", "Low", "Close"))
    vol_avg = _safe_num(d["Volume"].iloc[-21:-1].mean(), 0.0) if len(d) >= 21 else 0.0
    candle_vol = _safe_num(last["Volume"], 0.0)
    rvol = candle_vol/vol_avg if vol_avg > 0 else 0.0

    def fmt_time(value, close_bar=False):
        try:
            ts = as_ist(value)
            if close_bar:
                ts += pd.Timedelta(minutes=15)
            return ts.strftime("%Y-%m-%d %H:%M:%S IST")
        except Exception:
            return None

    buy_swept = today_buy_sweep is not None
    sell_swept = today_sell_sweep is not None
    eq_tol = atr_now * float(equal_atr_tolerance)
    equal_high = bool(last_hi and prev_hi and abs(last_hi[1]-prev_hi[1]) <= eq_tol)
    equal_low = bool(last_lo and prev_lo and abs(last_lo[1]-prev_lo[1]) <= eq_tol)
    if buy_swept and sell_swept:
        detail = "TODAY BOTH-SIDE SWEEP — WAIT FOR NEXT CANDLE"
    elif buy_swept:
        detail = "TODAY BUY-SIDE LIQUIDITY SWEPT — BEARISH REJECTION"
    elif sell_swept:
        detail = "TODAY SELL-SIDE LIQUIDITY SWEPT — BULLISH REJECTION"
    else:
        detail = "NO SWEEP TODAY"

    return {
        "Pine 15M Buy-side Liquidity": round(last_hi[1], 2) if last_hi else None,
        "Pine 15M Sell-side Liquidity": round(last_lo[1], 2) if last_lo else None,
        "Pine 15M Buy Level Time (IST)": fmt_time(d["_time_ist"].iloc[last_hi[0]]) if last_hi else None,
        "Pine 15M Sell Level Time (IST)": fmt_time(d["_time_ist"].iloc[last_lo[0]]) if last_lo else None,
        "Pine 15M Buy Pivot Confirmed (IST)": fmt_time(d["_time_ist"].iloc[last_hi[2]], True) if last_hi else None,
        "Pine 15M Sell Pivot Confirmed (IST)": fmt_time(d["_time_ist"].iloc[last_lo[2]], True) if last_lo else None,
        "Pine 15M Equal High": "YES" if equal_high else "NO",
        "Pine 15M Equal Low": "YES" if equal_low else "NO",
        "Pine 15M Buy-side Swept": "YES" if buy_swept else "NO",
        "Pine 15M Sell-side Swept": "YES" if sell_swept else "NO",
        "Pine 15M Buy-side Sweep Time (IST)": fmt_time(today_buy_sweep[1]) if today_buy_sweep else None,
        "Pine 15M Sell-side Sweep Time (IST)": fmt_time(today_sell_sweep[1]) if today_sell_sweep else None,
        "Pine 15M Sweep Detail": detail,
        "Pine 15M Signal Status": "CONFIRMED SWEEP TODAY" if (buy_swept or sell_swept) else "LEVEL WATCH — NO SWEEP TODAY",
        "Pine 15M Candle Volume": round(candle_vol, 2),
        "Pine 15M Average Volume 20": round(vol_avg, 2) if vol_avg > 0 else None,
        "Pine 15M RVOL": round(rvol, 2),
    }


def _capture_pine_15m_liquidity_events(result, reference_time=None):
    """Save Pine-style 15M levels and sweeps with separate pivot/confirm/sweep times."""
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    now = _as_ist_timestamp(reference_time) or pd.Timestamp.now(tz=IST)
    captured = now.isoformat(timespec="seconds")
    rows = []
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "")).strip()
        if not symbol:
            continue
        specs = [
            ("BUY-SIDE LEVEL", "Pine 15M Buy-side Liquidity", "Pine 15M Buy Level Time (IST)", "Pine 15M Buy Pivot Confirmed (IST)", None, "BUY"),
            ("SELL-SIDE LEVEL", "Pine 15M Sell-side Liquidity", "Pine 15M Sell Level Time (IST)", "Pine 15M Sell Pivot Confirmed (IST)", None, "SELL"),
            ("BUY-SIDE SWEEP", "Pine 15M Buy-side Liquidity", "Pine 15M Buy Level Time (IST)", "Pine 15M Buy Pivot Confirmed (IST)", "Pine 15M Buy-side Sweep Time (IST)", "DOWN"),
            ("SELL-SIDE SWEEP", "Pine 15M Sell-side Liquidity", "Pine 15M Sell Level Time (IST)", "Pine 15M Sell Pivot Confirmed (IST)", "Pine 15M Sell-side Sweep Time (IST)", "UP"),
        ]
        for event_type, level_col, level_time_col, confirm_col, sweep_col, direction in specs:
            if sweep_col and str(row.get(sweep_col, "NO")).upper() != "YES":
                continue
            level = _safe_num(row.get(level_col), np.nan)
            level_time = _as_ist_timestamp(row.get(level_time_col))
            confirmed = _as_ist_timestamp(row.get(confirm_col))
            sweep_time = _as_ist_timestamp(row.get(sweep_col)) if sweep_col else None
            event_time = sweep_time if sweep_col else confirmed
            if not np.isfinite(level) or level_time is None or confirmed is None or event_time is None:
                continue
            # Keep only today's completed 15M sweep events; prior-day liquidity levels remain valid.
            if sweep_col and (sweep_time is None or sweep_time.date() != now.date()):
                continue
            key_time = sweep_time.isoformat(timespec="seconds") if sweep_col else level_time.isoformat(timespec="seconds")
            event_key = f"{symbol}|{event_type}|{key_time}|{level:.6f}"
            rows.append((event_key, symbol, event_type, direction, float(level),
                         level_time.isoformat(timespec="seconds"), confirmed.isoformat(timespec="seconds"),
                         sweep_time.isoformat(timespec="seconds") if sweep_time is not None else None,
                         captured, "CONFIRMED SWEEP" if sweep_col else "LEVEL WATCH"))
    if not rows:
        return 0
    with _memory_connect() as conn:
        before = conn.total_changes
        conn.executemany("""INSERT OR IGNORE INTO pine_15m_liquidity_events
            (event_key,symbol,event_type,direction,level,level_time_ist,confirmed_time_ist,
             sweep_time_ist,captured_at_ist,status) VALUES (?,?,?,?,?,?,?,?,?,?)""", rows)
        return conn.total_changes-before


def _render_pine_15m_liquidity_panel():
    """Dedicated board: never mix pivot time with sweep candle time."""
    st.markdown("#### 💧 PINE-MATCHED 15M LIQUIDITY — LEVEL / CONFIRM / SWEEP TIMES")
    try:
        with _memory_connect() as conn:
            df = pd.read_sql_query("""SELECT symbol,event_type,direction,level,level_time_ist,
                confirmed_time_ist,sweep_time_ist,captured_at_ist,status
                FROM pine_15m_liquidity_events
                WHERE event_type NOT LIKE '%SWEEP%' OR substr(sweep_time_ist,1,10)=?
                ORDER BY captured_at_ist DESC LIMIT 500""", conn, params=(_today_text(),))
    except Exception as exc:
        st.warning(f"15M Liquidity ledger unavailable: {exc}")
        return
    if df.empty:
        st.info("Pine-compatible 15M Liquidity events ఇంకా లేవు. Completed 15M candles scan అయిన తర్వాత కనిపిస్తాయి.")
        return
    for col in ("level_time_ist", "confirmed_time_ist", "sweep_time_ist", "captured_at_ist"):
        parsed = pd.to_datetime(df[col], errors="coerce", utc=True).dt.tz_convert(IST)
        df[col.replace("_ist", " (IST)")] = parsed.dt.strftime("%H:%M:%S").fillna("—")
    now = pd.Timestamp.now(tz=IST)
    sweep_stamps = pd.to_datetime(df["sweep_time_ist"], errors="coerce", utc=True).dt.tz_convert(IST)
    age = (now-sweep_stamps).dt.total_seconds()/60.0
    df["Signal Age (min)"] = age.round(1)
    df["Freshness"] = np.where(sweep_stamps.isna(), "LEVEL WATCH", np.where(age <= 15, "FRESH", "EXPIRED"))
    view = df.rename(columns={"symbol":"Stock", "event_type":"Event", "direction":"Bias", "level":"Liquidity Level"})
    cols = ["Stock", "Event", "Bias", "Liquidity Level", "level_time (IST)", "confirmed_time (IST)",
            "sweep_time (IST)", "captured_at (IST)", "Signal Age (min)", "Freshness"]
    # The generated display labels above are based on source column names.
    cols = [c for c in cols if c in view.columns]
    st.dataframe(view[cols].head(250), hide_index=True, **_stretch())
    st.caption("Level Time = original pivot candle; Confirmed Time = confirmation candle close; Sweep Time = today's actual completed 15M sweep candle close only. Prior-day liquidity levels may remain active. A level WATCH is not a BUY/SELL entry.")


def _breakout_breakdown_signal(df, lookback=20):
    """Require a completed candle close beyond the previous range with participation."""
    empty = {"Breakout Signal": "WAIT", "Breakout Level": None,
             "Breakdown Level": None, "Breakout Reason": "Insufficient completed candles"}
    required = {"Open", "High", "Low", "Close", "Volume"}
    if (df is None or not isinstance(df, pd.DataFrame)
            or not required.issubset(df.columns)
            or not isinstance(lookback, int) or lookback < 2
            or len(df) < lookback + 1):
        return empty
    # Exactly `lookback` completed candles form the reference range and the
    # latest completed candle is the trigger: lookback + 1 bars in total.
    d = df.tail(lookback + 1).reset_index(drop=True)
    base, last = d.iloc[-(lookback+1):-1], d.iloc[-1]
    resistance, support = _safe_num(base["High"].max(), np.nan), _safe_num(base["Low"].min(), np.nan)
    o, h, l, c = (_safe_num(last[k]) for k in ("Open", "High", "Low", "Close"))
    span = max(h-l, 1e-9)
    body = abs(c-o)/span
    close_loc = (c-l)/span
    avg_vol = _safe_num(base["Volume"].tail(20).mean(), 0.0)
    rvol = _safe_num(last["Volume"]/avg_vol, 0.0) if avg_vol > 0 else 0.0
    if c > resistance and c > o and body >= .55 and close_loc >= .75 and rvol >= 1.5:
        sig, reason = "BREAKOUT", f"Completed close above swing resistance {resistance:.2f}; body {body:.0%}; RVOL {rvol:.2f}x"
    elif c < support and c < o and body >= .55 and close_loc <= .25 and rvol >= 1.5:
        sig, reason = "BREAKDOWN", f"Completed close below swing support {support:.2f}; body {body:.0%}; RVOL {rvol:.2f}x"
    else:
        sig, reason = "WAIT", f"No confirmed range break; body {body:.0%}; RVOL {rvol:.2f}x"
    return {"Breakout Signal": sig, "Breakout Level": round(resistance, 2),
            "Breakdown Level": round(support, 2), "Breakout Reason": reason}


def _multi_tf_breakout(frames):
    """A single timeframe trigger is provisional; require 2/3 aligned TFs for confirmation."""
    checks = {tf: _breakout_breakdown_signal(frames.get(tf, pd.DataFrame())) for tf in TIMEFRAMES}
    ups = sum(v["Breakout Signal"] == "BREAKOUT" for v in checks.values())
    dns = sum(v["Breakout Signal"] == "BREAKDOWN" for v in checks.values())
    if ups >= 2 and dns == 0:
        signal = "BREAKOUT CONFIRMED"
    elif dns >= 2 and ups == 0:
        signal = "BREAKDOWN CONFIRMED"
    elif ups or dns:
        signal = "PROVISIONAL — WAIT"
    else:
        signal = "WAIT"
    return {"Multi-TF Breakout": signal,
            "5M Breakout": checks["5M"]["Breakout Signal"],
            "15M Breakout": checks["15M"]["Breakout Signal"],
            "1H Breakout": checks["1H"]["Breakout Signal"]}


def _breakout_retest_confirmation(df, direction, lookback=20, scan=6, tol=0.003):
    """Confirm a retest only when price tests the level zone and closes on its valid side."""
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if (df is None or not isinstance(df, pd.DataFrame)
            or not required.issubset(df.columns)
            or not isinstance(lookback, int) or lookback < 2
            or not isinstance(scan, int) or scan < 1
            or not np.isfinite(tol) or tol < 0):
        return "WAIT — NO RETEST DATA"
    if direction not in ("UP", "DOWN"):
        return "WAIT — INVALID DIRECTION"
    try:
        d = df.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        n = len(d)
        if n < lookback + 2:
            return "WAIT — NO RETEST DATA"
        for col in ("Open", "High", "Low", "Close", "Volume"):
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).reset_index(drop=True)
        n = len(d)
        if n < lookback + 2:
            return "WAIT — NO RETEST DATA"

        first_k = max(lookback, n - scan - 2)
        for k in range(n - 2, first_k - 1, -1):
            prior = d.iloc[k-lookback:k]
            candle = d.iloc[k]
            after = d.iloc[k+1:]
            if after.empty:
                continue
            up_level = float(prior["High"].max())
            down_level = float(prior["Low"].min())
            span = max(float(candle["High"])-float(candle["Low"]), 1e-9)
            body_ratio = abs(float(candle["Close"])-float(candle["Open"])) / span
            prior_vol = float(prior["Volume"].mean())
            breakout_rvol = float(candle["Volume"])/prior_vol if prior_vol > 0 else 0.0
            strong_break = body_ratio >= 0.55 and breakout_rvol >= 1.5

            if direction == "UP" and float(candle["Close"]) > up_level and strong_break:
                # The retest low must stay within the tolerance band around
                # resistance; a deep loss of the level is not a successful retest.
                touched = (
                    (after["Low"] <= up_level * (1 + tol))
                    & (after["Low"] >= up_level * (1 - tol))
                    & (after["Close"] > up_level)
                ).any()
                held = float(d["Close"].iloc[-1]) > up_level
                return "RETEST HELD" if touched and held else "WAIT — RETEST NOT CONFIRMED"

            if direction == "DOWN" and float(candle["Close"]) < down_level and strong_break:
                # The retest high must stay within the tolerance band around
                # support; a strong reclaim above support invalidates rejection.
                touched = (
                    (after["High"] >= down_level * (1 - tol))
                    & (after["High"] <= down_level * (1 + tol))
                    & (after["Close"] < down_level)
                ).any()
                held = float(d["Close"].iloc[-1]) < down_level
                return "RETEST REJECTED" if touched and held else "WAIT — RETEST NOT CONFIRMED"
        return "WAIT — NO RECENT BREAKOUT"
    except Exception:
        return "WAIT — RETEST DATA ERROR"


def _last_session_close(now=None, minutes=None):
    """Latest expected weekday close; 60M data excludes the 15:15 partial bar."""
    now = pd.Timestamp(now if now is not None else pd.Timestamp.now(tz=IST))
    now = now.tz_localize(IST) if now.tzinfo is None else now.tz_convert(IST)
    day = now.normalize()
    if now.weekday() >= 5:
        day -= pd.Timedelta(days=now.weekday() - 4)
    elif now.time() < pd.Timestamp("09:15").time():
        day -= pd.Timedelta(days=1)
    while day.weekday() >= 5 or day.strftime("%Y-%m-%d") in NSE_HOLIDAYS:
        day -= pd.Timedelta(days=1)
    expected_close = pd.Timedelta(hours=15, minutes=15) if minutes == 60 else SESSION_CLOSE
    return day + expected_close


def _cached_candles_are_fresh(frame, minutes, now=None):
    """Use cached bars until the next interval could have completed; tolerate Yahoo delay."""
    if frame is None or frame.empty or "Time" not in frame.columns:
        return False
    now = pd.Timestamp(now if now is not None else pd.Timestamp.now(tz=IST))
    now = now.tz_localize(IST) if now.tzinfo is None else now.tz_convert(IST)
    try:
        last = pd.Timestamp(frame["Time"].iloc[-1])
        last = last.tz_localize(IST) if last.tzinfo is None else last.tz_convert(IST)
        close_time = (last.normalize() + SESSION_CLOSE
                      if minutes == 60 and last.hour == 15 and last.minute == 15
                      else last + pd.Timedelta(minutes=minutes))
        # During the opening interval, no new completed candle exists yet.
        open_time = now.normalize() + pd.Timedelta(hours=9, minutes=15)
        if open_time <= now < open_time + pd.Timedelta(minutes=minutes):
            previous_close = _last_session_close(now.normalize() + pd.Timedelta(hours=9), minutes=minutes)
            return close_time >= previous_close - pd.Timedelta(minutes=1)
        if minutes == 60 and pd.Timestamp("09:15").time() <= now.time() < pd.Timestamp("10:15").time():
            previous_close = _last_session_close(now.normalize() + pd.Timedelta(hours=9), minutes=60)
            return close_time >= previous_close - pd.Timedelta(minutes=1)
        if not _is_market_hours(now.to_pydatetime()):
            return close_time >= (_last_session_close(now, minutes=minutes) - pd.Timedelta(minutes=1))
        age = (now - close_time).total_seconds() / 60.0
        return -1.0 <= age < float(minutes)
    except Exception:
        return False

def _run_17_agents(df, timeframe=None):
    """17 deterministic OHLCV rule engines; scores are not probabilities."""
    if df is None or len(df) < 30:
        return {n: _agent_result("NO DATA", 0, "Need 30 completed candles")
                for n in AGENT_NAMES}

    d = df.copy().reset_index(drop=True)
    o, h, l, c, v = (d[k].astype(float) for k in
                     ("Open", "High", "Low", "Close", "Volume"))
    last = _safe_num(c.iloc[-1])
    if last <= 0:
        return {n: _agent_result("NO DATA", 0, "Invalid last close") for n in AGENT_NAMES}

    ema9, ema21, ema50 = (c.ewm(span=p, adjust=False).mean() for p in (9, 21, 50))
    rsi = _rsi(c)
    avg_vol = _safe_num(v.shift(1).rolling(20, min_periods=10).mean().iloc[-1])
    if str(timeframe).upper() == "1H" and "Time" in d.columns:
        try:
            times = pd.to_datetime(d["Time"], errors="coerce")
            latest = times.iloc[-1]
            same_slot = (
                (times.dt.hour == latest.hour) &
                (times.dt.minute == latest.minute) &
                (times.dt.date < latest.date())
            )
            slot_volumes = pd.to_numeric(v[same_slot], errors="coerce").dropna().tail(10)
            # Require several historical same-slot observations; otherwise use the
            # ordinary rolling baseline rather than a noisy one-day comparison.
            if len(slot_volumes) >= 3:
                avg_vol = _safe_num(slot_volumes.mean(), avg_vol)
        except Exception:
            pass
    rvol = _safe_num(v.iloc[-1] / avg_vol) if avg_vol > 0 else 0.0
    result = {}

    recent = d.iloc[-10:]
    range_pct = (_safe_num(recent["High"].max()) - _safe_num(recent["Low"].min())) / last * 100
    range_limit = {"5M": 1.5, "15M": 3.0, "1H": 5.0}.get(str(timeframe).upper(), 1.5)
    span = max(_safe_num(h.iloc[-1] - l.iloc[-1]), 1e-9)
    close_loc = (last - _safe_num(l.iloc[-1])) / span

    result["Accumulation"] = (
        _agent_result("BUY", 1, "Tight range; close near candle high")
        if range_pct <= range_limit and close_loc >= .65 and last >= _safe_num(c.iloc[-5])
        else _agent_result()
    )
    result["Distribution"] = (
        _agent_result("SELL", -1, "Tight range; close near candle low")
        if range_pct <= range_limit and close_loc <= .35 and last <= _safe_num(c.iloc[-5])
        else _agent_result()
    )

    prior_high, prior_low = _safe_num(h.iloc[-11:-1].max()), _safe_num(l.iloc[-11:-1].min())
    if _safe_num(h.iloc[-1]) > prior_high and last < prior_high:
        result["Liquidity Sweep"] = _agent_result("SELL", -2, "Swept prior highs; closed back below")
    elif _safe_num(l.iloc[-1]) < prior_low and last > prior_low:
        result["Liquidity Sweep"] = _agent_result("BUY", 2, "Swept prior lows; closed back above")
    else:
        result["Liquidity Sweep"] = _agent_result("WAIT", 0, "No confirmed 10-candle sweep")

    candle_change = _safe_num(c.iloc[-1] - o.iloc[-1])
    if rvol >= 1.8 and candle_change > 0:
        result["Volume Expansion"] = _agent_result("BUY", 2, f"RVOL {rvol:.2f}x; bullish candle")
    elif rvol >= 1.8 and candle_change < 0:
        result["Volume Expansion"] = _agent_result("SELL", -2, f"RVOL {rvol:.2f}x; bearish candle")
    else:
        result["Volume Expansion"] = _agent_result("WAIT", 0, f"RVOL {rvol:.2f}x; no directional expansion")

    vwap = _vwap_last_session(d)
    session_bar_count = len(d)
    if str(timeframe).upper() == "1H" and "Time" in d.columns:
        try:
            latest_date = pd.to_datetime(d["Time"].iloc[-1]).date()
            session_bar_count = int((pd.to_datetime(d["Time"]).dt.date == latest_date).sum())
        except Exception:
            session_bar_count = 0
    if str(timeframe).upper() == "1H" and session_bar_count < 2:
        result["VWAP"] = _agent_result("WAIT", 0, "1H session VWAP warm-up; need at least 2 completed bars")
    elif pd.notna(vwap) and last > vwap * 1.001:
        result["VWAP"] = _agent_result("BUY", 1, f"Above session VWAP ({vwap:.2f})")
    elif pd.notna(vwap) and last < vwap * .999:
        result["VWAP"] = _agent_result("SELL", -1, f"Below session VWAP ({vwap:.2f})")
    else:
        result["VWAP"] = _agent_result("WAIT", 0, "Near VWAP or volume unavailable")

    if ema9.iloc[-1] > ema21.iloc[-1] and last > ema50.iloc[-1]:
        result["EMA Trend"] = _agent_result("BUY", 2, "EMA9 > EMA21; price > EMA50")
    elif ema9.iloc[-1] < ema21.iloc[-1] and last < ema50.iloc[-1]:
        result["EMA Trend"] = _agent_result("SELL", -2, "EMA9 < EMA21; price < EMA50")
    else:
        result["EMA Trend"] = _agent_result("WAIT", 0, "EMA trend mixed")

    rsi_now = _safe_num(rsi.iloc[-1], 50)
    result["RSI Momentum"] = (
        _agent_result("BUY", 1, f"RSI bullish ({rsi_now:.1f})") if rsi_now >= 55 else
        _agent_result("SELL", -1, f"RSI bearish ({rsi_now:.1f})") if rsi_now <= 45 else
        _agent_result("WAIT", 0, f"RSI neutral ({rsi_now:.1f})")
    )

    if _safe_num(l.iloc[-1]) > _safe_num(h.iloc[-3]):
        result["Fair Value Gap"] = _agent_result("BUY", 1, "Bullish three-candle FVG")
    elif _safe_num(h.iloc[-1]) < _safe_num(l.iloc[-3]):
        result["Fair Value Gap"] = _agent_result("SELL", -1, "Bearish three-candle FVG")
    else:
        result["Fair Value Gap"] = _agent_result("WAIT", 0, "No fresh three-candle FVG")

    old, new = d.iloc[-10:-5], d.iloc[-5:]
    old_hi, new_hi = _safe_num(old["High"].max()), _safe_num(new["High"].max())
    old_lo, new_lo = _safe_num(old["Low"].min()), _safe_num(new["Low"].min())
    result["HH/HL Structure"] = (
        _agent_result("BUY", 2, "Recent window: higher high and higher low")
        if new_hi > old_hi and new_lo > old_lo else _agent_result("WAIT", 0, "HH/HL not confirmed")
    )
    result["LH/LL Structure"] = (
        _agent_result("SELL", -2, "Recent window: lower high and lower low")
        if new_hi < old_hi and new_lo < old_lo else _agent_result("WAIT", 0, "LH/LL not confirmed")
    )

    recent_range = _safe_num(h.iloc[-8:].max() - l.iloc[-8:].min())
    prior_range = _safe_num(h.iloc[-20:-8].max() - l.iloc[-20:-8].min())
    contraction = prior_range > 0 and recent_range < prior_range * .70
    near_high = last >= _safe_num(h.iloc[-8:].max()) * .995
    near_low = last <= _safe_num(l.iloc[-8:].min()) * 1.005
    if contraction and rvol >= 1.2 and near_high:
        result["Pre-Big Movement"] = _agent_result("PRE-BIG BUY", 2, "Range contraction + RVOL; near range high")
    elif contraction and rvol >= 1.2 and near_low:
        result["Pre-Big Movement"] = _agent_result("PRE-BIG SELL", -2, "Range contraction + RVOL; near range low")
    else:
        result["Pre-Big Movement"] = _agent_result("WAIT", 0, "Pre-movement conditions not aligned")

    prev_o, prev_c = _safe_num(o.iloc[-2]), _safe_num(c.iloc[-2])
    last_o, last_c = _safe_num(o.iloc[-1]), _safe_num(c.iloc[-1])
    last_h, last_l = _safe_num(h.iloc[-1]), _safe_num(l.iloc[-1])
    body = abs(last_c - last_o)
    candle_range = max(last_h - last_l, 1e-9)
    upper_wick = last_h - max(last_o, last_c)
    lower_wick = min(last_o, last_c) - last_l
    bullish_engulf = prev_c < prev_o and last_c > last_o and last_o <= prev_c and last_c >= prev_o
    bearish_engulf = prev_c > prev_o and last_c < last_o and last_o >= prev_c and last_c <= prev_o
    hammer = lower_wick >= max(body * 2, candle_range * .45) and upper_wick <= candle_range * .25
    star = upper_wick >= max(body * 2, candle_range * .45) and lower_wick <= candle_range * .25
    resistance, support = _safe_num(h.iloc[-21:-1].max()), _safe_num(l.iloc[-21:-1].min())
    if bullish_engulf or (hammer and last_c > last_o):
        result["Chart Pattern"] = _agent_result("BUY", 2, "Bullish engulfing / hammer")
    elif bearish_engulf or (star and last_c < last_o):
        result["Chart Pattern"] = _agent_result("SELL", -2, "Bearish engulfing / shooting star")
    elif last_c > resistance and rvol >= 1.2:
        result["Chart Pattern"] = _agent_result("BUY", 2, "20-candle resistance break with volume")
    elif last_c < support and rvol >= 1.2:
        result["Chart Pattern"] = _agent_result("SELL", -2, "20-candle support break with volume")
    else:
        result["Chart Pattern"] = _agent_result("WAIT", 0, "No confirmed pattern / volume-backed break")

    # Five additional completed-candle agents.
    # 13) Volume Analysis: relative volume and directional volume balance.
    vol_avg = v.shift(1).rolling(20, min_periods=10).mean()
    vol_rvol = _safe_num(v.iloc[-1] / vol_avg.iloc[-1]) if pd.notna(vol_avg.iloc[-1]) and vol_avg.iloc[-1] > 0 else 0.0
    up_volume = _safe_num(v.iloc[-5:][c.iloc[-5:] >= o.iloc[-5:]].sum())
    down_volume = _safe_num(v.iloc[-5:][c.iloc[-5:] < o.iloc[-5:]].sum())
    volume_total = up_volume + down_volume
    volume_balance = (up_volume - down_volume) / volume_total if volume_total > 0 else 0.0
    if vol_rvol >= 1.5 and volume_balance >= 0.20:
        result["Volume Analysis"] = _agent_result("BUY", 2, f"Positive volume balance; RVOL {vol_rvol:.2f}x")
    elif vol_rvol >= 1.5 and volume_balance <= -0.20:
        result["Volume Analysis"] = _agent_result("SELL", -2, f"Negative volume balance; RVOL {vol_rvol:.2f}x")
    else:
        result["Volume Analysis"] = _agent_result("WAIT", 0, f"Volume not directional; RVOL {vol_rvol:.2f}x")

    # 14) SMC: completed close beyond the previous 10-candle structure.
    smc_high = _safe_num(h.iloc[-11:-1].max())
    smc_low = _safe_num(l.iloc[-11:-1].min())
    prior_trend_up = _safe_num(c.iloc[-6]) > _safe_num(c.iloc[-11])
    prior_trend_down = _safe_num(c.iloc[-6]) < _safe_num(c.iloc[-11])
    if last > smc_high:
        label = "Bullish CHoCH/BOS" if prior_trend_down else "Bullish BOS"
        result["SMC Structure"] = _agent_result("BUY", 2, f"{label}: close above prior structure")
    elif last < smc_low:
        label = "Bearish CHoCH/BOS" if prior_trend_up else "Bearish BOS"
        result["SMC Structure"] = _agent_result("SELL", -2, f"{label}: close below prior structure")
    else:
        result["SMC Structure"] = _agent_result("WAIT", 0, "No completed structure break")

    # 15) Order Block: identify a recent opposing candle and check retest.
    ob_window = d.iloc[-11:-1]
    bullish_ob = None
    bearish_ob = None
    # An opposing candle is an OB candidate only if a later displacement closes
    # beyond the candidate window structure; then price must return to that zone.
    for pos in range(len(ob_window) - 1, -1, -1):
        candidate = ob_window.iloc[pos]
        later = d.iloc[-(len(ob_window)-pos):]
        if later.empty:
            continue
        if candidate["Close"] < candidate["Open"] and later["Close"].max() > candidate["High"]:
            bullish_ob = (float(candidate["Low"]), float(candidate["High"]))
            break
    for pos in range(len(ob_window) - 1, -1, -1):
        candidate = ob_window.iloc[pos]
        later = d.iloc[-(len(ob_window)-pos):]
        if later.empty:
            continue
        if candidate["Close"] > candidate["Open"] and later["Close"].min() < candidate["Low"]:
            bearish_ob = (float(candidate["Low"]), float(candidate["High"]))
            break
    bullish_retest = bullish_ob is not None and bullish_ob[0] <= last <= bullish_ob[1] * 1.003
    bearish_retest = bearish_ob is not None and bearish_ob[0] * 0.997 <= last <= bearish_ob[1]
    bullish_confirm = bullish_retest and last >= _safe_num(o.iloc[-1])
    bearish_confirm = bearish_retest and last <= _safe_num(o.iloc[-1])
    if bullish_confirm and bearish_confirm:
        result["Order Block"] = _agent_result("WAIT", 0, "Conflicting bullish and bearish OB zones")
    elif bullish_confirm:
        result["Order Block"] = _agent_result("BUY", 2, f"Displacement-confirmed bullish OB retest {bullish_ob[0]:.2f}-{bullish_ob[1]:.2f}")
    elif bearish_confirm:
        result["Order Block"] = _agent_result("SELL", -2, f"Displacement-confirmed bearish OB retest {bearish_ob[0]:.2f}-{bearish_ob[1]:.2f}")
    else:
        result["Order Block"] = _agent_result("WAIT", 0, "No displacement-confirmed order-block retest")

    # 16) Buy/Sell Pressure: candle close location plus directional volume.
    pressure_close = (last - _safe_num(l.iloc[-1])) / span
    pressure_score = (pressure_close - 0.5) * 2 + volume_balance
    if pressure_score >= 0.65:
        result["Buy/Sell Pressure"] = _agent_result("BUY", 2, f"Buying pressure dominant ({pressure_score:.2f})")
    elif pressure_score <= -0.65:
        result["Buy/Sell Pressure"] = _agent_result("SELL", -2, f"Selling pressure dominant ({pressure_score:.2f})")
    else:
        result["Buy/Sell Pressure"] = _agent_result("WAIT", 0, f"Pressure balanced ({pressure_score:.2f})")

    # 17) Momentum Divergence: compare recent price extremes with RSI windows.
    rsi_series = _rsi(c)
    old_low_slice, new_low_slice = l.iloc[-10:-5], l.iloc[-5:]
    old_high_slice, new_high_slice = h.iloc[-10:-5], h.iloc[-5:]
    old_low_idx, new_low_idx = old_low_slice.idxmin(), new_low_slice.idxmin()
    old_high_idx, new_high_idx = old_high_slice.idxmax(), new_high_slice.idxmax()
    old_price_low, new_price_low = _safe_num(l.loc[old_low_idx]), _safe_num(l.loc[new_low_idx])
    old_price_high, new_price_high = _safe_num(h.loc[old_high_idx]), _safe_num(h.loc[new_high_idx])
    old_rsi_low, new_rsi_low = _safe_num(rsi_series.loc[old_low_idx], 50), _safe_num(rsi_series.loc[new_low_idx], 50)
    old_rsi_high, new_rsi_high = _safe_num(rsi_series.loc[old_high_idx], 50), _safe_num(rsi_series.loc[new_high_idx], 50)
    if new_price_low < old_price_low and new_rsi_low > old_rsi_low + 2:
        result["Momentum Divergence"] = _agent_result("BUY", 1, "Possible bullish RSI divergence at price swing lows")
    elif new_price_high > old_price_high and new_rsi_high < old_rsi_high - 2:
        result["Momentum Divergence"] = _agent_result("SELL", -1, "Possible bearish RSI divergence at price swing highs")
    else:
        result["Momentum Divergence"] = _agent_result("WAIT", 0, "No clear regular RSI divergence")

    return result


# News is contextual headline keyword scoring, not an AI model or standalone signal.
# Verb forms are listed explicitly (jumps/jumped/surges...) because the patterns are
# wrapped in \b...\b; a bare "jump" would not match "jumps".
_POSITIVE = [
    r"profits? (?:rises?|rose|jumps?|jumped|surges?|surged|increases?|increased|up|grow(?:s|ing)?)",
    r"revenue (?:rises?|rose|jumps?|jumped|surges?|surged|increases?|increased|up|grow(?:s|ing)?)",
    r"growth (?:accelerates?|improves?|strengthens?|surges?)",
    r"(?:analyst|brokerage) (?:upgrades?|raises? rating)",
    r"upgraded to (?:buy|overweight|outperform)",
    r"order wins?", r"regulatory approval", r"record (?:profit|revenue|orders?|highs?)",
    r"share buyback", r"dividend (?:increase|hike|announced)", r"strong results",
    r"beats? (?:market|street|analyst|estimates?|expectations?)",
    r"debt reduced", r"margin expansion", r"capacity expansion", r"positive outlook",
]
_NEGATIVE = [
    r"net loss(?:es)?",
    r"profits? (?:falls?|fell|declines?|declined|drops?|dropped|down|slumps?)",
    r"revenue (?:falls?|fell|declines?|declined|drops?|dropped|down|slumps?)",
    r"downgrad(?:e|ed|es)",
    r"fraud", r"default(?:s|ed)?", r"(?:regulatory|investigation) probe",
    r"ban(?:s|ned)?", r"penalt(?:y|ies)", r"resignation", r"weak results",
    r"misses? (?:market|street|analyst|estimates?|expectations?)",
    r"debt (?:default|restructuring|crisis)", r"guidance cut", r"margin contraction",
    r"promoter pledge", r"insolvency", r"accounting irregularit(?:y|ies)",
]
_POS_RE = [re.compile(r"\b" + p + r"\b") for p in _POSITIVE]
_NEG_RE = [re.compile(r"\b" + p + r"\b") for p in _NEGATIVE]


def _fetch_yahoo_news_cached(yahoo_symbol):
    key = ("yahoo_news", str(yahoo_symbol).upper())
    cached = _ttl_cache_get(key, 300)
    if cached is not None:
        return cached
    if yf is None:
        return []
    try:
        with _YF_LOCK:
            raw = yf.Ticker(yahoo_symbol).news or []
        cleaned = []
        for item in raw[:8]:
            if not isinstance(item, dict):
                continue
            content = item.get("content", item)
            if not isinstance(content, dict):
                content = item
            title = content.get("title") or item.get("title") or ""
            provider = content.get("provider")
            publisher = provider.get("displayName", "") if isinstance(provider, dict) else content.get("publisher", "")
            pub = content.get("pubDate") or item.get("providerPublishTime")
            try:
                published = pd.Timestamp(pub) if isinstance(pub, str) else (
                    pd.to_datetime(pub, unit="s", errors="coerce") if pub else pd.NaT
                )
            except Exception:
                published = pd.NaT
            if title:
                cleaned.append({"title": str(title), "publisher": str(publisher), "published": published})
        _ttl_cache_set(key, cleaned)
        return cleaned
    except Exception:
        return []


def _news_agent(yahoo_symbol):
    items = _fetch_yahoo_news_cached(yahoo_symbol)
    if not items:
        return {"direction": "NO NEWS", "score": 0, "reason": "No usable Yahoo headlines"}
    now = pd.Timestamp.now(tz="UTC")
    total, ages, titles = 0, [], []
    for item in items:
        # Normalize Yahoo headline punctuation/HTML before phrase matching. Keep
        # phrase boundaries so e.g. "upgrade" does not match "downgrade".
        headline = str(item.get("title", "")).lower()
        headline = re.sub(r"<[^>]+>", " ", headline)
        headline = re.sub(r"&(?:amp|nbsp|quot);", " ", headline)
        headline = re.sub(r"[^a-z0-9%+.-]+", " ", headline)
        headline = re.sub(r"\s+", " ", headline).strip()
        positive_hits = sum(bool(p.search(headline)) for p in _POS_RE)
        negative_hits = sum(bool(p.search(headline)) for p in _NEG_RE)
        score = positive_hits - negative_hits
        published = item.get("published")
        age = None
        if published is not None and not pd.isna(published):
            stamp = pd.Timestamp(published)
            stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
            age = max(0.0, (now - stamp).total_seconds() / 3600)
            ages.append(age)
        if age is not None and age > 48:
            score = 0
        total += score
        titles.append(item["title"][:110])
    direction = "POSITIVE NEWS" if total > 0 else "NEGATIVE NEWS" if total < 0 else "NEUTRAL NEWS"
    age_text = f"; newest item {min(ages):.1f}h old" if ages else ""
    return {"direction": direction, "score": 1 if total > 0 else -1 if total < 0 else 0,
            "reason": f"Keyword headline context{age_text}: " + " | ".join(titles[:3])}


def _analyse_timeframe(df, timeframe=None):
    agents = _run_17_agents(df, timeframe=timeframe)
    score = int(sum(x["score"] for x in agents.values()))
    buy_votes = sum(x["direction"] in ("BUY", "PRE-BIG BUY") for x in agents.values())
    sell_votes = sum(x["direction"] in ("SELL", "PRE-BIG SELL") for x in agents.values())
    valid = sum(x["direction"] != "NO DATA" for x in agents.values())
    if valid < 8:
        direction = "NO DATA"
    elif score >= 7 and buy_votes >= 4 and buy_votes >= sell_votes + 3:
        direction = "BUY"
    elif score <= -7 and sell_votes >= 4 and sell_votes >= buy_votes + 3:
        direction = "SELL"
    else:
        direction = "WAIT"
    has_data = df is not None and not df.empty and "Close" in df.columns
    close = round(_safe_num(df["Close"].iloc[-1]), 2) if has_data else None
    rsi_value = round(_safe_num(_rsi(df["Close"].astype(float)).iloc[-1]), 2) if has_data and len(df) >= 15 else None
    return {"direction": direction, "score": score, "agents": agents,
            "close": close, "rsi": rsi_value, "candles": len(df) if has_data else 0}


def _prebig_5m_analysis(df):
    """5M same-session compression + volume watch; requires 13 completed candles today."""
    empty = {
        "PRE-BIG Status": "NO DATA", "PRE-BIG Direction": "WAIT",
        "PRE-BIG Score": 0, "PRE-BIG Candles": 0,
        "PRE-BIG Range High": None, "PRE-BIG Range Low": None,
        "PRE-BIG Range Width %": None, "PRE-BIG Volume Build %": None,
        "PRE-BIG RVOL": None, "PRE-BIG Trigger": None,
        "PRE-BIG Signal Time (IST)": None,
        "PRE-BIG Reason": "Need at least 13 completed 5M candles today",
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if df is None or not isinstance(df, pd.DataFrame) or not required.issubset(df.columns):
        return empty
    full = df.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
    if full.empty:
        return empty
    latest_day = pd.Timestamp(full["Time"].iloc[-1]).date()
    same_session = full[pd.to_datetime(full["Time"]).dt.date == latest_day].reset_index(drop=True)
    candle_count = len(same_session)
    if candle_count < 13:
        warm = empty.copy()
        warm["PRE-BIG Status"] = "WAIT — SESSION WARM-UP"
        warm["PRE-BIG Reason"] = f"Need 13 same-session 5M candles; have {candle_count}"
        warm["PRE-BIG Candles"] = candle_count
        return warm

    session_vwap = _vwap_last_session(same_session)
    base = same_session.iloc[-13:-1].copy()  # 12 same-day base candles
    last = same_session.iloc[-1]
    hi = _safe_num(base["High"].max(), np.nan)
    lo = _safe_num(base["Low"].min(), np.nan)
    width = hi - lo
    close = _safe_num(last["Close"], np.nan)
    if not np.isfinite(hi) or not np.isfinite(lo) or width <= 0 or close <= 0:
        return empty
    width_pct = width / close * 100.0

    # Compare only with today's earlier candles. Before 25 same-session bars,
    # use a volatility-aware absolute compression cap instead of yesterday's range.
    if candle_count >= 25:
        prior = same_session.iloc[-25:-13]
        prior_width = _safe_num(prior["High"].max() - prior["Low"].min(), 0.0)
        compression = prior_width > 0 and width <= prior_width * 0.70
        compression_reason = "same-session relative contraction"
    else:
        h = same_session["High"].astype(float)
        l = same_session["Low"].astype(float)
        c = same_session["Close"].astype(float)
        prev_c = c.shift(1)
        tr = pd.concat([(h-l), (h-prev_c).abs(), (l-prev_c).abs()], axis=1).max(axis=1)
        atr5 = _safe_num(tr.tail(14).mean(), 0.0)
        compression = width_pct <= 0.8 or (atr5 > 0 and width <= 2.5 * atr5)
        compression_reason = f"absolute early-session cap (width {width_pct:.2f}%, ATR5 {atr5:.3f})"

    vol_early = _safe_num(base["Volume"].iloc[:9].mean(), 0.0)
    vol_recent = _safe_num(base["Volume"].iloc[-3:].mean(), 0.0)
    volume_build = vol_recent / vol_early if vol_early > 0 else 0.0
    avg20 = _safe_num(same_session.iloc[:-1]["Volume"].tail(20).mean(), 0.0)
    last_vol = _safe_num(last["Volume"], 0.0)
    rvol = last_vol / avg20 if avg20 > 0 else 0.0
    base_close = _safe_num(base["Close"].iloc[-1], close)
    vwap = _safe_num(session_vwap, np.nan)
    recent_lows = base["Low"].astype(float).tail(4).to_numpy()
    recent_highs = base["High"].astype(float).tail(4).to_numpy()
    higher_lows = len(recent_lows) >= 3 and recent_lows[-1] >= recent_lows[0]
    lower_highs = len(recent_highs) >= 3 and recent_highs[-1] <= recent_highs[0]
    upper_zone = base_close >= lo + width * 0.65
    lower_zone = base_close <= lo + width * 0.35
    vwap_bull = np.isfinite(vwap) and base_close >= vwap
    vwap_bear = np.isfinite(vwap) and base_close <= vwap
    o, h, l, c = (_safe_num(last[k]) for k in ("Open", "High", "Low", "Close"))
    span = max(h-l, 1e-9)
    body = abs(c-o) / span
    close_loc = (c-l) / span
    breakout_up = c > hi and c > o and body >= 0.55 and close_loc >= 0.75 and rvol >= 1.5
    breakout_dn = c < lo and c < o and body >= 0.55 and close_loc <= 0.25 and rvol >= 1.5
    score = 30 if compression else 0
    score += 25 if volume_build >= 1.30 else 15 if volume_build >= 1.15 else 0
    score += 20 if rvol >= 1.50 else 10 if rvol >= 1.20 else 0
    bull_points = int(upper_zone) + int(higher_lows) + int(vwap_bull)
    bear_points = int(lower_zone) + int(lower_highs) + int(vwap_bear)
    score += 25 if max(bull_points, bear_points) >= 2 else 10 if max(bull_points, bear_points) == 1 else 0

    # Do not call an already-escaped price a PRE-BIG watch.
    if c > hi or c < lo:
        if breakout_up:
            status, direction, reason, trigger = "BULLISH BREAKOUT CONFIRMED", "UP", "Completed 5M close above compressed range with strong body and RVOL", round(hi, 2)
            score = max(score, 85)
        elif breakout_dn:
            status, direction, reason, trigger = "BEARISH BREAKDOWN CONFIRMED", "DOWN", "Completed 5M close below compressed range with strong body and RVOL", round(lo, 2)
            score = max(score, 85)
        else:
            status, direction, reason, trigger = "MOVE ALREADY STARTED — NO PRE-BIG WATCH", "WAIT", "Latest completed close is outside the base range but lacks breakout confirmation", None
    elif compression and volume_build >= 1.30 and rvol >= 1.20 and bull_points >= 2:
        status, direction, reason, trigger = "PRE-BIG BULLISH WATCH", "UP", f"12-bar same-session compression + rising volume + bullish alignment; {compression_reason}", round(hi, 2)
    elif compression and volume_build >= 1.30 and rvol >= 1.20 and bear_points >= 2:
        status, direction, reason, trigger = "PRE-BIG BEARISH WATCH", "DOWN", f"12-bar same-session compression + rising volume + bearish alignment; {compression_reason}", round(lo, 2)
    else:
        status, direction, reason, trigger = "WAIT", "WAIT", f"Compression, volume and directional conditions are not aligned; {compression_reason}", None
    return {
        "PRE-BIG Status": status, "PRE-BIG Direction": direction,
        "PRE-BIG Score": int(min(100, score)), "PRE-BIG Candles": candle_count,
        "PRE-BIG Range High": round(hi, 2), "PRE-BIG Range Low": round(lo, 2),
        "PRE-BIG Range Width %": round(width_pct, 3),
        "PRE-BIG Volume Build %": round((volume_build-1)*100, 1),
        "PRE-BIG RVOL": round(rvol, 2), "PRE-BIG Trigger": trigger,
        "PRE-BIG Signal Time (IST)": (
            _last_candle_close_time(same_session, 5)
            if status in ("PRE-BIG BULLISH WATCH", "PRE-BIG BEARISH WATCH",
                          "BULLISH BREAKOUT CONFIRMED", "BEARISH BREAKDOWN CONFIRMED")
            else None
        ),
        "PRE-BIG Reason": reason,
    }

def _advanced_big_movement_analysis(frame_5m, frame_15m=None, frame_1h=None):
    """Rule-based big-move context; screening score is not probability."""
    empty = {
        "Advanced Big Move": "WAIT", "Big Move Direction": "WAIT",
        "Big Move Score": 0, "False Breakout Risk": "UNKNOWN",
        "Breakout Retest Status": "NOT TESTED", "Momentum Continuation": "UNKNOWN",
        "5M Retest Check": "NO DATA", "15M Trend Check": "NO DATA",
        "Big Move Range High": None, "Big Move Range Low": None,
        "Big Move RVOL": None, "Big Move Reason": "Insufficient completed 5M candles",
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if frame_5m is None or not isinstance(frame_5m, pd.DataFrame) or not required.issubset(frame_5m.columns):
        return empty
    try:
        d = frame_5m.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        if d.empty:
            return empty
        today = pd.Timestamp(d["Time"].iloc[-1]).date()
        session = d[pd.to_datetime(d["Time"]).dt.date == today].reset_index(drop=True)
        if len(session) < 13:
            out = empty.copy()
            out["Advanced Big Move"] = "WAIT — SESSION WARM-UP"
            out["Big Move Reason"] = f"Need 13 completed 5M candles today; have {len(session)}"
            return out
        base = session.iloc[-13:-1]
        last = session.iloc[-1]
        hi, lo = float(base["High"].astype(float).max()), float(base["Low"].astype(float).min())
        close, opn = float(last["Close"]), float(last["Open"])
        high, low = float(last["High"]), float(last["Low"])
        if close <= 0 or hi <= lo:
            return empty
        vol_early = float(base["Volume"].astype(float).iloc[:9].mean())
        vol_recent = float(base["Volume"].astype(float).iloc[-3:].mean())
        rvol_base = float(last["Volume"]) / max(float(session["Volume"].iloc[:-1].tail(20).mean()), 1e-9)
        volume_build = vol_recent / max(vol_early, 1e-9)
        width_pct = (hi-lo) / close * 100.0
        if len(session) >= 25:
            prior = session.iloc[-25:-13]
            prior_width = float(prior["High"].max()-prior["Low"].min()) if len(prior) else 0.0
            compressed = prior_width > 0 and (hi-lo) <= prior_width * 0.75
            compression_reason = "same-session relative contraction"
        else:
            h_s, l_s, c_s = session["High"].astype(float), session["Low"].astype(float), session["Close"].astype(float)
            prev_c = c_s.shift(1)
            tr = pd.concat([(h_s-l_s), (h_s-prev_c).abs(), (l_s-prev_c).abs()], axis=1).max(axis=1)
            atr5 = _safe_num(tr.tail(14).mean(), 0.0)
            compressed = width_pct <= 0.8 or (atr5 > 0 and (hi-lo) <= 2.5*atr5)
            compression_reason = f"absolute early-session cap (width {width_pct:.2f}%, ATR5 {atr5:.3f})"
        span = max(high-low, 1e-9)
        body_ratio = abs(close-opn)/span
        close_location = (close-low)/span
        broke_up, broke_down = close > hi, close < lo
        prev = session.iloc[-2] if len(session) >= 2 else None
        pre = session.iloc[-14:-2] if len(session) >= 14 else None
        if prev is not None and pre is not None:
            pre_hi, pre_lo = float(pre["High"].max()), float(pre["Low"].min())
            failed_up = float(prev["High"]) > pre_hi and close <= pre_hi
            failed_down = float(prev["Low"]) < pre_lo and close >= pre_lo
        else:
            failed_up = failed_down = False
        weak_up = broke_up and (body_ratio < 0.45 or close_location < 0.65 or rvol_base < 1.25)
        weak_down = broke_down and (body_ratio < 0.45 or close_location > 0.35 or rvol_base < 1.25)
        false_risk = "HIGH" if (failed_up or failed_down or weak_up or weak_down) else (
            "LOW" if broke_up or broke_down else "MEDIUM" if compressed and rvol_base >= 1.2 else "UNKNOWN")
        ema9 = float(session["Close"].astype(float).ewm(span=9, adjust=False).mean().iloc[-1])
        ema20 = float(session["Close"].astype(float).ewm(span=20, adjust=False).mean().iloc[-1])
        up_align = down_align = 0
        for tf_frame in (frame_15m, frame_1h):
            if tf_frame is None or not isinstance(tf_frame, pd.DataFrame) or len(tf_frame) < 20 or "Close" not in tf_frame:
                continue
            c_tf = tf_frame["Close"].astype(float)
            e9 = float(c_tf.ewm(span=9, adjust=False).mean().iloc[-1])
            e20 = float(c_tf.ewm(span=20, adjust=False).mean().iloc[-1])
            up_align += int(float(c_tf.iloc[-1]) > e9 > e20)
            down_align += int(float(c_tf.iloc[-1]) < e9 < e20)
        up_setup = int(compressed) + int(volume_build >= 1.20) + int(rvol_base >= 1.20) + int(ema9 > ema20) + up_align
        down_setup = int(compressed) + int(volume_build >= 1.20) + int(rvol_base >= 1.20) + int(ema9 < ema20) + down_align
        # 5M is the entry timeframe: a breakout is only DETECTED first.
        # A BUY/SELL confirmation needs a later 5M retest AND 15M EMA trend alignment.
        retest_up = _breakout_retest_confirmation(session, "UP", lookback=12, scan=6, tol=0.003)
        retest_down = _breakout_retest_confirmation(session, "DOWN", lookback=12, scan=6, tol=0.003)
        f15 = frame_15m if isinstance(frame_15m, pd.DataFrame) else pd.DataFrame()
        up_15m_ok = down_15m_ok = False
        if not f15.empty and "Close" in f15.columns:
            c15 = pd.to_numeric(f15["Close"], errors="coerce").dropna()
            if len(c15) >= 20:
                e9_15 = float(c15.ewm(span=9, adjust=False).mean().iloc[-1])
                e20_15 = float(c15.ewm(span=20, adjust=False).mean().iloc[-1])
                last15 = float(c15.iloc[-1])
                up_15m_ok = last15 > e9_15 > e20_15
                down_15m_ok = last15 < e9_15 < e20_15

        retest = "NOT TESTED"
        if failed_up:
            status, direction, reason, retest = "FALSE BREAKOUT RISK", "WAIT", "Price moved above resistance but a later completed 5M candle closed back inside the range", "FAILED UPSIDE BREAK"
        elif failed_down:
            status, direction, reason, retest = "FALSE BREAKOUT RISK", "WAIT", "Price moved below support but a later completed 5M candle closed back inside the range", "FAILED DOWNSIDE BREAK"
        elif weak_up or weak_down:
            status, direction = "FALSE BREAKOUT RISK", "WAIT"
            reason, retest = "Price closed outside range but breakout candle/volume confirmation is weak", "WEAK BREAKOUT — NO ENTRY"
        elif broke_up:
            status, direction = "BREAKOUT DETECTED", "UP"
            reason, retest = "Completed 5M candle closed above the base range; wait for a 5M retest", "RETEST WAITING"
        elif broke_down:
            status, direction = "BREAKDOWN DETECTED", "DOWN"
            reason, retest = "Completed 5M candle closed below the base range; wait for a 5M retest", "RETEST WAITING"
        elif retest_up == "RETEST HELD":
            if up_15m_ok:
                status, direction = "BUY CONFIRMED", "UP"
                reason, retest = "5M breakout retest held and 15M EMA trend is bullish", "5M RETEST HELD + 15M UP ALIGNED"
            else:
                status, direction = "RETEST HELD — 15M WAIT", "WAIT"
                reason, retest = "5M retest held, but 15M trend alignment is not bullish yet", "5M RETEST HELD — WAIT 15M"
        elif retest_down == "RETEST REJECTED":
            if down_15m_ok:
                status, direction = "SELL CONFIRMED", "DOWN"
                reason, retest = "5M breakdown retest rejected and 15M EMA trend is bearish", "5M RETEST REJECTED + 15M DOWN ALIGNED"
            else:
                status, direction = "RETEST REJECTED — 15M WAIT", "WAIT"
                reason, retest = "5M breakdown retest rejected, but 15M trend alignment is not bearish yet", "5M RETEST REJECTED — WAIT 15M"
        elif retest_up == "WAIT — RETEST NOT CONFIRMED":
            status, direction, reason, retest = "RETEST WAITING", "UP", "A recent 5M upside breakout exists; waiting for a valid retest hold", "RETEST WAITING"
        elif retest_down == "WAIT — RETEST NOT CONFIRMED":
            status, direction, reason, retest = "RETEST WAITING", "DOWN", "A recent 5M downside breakout exists; waiting for a valid retest rejection", "RETEST WAITING"
        elif compressed and max(up_setup, down_setup) >= 4:
            direction = "UP" if up_setup > down_setup else "DOWN" if down_setup > up_setup else "WAIT"
            status = "PRE-BIG WATCH" if direction != "WAIT" else "WAIT"
            reason = "Compression + volume activity + EMA/multi-timeframe alignment; breakout not yet detected"
        else:
            status, direction, reason = "WAIT", "WAIT", "No strong compression/volume/trend confluence"

        score = min(100, int(max(up_setup, down_setup) / 6 * 100))
        if status in ("BUY CONFIRMED", "SELL CONFIRMED"):
            score = max(score, 85)
        elif status in ("BREAKOUT DETECTED", "BREAKDOWN DETECTED", "RETEST WAITING"):
            score = min(score, 65)
        if false_risk == "HIGH" and status not in ("BUY CONFIRMED", "SELL CONFIRMED"):
            score = min(score, 55)
        continuation = "BULLISH" if direction == "UP" and ema9 > ema20 and up_align >= 1 else (
            "BEARISH" if direction == "DOWN" and ema9 < ema20 and down_align >= 1 else "NOT CONFIRMED")
        return {
            "Advanced Big Move": status, "Big Move Direction": direction,
            "Big Move Score": score, "False Breakout Risk": false_risk,
            "Breakout Retest Status": retest, "Momentum Continuation": continuation,
            "5M Retest Check": retest_up if direction == "UP" else retest_down if direction == "DOWN" else "NOT APPLICABLE",
            "15M Trend Check": "UP ALIGNED" if up_15m_ok else "DOWN ALIGNED" if down_15m_ok else "NOT ALIGNED",
            "Big Move Range High": round(hi, 2), "Big Move Range Low": round(lo, 2),
            "Big Move RVOL": round(rvol_base, 2),
            "Big Move Reason": f"{reason}; volume build {volume_build:.2f}x; range {width_pct:.2f}%; {compression_reason}",
        }
    except Exception as exc:
        out = empty.copy()
        out["Big Move Reason"] = f"Advanced analysis error: {str(exc)[:160]}"
        return out

def _directional_pre_move_engine(df):
    """Early UP/DOWN watch from completed 5M candles; not a guaranteed signal."""
    empty = {
        "Directional Pre-Move": "NO DATA", "Pre-Move Direction": "WAIT",
        "UP Pre-Move Score": 0, "DOWN Pre-Move Score": 0,
        "Pre-Move Volume Build %": None, "Pre-Move Compression": "UNKNOWN",
        "Pre-Move 15M Alignment": "UNKNOWN",
        "Pre-Move Reason": "Need at least 13 completed 5M candles today",
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 13 or not required.issubset(df.columns):
        return empty
    try:
        full = df.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        latest_day = pd.Timestamp(full["Time"].iloc[-1]).date()
        same_session = full[pd.to_datetime(full["Time"]).dt.date == latest_day]
        # Base window (12) + trigger candle must be same-session; avoids gap-candle false setups.
        if len(same_session) < 13:
            warm = empty.copy()
            warm["Directional Pre-Move"] = "WAIT — SESSION WARM-UP"
            warm["Pre-Move Reason"] = f"Need 13 same-session 5M candles; have {len(same_session)}"
            return warm
        session_vwap = _vwap_last_session(same_session)
        recent, last = same_session.iloc[-13:-1], same_session.iloc[-1]
        prior = same_session.iloc[-25:-13] if len(same_session) >= 25 else same_session.iloc[0:0]
        old_width = _safe_num(prior["High"].max() - prior["Low"].min(), 0.0) if len(prior) else 0.0
        recent_high = _safe_num(recent["High"].max(), 0.0)
        recent_low = _safe_num(recent["Low"].min(), 0.0)
        recent_width = recent_high - recent_low
        close = _safe_num(last["Close"], 0.0)
        if recent_width <= 0 or close <= 0:
            return empty

        if len(prior) == 12 and old_width > 0:
            compression = recent_width <= old_width * 0.80
        else:
            hs, ls, cs = same_session["High"].astype(float), same_session["Low"].astype(float), same_session["Close"].astype(float)
            prev_cs = cs.shift(1)
            tr = pd.concat([(hs-ls), (hs-prev_cs).abs(), (ls-prev_cs).abs()], axis=1).max(axis=1)
            atr5 = _safe_num(tr.tail(14).mean(), 0.0)
            compression = (recent_width / close * 100.0) <= 0.8 or (atr5 > 0 and recent_width <= 2.5 * atr5)
        early_volume = _safe_num(recent["Volume"].iloc[:9].mean(), 0.0)
        recent_volume = _safe_num(recent["Volume"].iloc[-3:].mean(), 0.0)
        volume_build = recent_volume / early_volume if early_volume > 0 else 0.0
        lows = recent["Low"].astype(float).to_numpy()
        highs = recent["High"].astype(float).to_numpy()
        higher_lows = float(lows[-3:].mean()) > float(lows[:3].mean())
        lower_highs = float(highs[-3:].mean()) < float(highs[:3].mean())
        location = max(0.0, min(1.0, (close - recent_low) / recent_width))
        try:
            vwap = _safe_num(session_vwap, np.nan)
        except Exception:
            vwap = np.nan
        above_vwap = np.isfinite(vwap) and close > vwap
        below_vwap = np.isfinite(vwap) and close < vwap

        up_score = 0
        down_score = 0
        if compression:
            up_score += 20
            down_score += 20
        if volume_build >= 1.30:
            up_score += 20
            down_score += 20
        elif volume_build >= 1.15:
            up_score += 12
            down_score += 12
        if higher_lows:
            up_score += 20
        if lower_highs:
            down_score += 20
        if location >= 0.65:
            up_score += 20
        elif location <= 0.35:
            down_score += 20
        if above_vwap:
            up_score += 15
        if below_vwap:
            down_score += 15
        up_score, down_score = min(100, up_score), min(100, down_score)

        if close > recent_high or close < recent_low:
            status = "MOVE ALREADY STARTED"
            direction = "UP" if close > recent_high else "DOWN"
            reason = "Latest completed 5M close is outside the setup range; not an early watch"
        elif compression and volume_build >= 1.15 and up_score >= 65 and up_score >= down_score + 15:
            status, direction = "UP PRE-MOVE WATCH", "UP"
            reason = "Compression + volume buildup + bullish structure/location"
        elif compression and volume_build >= 1.15 and down_score >= 65 and down_score >= up_score + 15:
            status, direction = "DOWN PRE-MOVE WATCH", "DOWN"
            reason = "Compression + volume buildup + bearish structure/location"
        else:
            status, direction = "WAIT", "WAIT"
            reason = "Directional evidence is not sufficiently separated"

        return {
            "Directional Pre-Move": status, "Pre-Move Direction": direction,
            "UP Pre-Move Score": int(up_score), "DOWN Pre-Move Score": int(down_score),
            "Pre-Move Volume Build %": round((volume_build - 1) * 100, 1),
            "Pre-Move Compression": "YES" if compression else "NO",
            "Pre-Move 15M Alignment": "CHECKING",
            "Pre-Move Reason": reason,
        }
    except Exception as exc:
        result = empty.copy()
        result["Pre-Move Reason"] = "Pre-move calculation error: " + str(exc)[:140]
        return result


def _early_20m_analysis(df):
    """20 completed 1-minute candles: compression, volume buildup, pressure and breakout."""
    empty = {
        "20M Status": "NO DATA", "20M Direction": "WAIT", "20M Pre-Move Score": 0,
        "20M Range High": None, "20M Range Low": None, "20M Range %": None,
        "20M RVOL": None, "20M Pressure %": None, "20M Last Close": None,
        "20M Reason": "Need at least 21 completed 1-minute candles",
    }
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 21:
        return empty
    ordered = df.sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
    latest_day = pd.Timestamp(ordered["Time"].iloc[-1]).date()
    same_session = ordered[pd.to_datetime(ordered["Time"]).dt.date == latest_day]
    if len(same_session) < 21:
        warm = empty.copy()
        warm["20M Status"] = "WAIT — SESSION WARM-UP"
        warm["20M Reason"] = f"Session warm-up: {len(same_session)}/21 same-session 1M candles"
        return warm
    d = same_session.tail(21).reset_index(drop=True)
    # The latest completed candle is the test candle; range boundaries use the previous 20.
    base = d.iloc[-21:-1]
    last = d.iloc[-1]
    high = _safe_num(base["High"].max())
    low = _safe_num(base["Low"].min())
    close = _safe_num(last["Close"])
    if low <= 0 or high <= low or close <= 0:
        return empty
    range_pct = (high - low) / close * 100.0
    previous = d.iloc[-21:-6]
    recent5 = d.iloc[-6:-1]
    prev_avg = _safe_num(previous["Volume"].mean())
    recent_avg = _safe_num(recent5["Volume"].mean())
    rvol = _safe_num(last["Volume"]) / max(_safe_num(base["Volume"].mean()), 1.0)
    buildup = recent_avg / max(prev_avg, 1.0)
    candle_span = max(_safe_num(last["High"] - last["Low"]), 1e-9)
    close_location = max(0.0, min(1.0, (close - _safe_num(last["Low"])) / candle_span))
    pressure = (close_location - 0.5) * 200.0
    last_open = _safe_num(last["Open"])
    body_ratio = abs(close - last_open) / candle_span
    breakout_up = (
        close > high and close > last_open and body_ratio >= 0.55
        and close_location >= 0.75 and rvol >= 1.50
    )
    breakout_down = (
        close < low and close < last_open and body_ratio >= 0.55
        and close_location <= 0.25 and rvol >= 1.50
    )
    # Compare only within this session; never let yesterday's range leak into
    # today's 20M compression test.
    prior_compression = False
    if len(same_session) >= 41:
        prior = same_session.iloc[-41:-21]
        prior_width = _safe_num(prior["High"].max() - prior["Low"].min())
        current_width = high - low
        prior_compression = prior_width > 0 and current_width <= prior_width * 0.75
    else:
        # Without a prior 20-minute comparator, use a conservative absolute range cap.
        prior_compression = range_pct <= 1.0
    near_high = close >= high * 0.997
    near_low = close <= low * 1.003
    score = 0
    score += 25 if prior_compression else 0
    score += 20 if buildup >= 1.20 else 10 if buildup >= 1.05 else 0
    score += 20 if rvol >= 1.50 else 10 if rvol >= 1.20 else 0
    score += 20 if abs(pressure) >= 35 else 10 if abs(pressure) >= 15 else 0
    score += 15 if near_high or near_low else 0
    score = min(100, score)
    if breakout_up:
        status, direction = "CONFIRMED BREAKOUT", "UP"
        reason = "Completed 1M close broke above 20-candle high with body >=55%, close near high and RVOL >=1.5"
        score = max(score, 80)
    elif breakout_down:
        status, direction = "CONFIRMED BREAKOUT", "DOWN"
        reason = "Completed 1M close broke below 20-candle low with body >=55%, close near low and RVOL >=1.5"
        score = max(score, 80)
    elif close > high or close < low:
        status = "BREAKOUT WATCH — VOLUME/BODY NOT CONFIRMED"
        direction = "UP" if close > high else "DOWN"
        reason = f"Range crossed, but confirmation failed (body {body_ratio:.2f}, RVOL {rvol:.2f}); wait for stronger completed candle"
    elif prior_compression and buildup >= 1.05 and pressure >= 15 and near_high:
        status, direction = "WATCH", "UP"
        reason = "20M range compression + volume buildup + buying pressure near range high"
    elif prior_compression and buildup >= 1.05 and pressure <= -15 and near_low:
        status, direction = "WATCH", "DOWN"
        reason = "20M range compression + volume buildup + selling pressure near range low"
    else:
        status, direction = "WAIT", "WAIT"
        reason = "20M setup conditions are not aligned"
    return {
        "20M Status": status, "20M Direction": direction,
        "20M Pre-Move Score": int(score), "20M Range High": round(high, 2),
        "20M Range Low": round(low, 2), "20M Range %": round(range_pct, 3),
        "20M RVOL": round(rvol, 2), "20M Pressure %": round(pressure, 1),
        "20M Last Close": round(close, 2), "20M Reason": reason,
    }



def _early_signal_decision(row):
    """Additive early-decision layer; never changes the legacy Final/Action Signal."""
    empty = {
        "Early Signal": "WAIT", "Early Direction": "WAIT",
        "Early Evidence Score": 0, "Early Confirmation": "NOT CONFIRMED",
        "Early Signal Reason": "Insufficient completed-candle evidence",
        "Early Signal Time (IST)": None,
    }
    try:
        one_dir = str(row.get("20M Direction", "WAIT") or "WAIT").upper()
        one_status = str(row.get("20M Status", "NO DATA") or "NO DATA").upper()
        one_score = max(0.0, min(100.0, _safe_num(row.get("20M Pre-Move Score"), 0.0)))
        five_dir = str(row.get("Pre-Move Direction", "WAIT") or "WAIT").upper()
        five_status = str(row.get("Directional Pre-Move", "NO DATA") or "NO DATA").upper()
        five_score = _safe_num(row.get("UP Pre-Move Score" if five_dir == "UP" else "DOWN Pre-Move Score"), 0.0)
        prebig_dir = str(row.get("PRE-BIG Direction", "WAIT") or "WAIT").upper()
        prebig_status = str(row.get("PRE-BIG Status", "NO DATA") or "NO DATA").upper()
        if five_dir not in ("UP", "DOWN") and prebig_dir in ("UP", "DOWN") and "WATCH" in prebig_status:
            five_dir = prebig_dir
            five_score = _safe_num(row.get("PRE-BIG Score"), 0.0)
        d15 = str(row.get("15M", "WAIT") or "WAIT").upper()
        d1h = str(row.get("1H", "WAIT") or "WAIT").upper()
        direction_map = {"BUY": "UP", "SELL": "DOWN"}
        tf15 = direction_map.get(d15, "WAIT")
        tf1h = direction_map.get(d1h, "WAIT")
        one_is_candidate = one_dir in ("UP", "DOWN") and any(x in one_status for x in (
            "WATCH", "BREAKOUT WATCH", "CONFIRMED BREAKOUT"
        ))
        five_is_candidate = five_dir in ("UP", "DOWN") and (
            "PRE-MOVE WATCH" in five_status or "PRE-BIG" in prebig_status and "WATCH" in prebig_status
        )
        directions = [d for d, ok in ((one_dir, one_is_candidate), (five_dir, five_is_candidate)) if ok]
        if not directions:
            out = empty.copy()
            if "WARM-UP" in one_status or "WARM-UP" in five_status:
                out["Early Signal"] = "WAIT — SESSION WARM-UP"
                out["Early Signal Reason"] = f"1M: {one_status}; 5M: {five_status}"
            elif "NO DATA" in (one_status, five_status):
                out["Early Signal"] = "WAIT — EARLY DATA MISSING"
                out["Early Signal Reason"] = f"1M: {one_status}; 5M: {five_status}"
            else:
                out["Early Signal Reason"] = f"No valid early setup. 1M: {one_status}; 5M: {five_status}"
            return out
        if len(set(directions)) > 1:
            return {**empty, "Early Signal": "WAIT — 1M/5M CONFLICT",
                    "Early Signal Reason": f"1M direction {one_dir} conflicts with 5M direction {five_dir}"}
        direction = directions[0]
        if tf15 != direction:
            return {**empty, "Early Signal": "WAIT — 15M NOT ALIGNED", "Early Direction": direction,
                    "Early Signal Reason": f"Early direction {direction}; 15M trend is {d15}. Wait for 15M alignment."}
        if tf1h in ("UP", "DOWN") and tf1h != direction:
            return {**empty, "Early Signal": "WAIT — 1H CONFLICT", "Early Direction": direction,
                    "Early Signal Reason": f"Early direction {direction}; 1H trend is opposite ({d1h})."}

        # Evidence score is a weighted screening score, not a win probability.
        parts, weights = [], []
        if one_is_candidate:
            parts.append(one_score); weights.append(0.35)
        if five_is_candidate:
            parts.append(max(0.0, min(100.0, five_score))); weights.append(0.35)
        score15 = min(100.0, abs(_safe_num(row.get("15M Score"), 0.0)) * 2.0)
        parts.append(score15); weights.append(0.20)
        if d1h in ("BUY", "SELL"):
            score1h = min(100.0, abs(_safe_num(row.get("1H Score"), 0.0)) * 2.0)
            parts.append(score1h); weights.append(0.10)
        evidence = round(sum(v*w for v, w in zip(parts, weights)) / sum(weights)) if weights else 0

        is_1m_confirmed = "CONFIRMED BREAKOUT" in one_status
        if is_1m_confirmed and one_is_candidate and five_is_candidate:
            signal = "BREAKOUT CONFIRMED — RETEST CHECK"
            confirmation = "1M BREAKOUT + 5M + 15M ALIGNED"
        elif one_is_candidate and five_is_candidate:
            signal = "EARLY WATCH — MULTI-TF ALIGNED"
            confirmation = "1M + 5M + 15M ALIGNED"
        elif five_is_candidate:
            signal = "EARLY WATCH — 5M ONLY"
            confirmation = "5M + 15M ALIGNED; 1M NOT AVAILABLE/READY"
        else:
            signal = "EARLY WATCH — 1M ONLY"
            confirmation = "1M SETUP; WAIT FOR 5M CONFIRMATION"
        reason = (
            f"Direction {direction}; 1M={one_status} ({one_score:.0f}), "
            f"5M={five_status} ({five_score:.0f}), 15M={d15}, 1H={d1h}. "
            "Early Evidence Score is a screening score, not probability."
        )
        return {
            "Early Signal": signal, "Early Direction": direction,
            "Early Evidence Score": int(evidence), "Early Confirmation": confirmation,
            "Early Signal Reason": reason,
            "Early Signal Time (IST)": (
                row.get("1M Candle Close (IST)") if one_is_candidate and row.get("1M Candle Close (IST)")
                else row.get("5M Candle Close (IST)")
            ),
        }
    except Exception as exc:
        return {**empty, "Early Signal": "WAIT — CALCULATION ERROR",
                "Early Signal Reason": str(exc)[:160]}

def _last_candle_close_time(frame, minutes):
    """Return the close time of the latest completed candle in IST."""
    if frame is None or frame.empty or "Time" not in frame.columns:
        return None
    try:
        stamp = pd.Timestamp(frame["Time"].iloc[-1])
        stamp = stamp.tz_localize(IST) if stamp.tzinfo is None else stamp.tz_convert(IST)
        # Yahoo labels the NSE final 60-minute partial bar at 15:15; it closes at 15:30.
        if minutes == 60 and stamp.hour == 15 and stamp.minute == 15:
            close_stamp = stamp.normalize() + SESSION_CLOSE
        else:
            close_stamp = stamp + pd.Timedelta(minutes=minutes)
        return close_stamp.strftime("%Y-%m-%d %H:%M:%S IST")
    except Exception:
        return None


def _data_quality_gate(frames, min_candles=30):
    """Validate core OHLCV frames before trusting a signal."""
    report = {}
    failures = []
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    for tf, (_, minutes) in TIMEFRAMES.items():
        df = frames.get(tf, pd.DataFrame())
        issues = []
        if not isinstance(df, pd.DataFrame) or df.empty:
            issues.append("No candles")
            count = 0
            last_time = None
        else:
            count = len(df)
            missing = sorted(required - set(df.columns))
            if missing:
                issues.append("Missing columns: " + ", ".join(missing))
            if not missing:
                x = df.copy()
                for col in ("Open", "High", "Low", "Close", "Volume"):
                    x[col] = pd.to_numeric(x[col], errors="coerce")
                invalid = (
                    x[list(required - {"Time"})].isna().any(axis=1)
                    | (x[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
                    | (x["Volume"] < 0)
                    | (x["High"] < x[["Open", "Close", "Low"]].max(axis=1))
                    | (x["Low"] > x[["Open", "Close", "High"]].min(axis=1))
                )
                if bool(invalid.any()):
                    issues.append(f"{int(invalid.sum())} invalid OHLCV rows")
                if "Time" in x.columns:
                    stamps = pd.to_datetime(x["Time"], errors="coerce")
                    if stamps.isna().any():
                        issues.append("Invalid candle timestamps")
                    if stamps.duplicated().any():
                        issues.append("Duplicate candle timestamps")
                    last_time = stamps.iloc[-1]
                else:
                    last_time = None
            else:
                last_time = None
            if count < min_candles:
                issues.append(f"Only {count} candles; need {min_candles}")

            # Staleness is checked only during NSE cash-market hours. Outside
            # market hours the last completed candle is expected to be older.
            if last_time is not None and not pd.isna(last_time) and _is_market_hours():
                try:
                    stamp = pd.Timestamp(last_time)
                    stamp = stamp.tz_localize(IST) if stamp.tzinfo is None else stamp.tz_convert(IST)
                    now_local = pd.Timestamp.now(tz=IST)
                    age_min = max(0.0, (now_local - stamp).total_seconds() / 60.0)
                    since_close = age_min - float(minutes)
                    allowed = {"5M": 20, "15M": 30, "1H": 90}.get(tf, minutes + 30)
                    elapsed_from_open = (now_local - (now_local.normalize() + SESSION_OPEN)).total_seconds() / 60.0
                    before_first_bar = (
                        stamp.date() < now_local.date()
                        and 0 <= elapsed_from_open <= (minutes + 15)
                    )
                    if since_close > (allowed + 0.5) and not before_first_bar:
                        issues.append(f"Latest candle is stale ({since_close:.0f} min since close)")
                except Exception:
                    issues.append("Could not validate latest candle time")
        report[tf] = {
            "count": count,
            "status": "PASS" if not issues else "FAIL",
            "reason": "; ".join(issues) if issues else "OHLCV checks passed",
        }
        if issues:
            failures.append(f"{tf}: " + "; ".join(issues))

    return {
        "status": "PASS" if not failures else "FAIL",
        "reason": " | ".join(failures) if failures else "All 5M/15M/1H frames passed",
        "frames": report,
    }


def _market_regime_analysis(df):
    """Describe 15M market regime using multi-day ADX with overnight gaps neutralized."""
    empty = {
        "regime": "UNKNOWN", "strength": 0,
        "reason": "Need at least 30 valid 15M candles",
        "adx": None, "atr_pct": None, "bb_width_pct": None,
    }
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 30:
        return empty
    try:
        ordered = df.sort_values("Time").drop_duplicates("Time", keep="last").copy()
        ordered["Time"] = pd.to_datetime(ordered["Time"], errors="coerce")
        ordered = ordered.dropna(subset=["Time"]).tail(120).reset_index(drop=True)
        if len(ordered) < 30 or not {"Open", "High", "Low", "Close"}.issubset(ordered.columns):
            return empty

        # Multi-day history supplies Wilder ADX warm-up. Keep only a short
        # first-hour guard so the regime is not hidden for most of the session.
        latest_day = ordered["Time"].iloc[-1].date()
        latest_session_count = int((ordered["Time"].dt.date == latest_day).sum())
        if latest_session_count < 4:
            warm = empty.copy()
            warm["regime"] = "SESSION WARM-UP"
            warm["reason"] = f"Need 4 same-session 15M candles; have {latest_session_count}"
            return warm

        o = pd.to_numeric(ordered["Open"], errors="coerce")
        h = pd.to_numeric(ordered["High"], errors="coerce")
        l = pd.to_numeric(ordered["Low"], errors="coerce")
        c = pd.to_numeric(ordered["Close"], errors="coerce")
        if any(x.isna().any() for x in (o, h, l, c)) or c.iloc[-1] <= 0:
            return empty

        day = ordered["Time"].dt.date
        first = day.ne(day.shift(1))
        up_move = h.diff().where(~first, 0.0)
        down_move = (-l.diff()).where(~first, 0.0)
        plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
        minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
        prev_close = c.shift(1).where(~first, o)
        tr = pd.concat([(h-l), (h-prev_close).abs(), (l-prev_close).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
        plus_di = 100 * plus_dm.ewm(alpha=1/14, adjust=False, min_periods=14).mean() / atr.replace(0, np.nan)
        minus_di = 100 * minus_dm.ewm(alpha=1/14, adjust=False, min_periods=14).mean() / atr.replace(0, np.nan)
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        adx_value = dx.ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]
        if pd.isna(adx_value):
            return {**empty, "regime": "INDICATOR WARM-UP", "reason": "ADX needs more valid multi-day 15M history"}
        adx = _safe_num(adx_value, 0.0)
        atr_pct = _safe_num((atr.iloc[-1] / c.iloc[-1]) * 100, 0.0)

        mid = c.rolling(20, min_periods=20).mean()
        std = c.rolling(20, min_periods=20).std(ddof=0)
        upper, lower = mid + 2*std, mid - 2*std
        bb_width = _safe_num(((upper.iloc[-1] - lower.iloc[-1]) / mid.iloc[-1]) * 100, 0.0) if pd.notna(mid.iloc[-1]) and mid.iloc[-1] else 0.0
        ema20 = c.ewm(span=20, adjust=False).mean().iloc[-1]
        ema50 = c.ewm(span=50, adjust=False).mean().iloc[-1]

        if atr_pct >= 0.8 or bb_width >= 2.5:
            regime = "HIGH VOLATILITY"
            strength = min(100, int(round(max(atr_pct / 0.8, bb_width / 2.5) * 50)))
            reason = f"Elevated ATR% ({atr_pct:.2f}) / Bollinger width ({bb_width:.2f})"
        elif adx >= 22 and c.iloc[-1] > ema20 > ema50 and plus_di.iloc[-1] > minus_di.iloc[-1]:
            regime, strength = "TRENDING UP", min(100, int(adx * 2))
            reason = f"ADX {adx:.1f}; price and EMAs aligned upward"
        elif adx >= 22 and c.iloc[-1] < ema20 < ema50 and minus_di.iloc[-1] > plus_di.iloc[-1]:
            regime, strength = "TRENDING DOWN", min(100, int(adx * 2))
            reason = f"ADX {adx:.1f}; price and EMAs aligned downward"
        elif adx < 18 and bb_width < 2.5:
            regime, strength = "SIDEWAYS / COMPRESSION", max(0, min(100, int((18-adx)*4)))
            reason = f"Low ADX {adx:.1f}; narrow Bollinger width {bb_width:.2f}"
        else:
            regime, strength = "TRANSITION", min(100, int(adx * 2))
            reason = f"Mixed trend/volatility readings; ADX {adx:.1f}"

        return {
            "regime": regime, "strength": int(strength), "reason": reason,
            "adx": round(adx, 2), "atr_pct": round(atr_pct, 3),
            "bb_width_pct": round(bb_width, 3),
        }
    except Exception as exc:
        result = empty.copy()
        result["reason"] = "Regime calculation error: " + str(exc)[:140]
        return result


def _amd_stage_analysis(frame_5m, frame_15m=None):
    """Conservative OHLCV-only AMD sequence detector (heuristic, not institutional-flow proof).

    Accumulation: a compressed 12-bar base with contracting volume.
    Manipulation: a completed candle sweeps a base edge and closes back inside.
    Distribution: after a detected sweep, a completed candle closes outside the
    base in the opposite direction with expanding relative volume.
    """
    empty = {
        "AMD Stage": "NO AMD SETUP", "AMD Signal": "WAIT",
        "AMD Base High": None, "AMD Base Low": None,
        "AMD RVOL": None,
        "AMD Reason": "Need 15 completed 5M candles for base + sweep evaluation",
    }
    if not isinstance(frame_5m, pd.DataFrame) or len(frame_5m) < 15:
        return empty
    try:
        f = frame_5m.sort_values("Time").drop_duplicates("Time", keep="last").tail(30).copy()
        for col in ("Open", "High", "Low", "Close", "Volume"):
            f[col] = pd.to_numeric(f[col], errors="coerce")
        f = f.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
        if len(f) < 15:
            return empty
        base = f.iloc[-15:-3]
        recent = f.iloc[-3:]
        if len(base) < 12:
            return empty
        base_high = float(base["High"].max())
        base_low = float(base["Low"].min())
        last = recent.iloc[-1]
        close = float(last["Close"])
        high = float(last["High"])
        low = float(last["Low"])
        base_mid = (base_high + base_low) / 2.0
        width_pct = ((base_high - base_low) / base_mid * 100.0) if base_mid > 0 else 999.0
        base_vol = float(base["Volume"].tail(10).mean())
        prior_vol = float(base["Volume"].head(10).mean())
        vol_contract = base_vol <= prior_vol * 1.10 if prior_vol > 0 else False
        rvol = float(last["Volume"] / max(float(f["Volume"].iloc[-21:-1].mean()) if len(f) >= 21 else base_vol, 1.0))
        accumulation = width_pct <= 2.8 and vol_contract
        sweep_up = high > base_high and close < base_high and close >= base_low
        sweep_down = low < base_low and close > base_low and close <= base_high
        # A distribution leg is accepted only after a prior completed manipulation
        # candle was observed in the last two bars; no future candle is consulted.
        prior = recent.iloc[:-1]
        prior_sweep_up = any(float(x.High) > base_high and float(x.Close) < base_high for x in prior.itertuples())
        prior_sweep_down = any(float(x.Low) < base_low and float(x.Close) > base_low for x in prior.itertuples())
        if prior_sweep_down and close > base_high and rvol >= 1.30:
            stage, signal, reason = "DISTRIBUTION UP", "BUY WATCH", "Sell-side liquidity sweep followed by high-volume close above base"
        elif prior_sweep_up and close < base_low and rvol >= 1.30:
            stage, signal, reason = "DISTRIBUTION DOWN", "SELL WATCH", "Buy-side liquidity sweep followed by high-volume close below base"
        elif sweep_down:
            stage, signal, reason = "MANIPULATION DOWN-SWEEP", "BUY WATCH", "Sell-side liquidity swept; candle closed back inside base — bullish reversal watch only"
        elif sweep_up:
            stage, signal, reason = "MANIPULATION UP-SWEEP", "SELL WATCH", "Buy-side liquidity swept; candle closed back inside base — bearish reversal watch only"
        elif accumulation:
            stage, signal, reason = "ACCUMULATION WATCH", "WAIT", "Compressed base with contracting/contained volume; direction not confirmed"
        else:
            stage, signal, reason = "NO AMD SETUP", "WAIT", "No completed accumulation → sweep → distribution sequence"
        return {
            "AMD Stage": stage, "AMD Signal": signal,
            "AMD Base High": round(base_high, 2), "AMD Base Low": round(base_low, 2),
            "AMD RVOL": round(rvol, 2),
            "AMD Reason": f"{reason}; base width {width_pct:.2f}%",
        }
    except Exception as exc:
        return {**empty, "AMD Reason": f"AMD calculation error: {str(exc)[:120]}"}



def _liquidity_strength_proxy(base, level, side):
    """Diagnostic proxy only: pre-sweep proximity/compression, not true order-book liquidity."""
    empty = {"Strength Score": None, "Strength Grade": "UNKNOWN", "Near Touch Count": 0,
             "Small Near Count": 0, "Large Near Count": 0}
    try:
        if not isinstance(base, pd.DataFrame) or len(base) < 14 or not np.isfinite(float(level)):
            return empty
        d = base.sort_values("Time").dropna(subset=["High", "Low", "Close"]).tail(14).copy()
        high = pd.to_numeric(d["High"], errors="coerce")
        low = pd.to_numeric(d["Low"], errors="coerce")
        close = pd.to_numeric(d["Close"], errors="coerce")
        prev_close = close.shift(1)
        tr = pd.concat([high-low, (high-prev_close).abs(), (low-prev_close).abs()], axis=1).max(axis=1)
        atr = float(tr.tail(14).mean())
        if not np.isfinite(atr) or atr <= 0:
            return empty
        near = (low <= float(level) + 0.6*atr) & (high >= float(level) - 0.6*atr)
        ranges = high-low
        small = near & (ranges <= 0.7*atr)
        near_count = int(near.sum()); small_count = int(small.sum())
        large_count = int((near & (ranges > 0.7*atr)).sum())
        score = (2 if small_count >= 3 else 1 if small_count == 2 else 0)
        score += 1 if near_count >= 2 else 0
        score -= 1 if large_count >= 2 else 0
        grade = "HIGH" if score >= 3 else "MEDIUM" if score == 2 else "LOW"
        return {"Strength Score": int(score), "Strength Grade": grade,
                "Near Touch Count": near_count, "Small Near Count": small_count,
                "Large Near Count": large_count}
    except Exception:
        return empty


def _liquidity_reversal_distance(close, level, direction, atr):
    """ATR-normalized directional displacement (not time-normalized velocity)."""
    try:
        close, level, atr = float(close), float(level), float(atr)
        if not all(np.isfinite(x) for x in (close, level, atr)) or atr <= 0:
            return None, "UNKNOWN"
        dist = (close-level)/atr if str(direction).upper()=="BUY" else (level-close)/atr
        grade = "FAST" if dist >= 0.6 else "NORMAL" if dist >= 0.3 else "SLOW"
        return round(float(dist), 2), grade
    except Exception:
        return None, "UNKNOWN"


def _one_hour_liquidity_5m_confirmation(frame_5m, frame_1h, rvol_min=2.0):
    """Use 1H swing liquidity as context and completed 5M candles as the trigger.

    BUY: a completed 5M candle sweeps/reclaims 1H sell-side liquidity; the next
    completed 5M candle closes above the sweep candle high with bullish body and
    RVOL >= rvol_min. SELL is the mirrored buy-side sweep/rejection.
    A touch or sweep alone never becomes a confirmed entry.
    """
    out = {
        "1H→5M Liquidity Setup": "WAIT — INSUFFICIENT DATA",
        "1H→5M Signal": "WAIT",
        "1H→5M Early Signal": "WAIT",
        "1H→5M Early Signal Time (IST)": None,
        "1H→5M Early Sweep Side": None,
        "1H→5M Confirmation": "NOT CONFIRMED",
        "1H→5M Buy-side Level": None,
        "1H→5M Sell-side Level": None,
        "1H→5M Buy-side Level Time (IST)": None,
        "1H→5M Sell-side Level Time (IST)": None,
        "1H→5M Liquidity Level Time (IST)": None,
        "1H→5M Sweep Candle Time (IST)": None,
        "1H→5M Confirm Candle Time (IST)": None,
        "1H→5M Confirm RVOL": None,
        "1H→5M Confirm Open": None,
        "1H→5M Confirm High": None,
        "1H→5M Confirm Low": None,
        "1H→5M Confirm Close": None,
        "1H→5M Liquidity Strength Score": None,
        "1H→5M Liquidity Strength Grade": "UNKNOWN",
        "1H→5M Near Touch Count": 0,
        "1H→5M Small Near Count": 0,
        "1H→5M Large Near Count": 0,
        "1H→5M Reversal ATR Distance": None,
        "1H→5M Reversal Speed Grade": "PENDING",
        "1H→5M Reason": "Need 1H liquidity levels and at least 21 completed 5M candles",
    }
    try:
        if not isinstance(frame_5m, pd.DataFrame) or not isinstance(frame_1h, pd.DataFrame):
            return out
        required = {"Time", "Open", "High", "Low", "Close", "Volume"}
        if not required.issubset(frame_5m.columns) or not required.issubset(frame_1h.columns):
            return out
        f5 = frame_5m.sort_values("Time").drop_duplicates("Time", keep="last").copy()
        f5 = f5.dropna(subset=["Time", "Open", "High", "Low", "Close", "Volume"])
        f1 = frame_1h.sort_values("Time").drop_duplicates("Time", keep="last").copy()
        if len(f5) < 21 or len(f1) < 31:
            return out
        # The sweep and confirmation must be adjacent completed 5M candles
        # from the same trading session. Never bridge an overnight/data gap.
        try:
            t_prev = pd.Timestamp(f5["Time"].iloc[-2])
            t_cur = pd.Timestamp(f5["Time"].iloc[-1])
            if t_prev.tzinfo is None:
                t_prev = t_prev.tz_localize(IST)
            else:
                t_prev = t_prev.tz_convert(IST)
            if t_cur.tzinfo is None:
                t_cur = t_cur.tz_localize(IST)
            else:
                t_cur = t_cur.tz_convert(IST)
            if (t_cur - t_prev) != pd.Timedelta(minutes=5) or t_cur.date() != t_prev.date():
                out["1H→5M Reason"] = "Latest 5M candles are not consecutive within the same session; confirmation blocked"
                return out
        except Exception:
            out["1H→5M Reason"] = "Could not validate consecutive 5M candle timestamps; confirmation blocked"
            return out
        levels = _liquidity_levels_and_sweeps(f1, lookback=30, timeframe_minutes=60)
        buy_level = _safe_num(levels.get("Buy-side Liquidity"), np.nan)
        sell_level = _safe_num(levels.get("Sell-side Liquidity"), np.nan)
        out["1H→5M Buy-side Level"] = round(float(buy_level), 2) if np.isfinite(buy_level) else None
        out["1H→5M Sell-side Level"] = round(float(sell_level), 2) if np.isfinite(sell_level) else None
        out["1H→5M Buy-side Level Time (IST)"] = levels.get("Buy-side Liquidity Time (IST)")
        out["1H→5M Sell-side Level Time (IST)"] = levels.get("Sell-side Liquidity Time (IST)")
        if not (np.isfinite(buy_level) or np.isfinite(sell_level)):
            out["1H→5M Reason"] = "No valid 1H liquidity levels"
            return out

        prev, cur = f5.iloc[-2].to_dict(), f5.iloc[-1].to_dict()
        for key in ("Open", "High", "Low", "Close", "Volume"):
            prev[key] = _safe_num(prev.get(key), np.nan)
            cur[key] = _safe_num(cur.get(key), np.nan)
        vals = [prev["Open"], prev["High"], prev["Low"], prev["Close"],
                cur["Open"], cur["High"], cur["Low"], cur["Close"],
                prev["Volume"], cur["Volume"]]
        if not all(np.isfinite(float(v)) for v in vals):
            out["1H→5M Reason"] = "Invalid OHLCV in latest completed 5M candles"
            return out
        avg_vol = _safe_num(f5["Volume"].iloc[-21:-1].mean(), 0.0)
        avg_vol = _slot_volume_baseline(f5, avg_vol)
        rvol = float(cur["Volume"] / avg_vol) if avg_vol > 0 else 0.0
        out["1H→5M Confirm RVOL"] = round(rvol, 2)
        out["1H→5M Confirm Open"] = round(float(cur["Open"]), 2)
        out["1H→5M Confirm High"] = round(float(cur["High"]), 2)
        out["1H→5M Confirm Low"] = round(float(cur["Low"]), 2)
        out["1H→5M Confirm Close"] = round(float(cur["Close"]), 2)
        def close_time(row):
            try:
                ts = pd.Timestamp(row["Time"])
                ts = ts.tz_localize(IST) if ts.tzinfo is None else ts.tz_convert(IST)
                return (ts + pd.Timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S IST")
            except Exception:
                return None

        prev_span = max(float(prev["High"]) - float(prev["Low"]), 1e-9)
        prev_lower_wick = min(float(prev["Open"]), float(prev["Close"])) - float(prev["Low"])
        prev_upper_wick = float(prev["High"]) - max(float(prev["Open"]), float(prev["Close"]))
        buy_sweep = (np.isfinite(sell_level) and float(prev["Low"]) < sell_level
                     and float(prev["Close"]) > sell_level
                     and prev_lower_wick / prev_span >= 0.30)
        sell_sweep = (np.isfinite(buy_level) and float(prev["High"]) > buy_level
                      and float(prev["Close"]) < buy_level
                      and prev_upper_wick / prev_span >= 0.30)
        # Diagnostics only; deliberately does not gate or alter existing BUY/SELL logic.
        # For prior-candle sweeps exclude both sweep and confirmation candles; for current sweeps exclude current sweep.
        def apply_liq_diagnostics(level, direction, base, displacement_close=None):
            strength = _liquidity_strength_proxy(base, level, "")
            out["1H→5M Liquidity Strength Score"] = strength.get("Strength Score")
            out["1H→5M Liquidity Strength Grade"] = strength.get("Strength Grade", "UNKNOWN")
            out["1H→5M Near Touch Count"] = strength.get("Near Touch Count", 0)
            out["1H→5M Small Near Count"] = strength.get("Small Near Count", 0)
            out["1H→5M Large Near Count"] = strength.get("Large Near Count", 0)
            try:
                b = base.sort_values("Time").dropna(subset=["High","Low","Close"]).tail(14)
                h = pd.to_numeric(b["High"], errors="coerce"); l = pd.to_numeric(b["Low"], errors="coerce")
                c = pd.to_numeric(b["Close"], errors="coerce"); pc = c.shift(1)
                tr = pd.concat([h-l,(h-pc).abs(),(l-pc).abs()],axis=1).max(axis=1)
                atr = float(tr.tail(14).mean())
                if displacement_close is not None:
                    dist, grade = _liquidity_reversal_distance(displacement_close, level, direction, atr)
                    out["1H→5M Reversal ATR Distance"] = dist
                    out["1H→5M Reversal Speed Grade"] = grade
            except Exception:
                pass

        if buy_sweep and sell_sweep:
            out["1H→5M Sweep Candle Time (IST)"] = close_time(prev)
            out["1H→5M Liquidity Setup"] = "BOTH-SIDE SWEEP — WAIT"
            out["1H→5M Reason"] = "Both 1H liquidity sides were swept in the prior 5M candle; no directional signal"
            return out
        if buy_sweep:
            apply_liq_diagnostics(sell_level, "BUY", f5.iloc[:-2], float(cur["Close"]))
            out["1H→5M Liquidity Level Time (IST)"] = levels.get("Sell-side Liquidity Time (IST)")
            out["1H→5M Sweep Candle Time (IST)"] = close_time(prev)
            out["1H→5M Early Signal"] = "EARLY BUY — SELL-SIDE SWEPT"
            out["1H→5M Early Signal Time (IST)"] = close_time(prev)
            out["1H→5M Early Sweep Side"] = "SELL-SIDE"
            out["1H→5M Liquidity Setup"] = "1H SELL-SIDE SWEPT — WAIT 5M CONFIRM"
            if float(cur["Close"]) > float(prev["High"]) and float(cur["Close"]) > float(cur["Open"]) and rvol >= rvol_min:
                out["1H→5M Signal"] = "BUY"
                out["1H→5M Confirmation"] = "CONFIRMED"
                out["1H→5M Confirm Candle Time (IST)"] = _last_candle_close_time(f5, 5)
                out["1H→5M Liquidity Setup"] = "BUY — 1H SELL-SIDE SWEEP + 5M CONFIRM"
                out["1H→5M Reason"] = f"Prior 5M candle swept/reclaimed 1H sell-side level; latest completed 5M closed above sweep high, bullish body, RVOL {rvol:.2f}x"
            else:
                out["1H→5M Reason"] = f"1H sell-side sweep seen; wait for 5M close above {float(prev['High']):.2f}, bullish body and RVOL ≥ {rvol_min:.1f}x (now {rvol:.2f}x)"
            return out
        if sell_sweep:
            apply_liq_diagnostics(buy_level, "SELL", f5.iloc[:-2], float(cur["Close"]))
            out["1H→5M Liquidity Level Time (IST)"] = levels.get("Buy-side Liquidity Time (IST)")
            out["1H→5M Sweep Candle Time (IST)"] = close_time(prev)
            out["1H→5M Early Signal"] = "EARLY SELL — BUY-SIDE SWEPT"
            out["1H→5M Early Signal Time (IST)"] = close_time(prev)
            out["1H→5M Early Sweep Side"] = "BUY-SIDE"
            out["1H→5M Liquidity Setup"] = "1H BUY-SIDE SWEPT — WAIT 5M CONFIRM"
            if float(cur["Close"]) < float(prev["Low"]) and float(cur["Close"]) < float(cur["Open"]) and rvol >= rvol_min:
                out["1H→5M Signal"] = "SELL"
                out["1H→5M Confirmation"] = "CONFIRMED"
                out["1H→5M Confirm Candle Time (IST)"] = _last_candle_close_time(f5, 5)
                out["1H→5M Liquidity Setup"] = "SELL — 1H BUY-SIDE SWEEP + 5M CONFIRM"
                out["1H→5M Reason"] = f"Prior 5M candle swept/rejected 1H buy-side level; latest completed 5M closed below sweep low, bearish body, RVOL {rvol:.2f}x"
            else:
                out["1H→5M Reason"] = f"1H buy-side sweep seen; wait for 5M close below {float(prev['Low']):.2f}, bearish body and RVOL ≥ {rvol_min:.1f}x (now {rvol:.2f}x)"
            return out

        # If the most recent completed candle itself is the sweep, explicitly wait
        # for the next completed 5M candle rather than prematurely calling entry.
        cur_buy_sweep = (np.isfinite(sell_level) and float(cur["Low"]) < sell_level
                         and float(cur["Close"]) > sell_level and float(cur["Close"]) > float(cur["Open"]))
        cur_sell_sweep = (np.isfinite(buy_level) and float(cur["High"]) > buy_level
                          and float(cur["Close"]) < buy_level and float(cur["Close"]) < float(cur["Open"]))
        if cur_buy_sweep:
            apply_liq_diagnostics(sell_level, "BUY", f5.iloc[:-1], None)
            out["1H→5M Reversal Speed Grade"] = "PENDING — NEXT 5M CLOSE"
            out["1H→5M Liquidity Level Time (IST)"] = levels.get("Sell-side Liquidity Time (IST)")
            out["1H→5M Sweep Candle Time (IST)"] = close_time(cur)
            out["1H→5M Early Signal"] = "EARLY BUY — SELL-SIDE SWEPT"
            out["1H→5M Early Signal Time (IST)"] = close_time(cur)
            out["1H→5M Early Sweep Side"] = "SELL-SIDE"
            out["1H→5M Liquidity Setup"] = "1H SELL-SIDE SWEPT — EARLY BUY NOW; 5M CONFIRM NEXT"
            out["1H→5M Reason"] = "Latest completed 5M candle swept/reclaimed 1H sell-side liquidity. Early signal is timestamped at this candle close; next completed 5M candle is separate confirmation."
        elif cur_sell_sweep:
            apply_liq_diagnostics(buy_level, "SELL", f5.iloc[:-1], None)
            out["1H→5M Reversal Speed Grade"] = "PENDING — NEXT 5M CLOSE"
            out["1H→5M Liquidity Level Time (IST)"] = levels.get("Buy-side Liquidity Time (IST)")
            out["1H→5M Sweep Candle Time (IST)"] = close_time(cur)
            out["1H→5M Early Signal"] = "EARLY SELL — BUY-SIDE SWEPT"
            out["1H→5M Early Signal Time (IST)"] = close_time(cur)
            out["1H→5M Early Sweep Side"] = "BUY-SIDE"
            out["1H→5M Liquidity Setup"] = "1H BUY-SIDE SWEPT — EARLY SELL NOW; 5M CONFIRM NEXT"
            out["1H→5M Reason"] = "Latest completed 5M candle swept/rejected 1H buy-side liquidity. Early signal is timestamped at this candle close; next completed 5M candle is separate confirmation."
        else:
            out["1H→5M Liquidity Setup"] = "NO FRESH 1H SWEEP"
            out["1H→5M Reason"] = "No fresh 5M sweep/reclaim of the current 1H liquidity levels"
        return out
    except Exception as exc:
        out["1H→5M Liquidity Setup"] = "WAIT — CALCULATION ERROR"
        out["1H→5M Reason"] = f"1H→5M confirmation error: {str(exc)[:140]}"
        return out



def _slow_price_volume_analysis(frame_5m, frame_15m=None):
    """Detect compressed/slow 5M price action with rising volume; direction is WATCH until confirmed."""
    empty = {
        "Slow Volume Status": "NO SETUP", "Slow Volume Direction": "WAIT",
        "Slow Volume Build %": None, "Slow Volume RVOL": None,
        "Slow Price Range %": None, "Slow Volume Signal Time (IST)": None,
        "Slow Volume Reason": "Need at least 16 completed 5M candles",
    }
    required = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if not isinstance(frame_5m, pd.DataFrame) or not required.issubset(frame_5m.columns):
        return empty
    try:
        d = frame_5m.sort_values("Time").drop_duplicates("Time", keep="last").dropna(
            subset=["Time", "Open", "High", "Low", "Close", "Volume"]
        ).reset_index(drop=True)
        if len(d) < 16:
            return empty
        base = d.iloc[-16:-8].copy()
        recent = d.iloc[-8:-1].copy()  # exclude the latest trigger candle from the compression base
        last = d.iloc[-1]
        base_range = float(base["High"].max() - base["Low"].min())
        recent_range = float(recent["High"].max() - recent["Low"].min())
        close = _safe_num(last["Close"], np.nan)
        if not np.isfinite(close) or close <= 0 or base_range <= 0:
            return empty
        range_pct = recent_range / close * 100.0
        compressed = recent_range <= base_range * 0.80
        prev_vol = _safe_num(base["Volume"].tail(5).mean(), 0.0)
        recent_vol = _safe_num(recent["Volume"].tail(5).mean(), 0.0)
        vol_build = recent_vol / prev_vol if prev_vol > 0 else 0.0
        avg20 = _safe_num(d["Volume"].iloc[:-1].tail(20).mean(), 0.0)
        last_vol = _safe_num(last["Volume"], 0.0)
        rvol = last_vol / avg20 if avg20 > 0 else 0.0
        if not (compressed and vol_build >= 1.20):
            return {**empty, "Slow Volume Build %": round((vol_build - 1) * 100, 1) if vol_build else None,
                    "Slow Volume RVOL": round(rvol, 2), "Slow Price Range %": round(range_pct, 3),
                    "Slow Volume Reason": "Range compression and rising-volume conditions are not both present"}

        opn = _safe_num(last["Open"], np.nan)
        high = _safe_num(last["High"], np.nan)
        low = _safe_num(last["Low"], np.nan)
        span = max(high - low, 1e-9)
        body = abs(close - opn) / span if np.isfinite(opn) else 0.0
        base_high = float(recent["High"].max())
        base_low = float(recent["Low"].min())
        up_break = close > base_high and close > opn and body >= 0.50 and rvol >= 1.50
        down_break = close < base_low and close < opn and body >= 0.50 and rvol >= 1.50

        tf_direction = "WAIT"
        if isinstance(frame_15m, pd.DataFrame) and len(frame_15m) >= 20 and "Close" in frame_15m:
            c15 = pd.to_numeric(frame_15m["Close"], errors="coerce").dropna()
            if len(c15) >= 20:
                e9 = float(c15.ewm(span=9, adjust=False).mean().iloc[-1])
                e20 = float(c15.ewm(span=20, adjust=False).mean().iloc[-1])
                last15 = float(c15.iloc[-1])
                tf_direction = "UP" if last15 > e9 > e20 else "DOWN" if last15 < e9 < e20 else "WAIT"

        direction, status = "WAIT", "SLOW PRICE + VOLUME WATCH"
        reason = "Price range contracted while recent average volume increased; direction not yet confirmed"
        if up_break and tf_direction == "UP":
            direction, status = "UP", "UP CONFIRMED"
            reason = "Completed 5M upside breakout with strong candle/RVOL and aligned 15M trend"
        elif down_break and tf_direction == "DOWN":
            direction, status = "DOWN", "DOWN CONFIRMED"
            reason = "Completed 5M downside breakdown with strong candle/RVOL and aligned 15M trend"
        elif up_break or down_break:
            reason = "5M range break detected, but 15M trend alignment is missing; keep as WATCH"

        return {
            "Slow Volume Status": status, "Slow Volume Direction": direction,
            "Slow Volume Build %": round((vol_build - 1) * 100, 1),
            "Slow Volume RVOL": round(rvol, 2), "Slow Price Range %": round(range_pct, 3),
            "Slow Volume Signal Time (IST)": _last_candle_close_time(d, 5),
            "Slow Volume Reason": reason,
        }
    except Exception as exc:
        return {**empty, "Slow Volume Status": "CALCULATION ERROR",
                "Slow Volume Reason": str(exc)[:140]}



def _early_compression_agent(frame_5m, frame_15m=None, frame_1h=None, row=None):
    """Layer 1: detect pre-move compression/volume build before a breakout."""
    empty = {
        "Early Compression Status": "NO DATA", "Early Compression Direction": "WAIT",
        "Early Compression Score": 0, "Early Compression %": None,
        "Early Compression Volume Build": None, "Early Compression Signal Time (IST)": None,
        "Early Compression Reason": "Need at least 20 completed same-session 5M candles",
    }
    try:
        req = {"Time", "Open", "High", "Low", "Close", "Volume"}
        if not isinstance(frame_5m, pd.DataFrame) or not req.issubset(frame_5m.columns):
            return empty
        d = frame_5m[list(req)].copy()
        d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
        for col in ("Open", "High", "Low", "Close", "Volume"):
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna().sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        if d.empty:
            return empty
        same_day = d[d["Time"].dt.date == d["Time"].iloc[-1].date()].reset_index(drop=True)
        if len(same_day) < 20:
            out = dict(empty)
            out["Early Compression Status"] = "WAIT — SESSION WARM-UP"
            out["Early Compression Reason"] = f"Need 20 completed same-session 5M candles; have {len(same_day)}"
            return out
        recent = same_day.iloc[-6:]
        base = same_day.iloc[-18:-6]
        price = float(same_day["Close"].iloc[-1])
        base_range = float(base["High"].max() - base["Low"].min())
        recent_range = float(recent["High"].max() - recent["Low"].min())
        compression_pct = (recent_range / max(base_range, 1e-9)) * 100.0
        old_vol = float(base["Volume"].mean())
        recent_vol = float(recent["Volume"].tail(3).mean())
        volume_build = recent_vol / max(old_vol, 1e-9)
        c = same_day["Close"].astype(float)
        e9 = float(c.ewm(span=9, adjust=False).mean().iloc[-1])
        e21 = float(c.ewm(span=21, adjust=False).mean().iloc[-1])
        vwap = _vwap_last_session(same_day)
        up5 = e9 > e21 and np.isfinite(vwap) and price >= vwap
        down5 = e9 < e21 and np.isfinite(vwap) and price <= vwap

        def _tf_dir(frame):
            try:
                if not isinstance(frame, pd.DataFrame) or "Close" not in frame or len(frame) < 20:
                    return 0
                cc = pd.to_numeric(frame["Close"], errors="coerce").dropna()
                if len(cc) < 20:
                    return 0
                e_fast = float(cc.ewm(span=9, adjust=False).mean().iloc[-1])
                e_slow = float(cc.ewm(span=20, adjust=False).mean().iloc[-1])
                last = float(cc.iloc[-1])
                return 1 if last > e_fast > e_slow else -1 if last < e_fast < e_slow else 0
            except Exception:
                return 0
        d15, d1h = _tf_dir(frame_15m), _tf_dir(frame_1h)
        # Liquidity proximity is contextual evidence, not a directional trigger by itself.
        liq_bonus = 0
        if isinstance(row, dict):
            buy_level = _safe_num(row.get("1H Buy-side Liquidity"), np.nan)
            sell_level = _safe_num(row.get("1H Sell-side Liquidity"), np.nan)
            distances = [abs((level-price)/price)*100 for level in (buy_level, sell_level)
                         if np.isfinite(level) and price > 0]
            if distances and min(distances) <= LIQ_NEAR_PCT:
                liq_bonus = 8
        is_compressed = compression_pct <= 80.0
        direction = "UP" if up5 and d15 >= 0 and d1h >= 0 else "DOWN" if down5 and d15 <= 0 and d1h <= 0 else "WAIT"
        score = 0
        score += 25 if is_compressed else 0
        score += 20 if volume_build >= 1.20 else 12 if volume_build >= 1.10 else 0
        score += 20 if direction in ("UP", "DOWN") else 0
        score += 12 if (d15 == (1 if direction == "UP" else -1) and direction != "WAIT") else 0
        score += 10 if (d1h == (1 if direction == "UP" else -1) and direction != "WAIT") else 0
        score += liq_bonus
        score = min(100, int(score))
        active = is_compressed and volume_build >= 1.10 and direction in ("UP", "DOWN") and score >= 55
        return {
            "Early Compression Status": "PRE-BIG BUY WATCH" if active and direction == "UP" else "PRE-BIG SELL WATCH" if active else "WATCH" if is_compressed and volume_build >= 1.10 else "WAIT",
            "Early Compression Direction": direction,
            "Early Compression Score": score,
            "Early Compression %": round(compression_pct, 2),
            "Early Compression Volume Build": round(volume_build, 2),
            "Early Compression Signal Time (IST)": _last_candle_close_time(same_day, 5) if active else None,
            "Early Compression Reason": (f"5M range contraction {compression_pct:.1f}% of prior base; volume build {volume_build:.2f}x; "
                f"5M={'UP' if up5 else 'DOWN' if down5 else 'MIXED'}, 15M={d15:+d}, 1H={d1h:+d}; "
                f"1H liquidity proximity bonus={liq_bonus}. Screening score, not probability."),
        }
    except Exception as exc:
        out = dict(empty)
        out["Early Compression Reason"] = "Compression agent error: " + str(exc)[:120]
        return out


def _big_impulse_analysis(frame_5m, frame_15m=None, frame_1h=None):
    """Layer 2: detect an active directional impulse without waiting for a retest.
    Score is a screening rank, NOT a probability or entry recommendation.
    """
    empty = {
        "Impulse Status": "NO DATA", "Impulse Direction": "WAIT", "Impulse Score": 0,
        "Impulse ATR Move": None, "Impulse Efficiency": None, "Impulse RVOL": None,
        "Impulse Stage": "NONE", "Impulse Base Break": "NO",
        "Impulse Signal Time (IST)": None,
        "Impulse Reason": "Need 20 completed same-session 5M candles",
    }
    req = ["Time", "Open", "High", "Low", "Close", "Volume"]
    try:
        if not isinstance(frame_5m, pd.DataFrame) or not set(req).issubset(frame_5m.columns):
            return empty
        d = frame_5m[req].copy()
        d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
        for col in req[1:]:
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna().sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        if d.empty:
            return empty
        session = d[d["Time"].dt.date == d["Time"].iloc[-1].date()].reset_index(drop=True)
        if len(session) < 20:
            out = dict(empty)
            out["Impulse Status"] = "WAIT — SESSION WARM-UP"
            out["Impulse Reason"] = f"Need 20 same-session 5M candles; have {len(session)}"
            return out
        o, h, l, c, v = (session[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
        price = float(c.iloc[-1])
        previous_close = c.shift(1)
        tr = pd.concat([(h-l), (h-previous_close).abs(), (l-previous_close).abs()], axis=1).max(axis=1)
        atr = float(tr.tail(14).mean())
        if price <= 0 or not np.isfinite(atr) or atr <= 0:
            return empty
        n = 6
        move = price - float(c.iloc[-1-n])
        if abs(move) < 1e-9:
            out = dict(empty); out["Impulse Status"] = "WAIT"; out["Impulse Reason"] = "No directional 6-candle movement"
            return out
        atr_move = move / atr
        win = session.iloc[-n:]
        path = float((win["High"] - win["Low"]).sum())
        efficiency = abs(move) / path if path > 0 else 0.0
        up = move > 0
        direction = "UP" if up else "DOWN"
        candles_with = int((win["Close"] > win["Open"]).sum() if up else (win["Close"] < win["Open"]).sum())
        range_hi, range_lo = float(win["High"].max()), float(win["Low"].min())
        loc = (price-range_lo) / max(range_hi-range_lo, 1e-9)
        loc_ok = loc >= 0.70 if up else loc <= 0.30
        vol_base_slice = v.iloc[-23:-3] if len(v) >= 23 else v.iloc[:-3]
        base_vol = float(vol_base_slice.mean()) if len(vol_base_slice) else 0.0
        rvol = float(v.tail(3).mean()) / base_vol if base_vol > 0 else 0.0
        vwap = _vwap_last_session(session)
        ema9 = float(c.ewm(span=9, adjust=False).mean().iloc[-1])
        ema21 = float(c.ewm(span=21, adjust=False).mean().iloc[-1])
        trend_ok = bool(np.isfinite(vwap) and (price > vwap and ema9 > ema21 if up else price < vwap and ema9 < ema21))

        def _htf_direction(frame):
            try:
                if not isinstance(frame, pd.DataFrame) or "Close" not in frame:
                    return 0
                cc = pd.to_numeric(frame["Close"], errors="coerce").dropna()
                if len(cc) < 20:
                    return 0
                e20 = float(cc.ewm(span=20, adjust=False).mean().iloc[-1])
                return 1 if float(cc.iloc[-1]) > e20 else -1 if float(cc.iloc[-1]) < e20 else 0
            except Exception:
                return 0
        align15, align1h = _htf_direction(frame_15m), _htf_direction(frame_1h)
        wanted = 1 if up else -1
        opposed = align15 == -wanted or align1h == -wanted
        base = session.iloc[-18:-6]
        base_break = False
        if len(base) >= 10:
            base_hi, base_lo = float(base["High"].max()), float(base["Low"].min())
            base_width_pct = (base_hi-base_lo) / price * 100.0
            base_break = base_width_pct <= 1.2 and ((up and price > base_hi) or (not up and price < base_lo))
        extension_atr = abs(price-ema21) / atr
        extended = extension_atr > 3.5 or abs(atr_move) > 6.0
        score = min(30.0, abs(atr_move)/4.0*30.0)
        score += min(20.0, efficiency/0.6*20.0)
        score += 20 if rvol >= 2.0 else 12 if rvol >= 1.5 else 6 if rvol >= 1.2 else 0
        score += 15 if trend_ok else 0
        score += (8 if align15 == wanted else 0) + (7 if align1h == wanted else 0)
        score += 5 if base_break else 0
        score = int(min(100, round(score)))
        full = abs(atr_move) >= 2.5 and efficiency >= 0.40 and candles_with >= 4 and loc_ok and rvol >= 1.2 and trend_ok and not opposed
        building = abs(atr_move) >= 1.5 and rvol >= 1.0 and trend_ok and not opposed and candles_with >= 3
        if full:
            status = f"BIG IMPULSE {direction}"
        elif building:
            status = f"IMPULSE BUILDING {direction}"
        else:
            status, direction = "WAIT", "WAIT"
        stage = "NONE" if status == "WAIT" else "EXTENDED — DON'T CHASE" if extended else "EARLY / ACTIVE"
        return {
            "Impulse Status": status, "Impulse Direction": direction, "Impulse Score": score,
            "Impulse ATR Move": round(atr_move, 2), "Impulse Efficiency": round(efficiency, 2),
            "Impulse RVOL": round(rvol, 2), "Impulse Stage": stage,
            "Impulse Base Break": "YES" if base_break else "NO",
            "Impulse Signal Time (IST)": _last_candle_close_time(session, 5) if status != "WAIT" else None,
            "Impulse Reason": (f"6-bar move {atr_move:+.1f} ATR; efficiency {efficiency:.2f}; {candles_with}/6 candles with move; "
                f"RVOL {rvol:.2f}x; VWAP/EMA {'aligned' if trend_ok else 'not aligned'}; 15M {align15:+d}, 1H {align1h:+d}. "
                "Screening score, not probability."),
        }
    except Exception as exc:
        out = dict(empty)
        out["Impulse Reason"] = "Impulse error: " + str(exc)[:120]
        return out


def _extended_move_warning(impulse):
    """Layer 3: explicitly flag stretched moves to discourage late chasing."""
    stage = str((impulse or {}).get("Impulse Stage", "NONE")).upper()
    if "EXTENDED" in stage:
        return {"Extended Move Warning": "EXTENDED — DON'T CHASE", "Extended Move Reason": "Price is stretched versus EMA21/ATR; wait for a fresh setup."}
    if str((impulse or {}).get("Impulse Status", "")).startswith("BIG IMPULSE"):
        return {"Extended Move Warning": "ACTIVE — CHECK RISK", "Extended Move Reason": "Impulse is active; check distance to invalidation and avoid chasing."}
    return {"Extended Move Warning": "NOT EXTENDED", "Extended Move Reason": "No extension threshold triggered."}



def _common_indicator_engine(frames):
    """Strict, completed-candle common gate: 1H trend + 15M structure + 5M sweep/indicators."""
    out = {
        "Common Signal": "WAIT", "Common Direction": "WAIT",
        "Common Gate Status": "INSUFFICIENT DATA", "Common Gate Reason": "",
        "1H Common Trend": "NO DATA", "15M Common Structure": "NO DATA",
        "15M Common Trend": "NO DATA", "5M EMA Alignment": "NO DATA",
        "5M Liquidity Sweep": "NO DATA", "5M RSI 14": None,
        "5M ATR 14": None, "5M Volume SMA20": None,
        "5M RVOL SMA20": None, "Common Failed Checks": "",
        "Common Buy Watch": "NO", "Common Sell Watch": "NO",
    }
    required = ("Open", "High", "Low", "Close", "Volume")
    data = {}
    for tf in ("5M", "15M", "1H"):
        frame = frames.get(tf)
        if not isinstance(frame, pd.DataFrame) or frame.empty or not set(required).issubset(frame.columns):
            data[tf] = None
            continue
        d = frame.copy().sort_values("Time" if "Time" in frame.columns else frame.index.name or frame.columns[0]).reset_index(drop=True) if "Time" in frame.columns else frame.copy().reset_index(drop=True)
        for col in required:
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna(subset=list(required)).reset_index(drop=True)
        data[tf] = d if len(d) >= 30 else None

    if any(data.get(tf) is None for tf in ("5M", "15M", "1H")):
        missing = [tf for tf in ("5M", "15M", "1H") if data.get(tf) is None]
        out["Common Gate Reason"] = "Insufficient completed candles: " + ", ".join(missing)
        out["Common Failed Checks"] = out["Common Gate Reason"]
        return out

    def ema(series, period):
        return series.ewm(span=period, adjust=False, min_periods=period).mean()

    # 1H higher-timeframe context: completed 1H bars only (the downloader filters partial bars).
    h1 = data["1H"]
    c1 = h1["Close"].astype(float)
    e1 = {n: ema(c1, n) for n in (9, 21, 50, 200)}
    if any(pd.isna(v.iloc[-1]) for v in e1.values()):
        out["Common Gate Reason"] = "1H EMA200 warm-up: need at least 200 completed 1H candles"
        out["Common Failed Checks"] = out["Common Gate Reason"]
        return out
    bull_1h = c1.iloc[-1] > e1[50].iloc[-1] and e1[50].iloc[-1] > e1[200].iloc[-1] and e1[9].iloc[-1] > e1[21].iloc[-1]
    bear_1h = c1.iloc[-1] < e1[50].iloc[-1] and e1[50].iloc[-1] < e1[200].iloc[-1] and e1[9].iloc[-1] < e1[21].iloc[-1]
    out["1H Common Trend"] = "BULLISH" if bull_1h else "BEARISH" if bear_1h else "MIXED"
    # 15M directional structure: last five-bar swing window vs preceding five-bar window.
    m15 = data["15M"]
    if len(m15) < 11:
        out["Common Gate Reason"] = "15M structure warm-up: need at least 11 completed candles"
        out["Common Failed Checks"] = out["Common Gate Reason"]
        return out
    prev15, recent15 = m15.iloc[-11:-6], m15.iloc[-6:-1]
    hh = float(recent15["High"].max()) > float(prev15["High"].max())
    hl = float(recent15["Low"].min()) > float(prev15["Low"].min())
    lh = float(recent15["High"].max()) < float(prev15["High"].max())
    ll = float(recent15["Low"].min()) < float(prev15["Low"].min())
    bull_structure, bear_structure = hh and hl, lh and ll
    ok_buy_struct = not bear_structure    # LH + LL కాకపోతే చాలు
    ok_sell_struct = not bull_structure   # HH + HL కాకపోతే చాలు
    c15 = m15["Close"].astype(float)
    e15_9, e15_21, e15_50 = ema(c15, 9), ema(c15, 21), ema(c15, 50)
    bull_15m = c15.iloc[-1] > e15_50.iloc[-1] and e15_9.iloc[-1] > e15_21.iloc[-1] > e15_50.iloc[-1]
    bear_15m = c15.iloc[-1] < e15_50.iloc[-1] and e15_9.iloc[-1] < e15_21.iloc[-1] < e15_50.iloc[-1]
    out["15M Common Structure"] = "HH + HL" if bull_structure else "LH + LL" if bear_structure else "MIXED"
    out["15M Common Trend"] = "BULLISH" if bull_15m else "BEARISH" if bear_15m else "MIXED"
    # A mixed higher-timeframe state may pass only when the other timeframe
    # provides positive directional alignment; two mixed/neutral frames cannot pass.
    ok_buy_trend = bool(bull_1h or bull_15m)
    ok_sell_trend = bool(bear_1h or bear_15m)
    ok_buy_15m = not bear_15m
    ok_sell_15m = not bull_15m
    ok_buy_1h = not bear_1h
    ok_sell_1h = not bull_1h

    # 5M entry trigger: EMA stack, RSI, ATR, volume and a sweep/reclaim or sweep/rejection.
    m5 = data["5M"]
    c5 = m5["Close"].astype(float)
    o5 = m5["Open"].astype(float)
    h5 = m5["High"].astype(float)
    l5 = m5["Low"].astype(float)
    v5 = m5["Volume"].astype(float)
    e5 = {n: ema(c5, n) for n in (9, 21, 50, 200)}
    if any(pd.isna(v.iloc[-1]) for v in e5.values()):
        out["Common Gate Reason"] = "5M EMA200 warm-up: need at least 200 completed 5M candles"
        out["Common Failed Checks"] = out["Common Gate Reason"]
        return out
    bull_ema = e5[9].iloc[-1] > e5[21].iloc[-1] and c5.iloc[-1] > e5[21].iloc[-1]
    bear_ema = e5[9].iloc[-1] < e5[21].iloc[-1] and c5.iloc[-1] < e5[21].iloc[-1]
    out["5M EMA Alignment"] = "BULLISH PASS" if bull_ema else "BEARISH PASS" if bear_ema else "MIXED / FAIL"

    rsi5 = _rsi(c5)
    rsi_now = float(rsi5.iloc[-1]) if pd.notna(rsi5.iloc[-1]) else float("nan")
    prev_vol_avg = v5.shift(1).rolling(20, min_periods=20).mean().iloc[-1]
    vol_avg = float(prev_vol_avg) if pd.notna(prev_vol_avg) else float("nan")
    if np.isfinite(vol_avg):
        vol_avg = _slot_volume_baseline(m5, vol_avg)
    rvol = float(v5.iloc[-1] / vol_avg) if vol_avg and np.isfinite(vol_avg) and vol_avg > 0 else float("nan")
    prev_close = c5.shift(1)
    tr = pd.concat([(h5-l5), (h5-prev_close).abs(), (l5-prev_close).abs()], axis=1).max(axis=1)
    atr_series = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    atr_now = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else float("nan")
    out["5M RSI 14"] = round(rsi_now, 2) if np.isfinite(rsi_now) else None
    out["5M ATR 14"] = round(atr_now, 2) if np.isfinite(atr_now) else None
    out["5M Volume SMA20"] = round(vol_avg, 2) if np.isfinite(vol_avg) else None
    out["5M RVOL SMA20"] = round(rvol, 2) if np.isfinite(rvol) else None

    # Sweep can occur on the latest completed bar, or on the prior bar followed
    # by a completed 5M continuation candle. This matches the scanner's existing
    # sweep-then-next-bar confirmation sequence instead of requiring two events
    # to happen on the same candle.
    prior_low = float(l5.iloc[-6:-1].min())
    prior_high = float(h5.iloc[-6:-1].max())
    bull_sweep_now = float(l5.iloc[-1]) < prior_low and float(c5.iloc[-1]) > prior_low and float(c5.iloc[-1]) > float(o5.iloc[-1])
    bear_sweep_now = float(h5.iloc[-1]) > prior_high and float(c5.iloc[-1]) < prior_high and float(c5.iloc[-1]) < float(o5.iloc[-1])
    prior5_low = float(l5.iloc[-7:-2].min())
    prior5_high = float(h5.iloc[-7:-2].max())
    bull_sweep_prev = (float(l5.iloc[-2]) < prior5_low and float(c5.iloc[-2]) > prior5_low
                       and float(c5.iloc[-2]) > float(o5.iloc[-2])
                       and float(c5.iloc[-1]) > float(h5.iloc[-2]) and float(c5.iloc[-1]) > float(o5.iloc[-1]))
    bear_sweep_prev = (float(h5.iloc[-2]) > prior5_high and float(c5.iloc[-2]) < prior5_high
                       and float(c5.iloc[-2]) < float(o5.iloc[-2])
                       and float(c5.iloc[-1]) < float(l5.iloc[-2]) and float(c5.iloc[-1]) < float(o5.iloc[-1]))
    bull_sweep = bull_sweep_now or bull_sweep_prev
    bear_sweep = bear_sweep_now or bear_sweep_prev
    out["5M Liquidity Sweep"] = (
        "SELL-SIDE SWEPT + RECLAIMED" if bull_sweep_now else
        "BUY-SIDE SWEPT + REJECTED" if bear_sweep_now else
        "SELL-SIDE SWEEP + NEXT 5M CONFIRM" if bull_sweep_prev else
        "BUY-SIDE SWEEP + NEXT 5M CONFIRM" if bear_sweep_prev else
        "NO CONFIRMED SWEEP"
    )

    # Provisional watch: all trend/momentum/volume filters align, but the sweep trigger is still pending.
    base_buy = ok_buy_trend and ok_buy_1h and ok_buy_15m and ok_buy_struct and bull_ema and np.isfinite(rsi_now) and 45 < rsi_now <= 72 and np.isfinite(rvol) and rvol > 1.0
    base_sell = ok_sell_trend and ok_sell_1h and ok_sell_15m and ok_sell_struct and bear_ema and np.isfinite(rsi_now) and 28 <= rsi_now < 55 and np.isfinite(rvol) and rvol > 1.0
    out["Common Buy Watch"] = "BUY WATCH — SWEEP PENDING" if base_buy and not bull_sweep else "NO"
    out["Common Sell Watch"] = "SELL WATCH — SWEEP PENDING" if base_sell and not bear_sweep else "NO"

    buy_checks = {
        "At least one of 1H/15M trend positively bullish": ok_buy_trend,
        "1H trend not bearish": ok_buy_1h,
        "15M structure not LH+LL": ok_buy_struct,
        "15M trend not bearish": ok_buy_15m,
        "5M EMA9 > EMA21; price > EMA21": bull_ema,
        "5M sell-side liquidity sweep + reclaim": bull_sweep,
        "RSI 14 between 45 and 72": np.isfinite(rsi_now) and 45 < rsi_now <= 72,
        "Volume above prior 20-bar SMA": np.isfinite(rvol) and rvol > 1.0,
        "ATR 14 available": np.isfinite(atr_now) and atr_now > 0,
    }
    sell_checks = {
        "At least one of 1H/15M trend positively bearish": ok_sell_trend,
        "1H trend not bullish": ok_sell_1h,
        "15M structure not HH+HL": ok_sell_struct,
        "15M trend not bullish": ok_sell_15m,
        "5M EMA9 < EMA21; price < EMA21": bear_ema,
        "5M buy-side liquidity sweep + rejection": bear_sweep,
        "RSI 14 between 28 and 55": np.isfinite(rsi_now) and 28 <= rsi_now < 55,
        "Volume above prior 20-bar SMA": np.isfinite(rvol) and rvol > 1.0,
        "ATR 14 available": np.isfinite(atr_now) and atr_now > 0,
    }
    if all(buy_checks.values()):
        direction, failed, status = "BUY", [], "PASS"
    elif all(sell_checks.values()):
        direction, failed, status = "SELL", [], "PASS"
    else:
        direction, status = "WAIT", "FAIL"
        # Report the more plausible side's failed checks; if neither side has alignment, show both contexts.
        buy_fail = [name for name, ok in buy_checks.items() if not ok]
        sell_fail = [name for name, ok in sell_checks.items() if not ok]
        buy_score = sum(buy_checks.values())
        sell_score = sum(sell_checks.values())
        failed = ["BUY: " + x for x in buy_fail] if buy_score >= sell_score else ["SELL: " + x for x in sell_fail]
    out["Common Direction"] = direction
    out["Common Signal"] = direction if direction in ("BUY", "SELL") else "WAIT"
    out["Common Gate Status"] = status
    out["Common Failed Checks"] = "; ".join(failed)
    out["Common Gate Reason"] = "All strict common checks passed" if status == "PASS" else "; ".join(failed)
    return out

# =====================================================================
# CHART OBSERVATION (additive): OB zones + liquidity + Gann 90/180/270/360
# price-reaction detector on completed 15M candles. Informational only;
# never changes Final Signal / Action Signal.
# =====================================================================
GANN_BASE_OVERRIDE = {}   # e.g. {"PRESTIGE": 1701.35}  <- base read from your Pine indicator
GANN_DEGREES = (90, 180, 270, 360)


def _gann_levels(base, steps_below=1, steps_above=1):
    """Square-of-9 style ladder: level = (sqrt(base) + deg/180)^2, verified on the chart."""
    if not np.isfinite(base) or base <= 0:
        return []
    root, out = math.sqrt(base), []
    for cycle in range(-steps_below, steps_above + 1):
        for deg in GANN_DEGREES:
            total = cycle * 360 + deg
            level = (root + total / 180.0) ** 2
            out.append((f"{total % 360 or 360}deg" if cycle == 0 else f"{total}deg", level))
    return out


def _order_blocks_15m(d, lookback=40):
    """Last opposing candle before a displacement that closes beyond the prior swing."""
    bull, bear = None, None
    n = len(d)
    start = max(6, n - lookback)
    for i in range(n - 3, start - 1, -1):
        c = d.iloc[i]
        later = d.iloc[i + 1:i + 4]
        prior_hi = float(d["High"].iloc[max(0, i - 5):i].max())
        prior_lo = float(d["Low"].iloc[max(0, i - 5):i].min())
        if bull is None and c["Close"] < c["Open"] and float(later["Close"].max()) > prior_hi:
            bull = (float(c["Low"]), float(c["High"]), str(c["Time"])[:16])
        if bear is None and c["Close"] > c["Open"] and float(later["Close"].min()) < prior_lo:
            bear = (float(c["Low"]), float(c["High"]), str(c["Time"])[:16])
        if bull and bear:
            break
    return bull, bear


def _chart_observation(frame_15m, row=None, recent=8):
    out = {"Chart Observation": "NO DATA", "Obs Bias": "WAIT",
           "Obs Gann Base": None, "Obs Nearest Gann": None,
           "Obs Bull OB": None, "Obs Bear OB": None}
    req = {"Time", "Open", "High", "Low", "Close"}
    try:
        row = row or {}
        if not isinstance(frame_15m, pd.DataFrame) or not req.issubset(frame_15m.columns) or len(frame_15m) < 40:
            return out
        d = frame_15m.sort_values("Time").reset_index(drop=True).tail(120).reset_index(drop=True)
        for col in ("Open", "High", "Low", "Close"):
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna(subset=["Open", "High", "Low", "Close"]).reset_index(drop=True)
        if len(d) < 40:
            return out
        price = float(d["Close"].iloc[-1])
        symbol = str(row.get("Symbol", "")).upper()
        base = float(GANN_BASE_OVERRIDE.get(symbol, np.nan))
        base_note = "override"
        if not np.isfinite(base):
            base = float(d["Low"].tail(100).min())   # approximation; set GANN_BASE_OVERRIDE for exact match
            base_note = "auto-low (approx)"
        gann_levels = [(f"Gann {n}", v) for n, v in _gann_levels(base)]
        levels = list(gann_levels)
        for key, name in (("15M Buy-side Liquidity", "BUY-side liq"), ("15M Sell-side Liquidity", "SELL-side liq"),
                          ("1H Buy-side Liquidity", "1H BUY-side liq"), ("1H Sell-side Liquidity", "1H SELL-side liq")):
            v = _safe_num(row.get(key), np.nan)
            if np.isfinite(v):
                levels.append((name, v))
        bull_ob, bear_ob = _order_blocks_15m(d)
        if bull_ob:
            out["Obs Bull OB"] = f"{bull_ob[0]:.2f}-{bull_ob[1]:.2f}"
            levels.append(("Bullish OB top", bull_ob[1]))
            levels.append(("Bullish OB low", bull_ob[0]))
        if bear_ob:
            out["Obs Bear OB"] = f"{bear_ob[0]:.2f}-{bear_ob[1]:.2f}"
            levels.append(("Bearish OB low", bear_ob[0]))
            levels.append(("Bearish OB top", bear_ob[1]))
        near_gann = min(gann_levels, key=lambda x: abs(x[1] - price)) if gann_levels else None
        notes, bias_up, bias_dn = [], 0, 0
        tail = d.tail(recent)
        for name, lvl in levels:
            if abs(lvl - price) / price > 0.02:       # ignore levels farther than 2%
                continue
            for _, c in tail.iloc[::-1].iterrows():
                hi, lo, cl, op = float(c["High"]), float(c["Low"]), float(c["Close"]), float(c["Open"])
                if not (lo <= lvl <= hi):
                    continue
                t = str(c["Time"])[11:16]
                if lo < lvl and cl > lvl and (min(op, cl) - lo) > abs(cl - op):
                    notes.append(f"{name} {lvl:.2f}: sweep + reclaim UP @{t}"); bias_up += 1
                elif hi > lvl and cl < lvl and (hi - max(op, cl)) > abs(cl - op):
                    notes.append(f"{name} {lvl:.2f}: sweep + rejection DOWN @{t}"); bias_dn += 1
                elif cl > lvl and op < lvl:
                    notes.append(f"{name} {lvl:.2f}: close above (break) @{t}"); bias_up += 1
                elif cl < lvl and op > lvl:
                    notes.append(f"{name} {lvl:.2f}: close below (break) @{t}"); bias_dn += 1
                else:
                    notes.append(f"{name} {lvl:.2f}: touched @{t}")
                break
        in_bull = bull_ob and bull_ob[0] <= price <= bull_ob[1]
        in_bear = bear_ob and bear_ob[0] <= price <= bear_ob[1]
        if in_bull:
            notes.append("price inside Bullish OB"); bias_up += 1
        if in_bear:
            notes.append("price inside Bearish OB"); bias_dn += 1
        bias = "UP" if bias_up > bias_dn else "DOWN" if bias_dn > bias_up else "WAIT"
        out.update({
            "Chart Observation": "; ".join(notes[:6]) if notes else "No level reaction in last %d candles" % recent,
            "Obs Bias": bias,
            "Obs Gann Base": f"{base:.2f} ({base_note})",
            "Obs Nearest Gann": f"{near_gann[0]} {near_gann[1]:.2f}" if near_gann else None,
        })
        return out
    except Exception as exc:
        out["Chart Observation"] = "Observation error: " + str(exc)[:100]
        return out



def _ob_rejection_price_action(frame, timeframe="15M"):
    """Detect completed-candle OB retests and top/bottom price rejection.

    This is an additive research layer. It does not alter the existing 17-agent
    signals, Final Signal, Action Signal, entry, stop-loss, or target logic.
    Strength values are heuristic scores, not probabilities.
    """
    empty = {
        "Bullish OB Zone": "NONE",
        "Bearish OB Zone": "NONE",
        "OB Status": "NO ACTIVE RETEST",
        "Top Rejection": "NO",
        "Bottom Rejection": "NO",
        "Rejection Strength": 0,
        "PA Direction": "SIDEWAYS",
        "PA Direction Score": 0,
        "PA Reason": "Insufficient completed candles",
    }
    required = {"Open", "High", "Low", "Close", "Volume"}
    if not isinstance(frame, pd.DataFrame) or frame.empty or not required.issubset(frame.columns):
        return empty.copy()

    d = frame.copy()
    if "Time" in d.columns:
        d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
        d = d.dropna(subset=["Time"]).sort_values("Time")
        d = d.drop_duplicates("Time", keep="last")
    for col in required:
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=list(required)).reset_index(drop=True)
    if len(d) < 30:
        result = empty.copy()
        result["PA Reason"] = f"Need 30 completed {timeframe} candles; have {len(d)}"
        return result

    o = d["Open"].to_numpy(dtype=float)
    h = d["High"].to_numpy(dtype=float)
    l = d["Low"].to_numpy(dtype=float)
    c = d["Close"].to_numpy(dtype=float)
    v = d["Volume"].to_numpy(dtype=float)
    op, hi, lo, cl = float(o[-1]), float(h[-1]), float(l[-1]), float(c[-1])
    if cl <= 0 or hi <= lo:
        return empty.copy()

    body = abs(cl - op)
    candle_range = max(hi - lo, 1e-9)
    upper_wick = max(0.0, hi - max(op, cl))
    lower_wick = max(0.0, min(op, cl) - lo)

    previous_close = np.roll(c, 1)
    previous_close[0] = c[0]
    true_range = np.maximum(h - l, np.maximum(np.abs(h - previous_close), np.abs(l - previous_close)))
    atr = float(np.nanmean(true_range[-14:]))
    if not np.isfinite(atr) or atr <= 0:
        atr = candle_range

    avg_volume = float(np.nanmean(v[-21:-1]))
    rvol = float(v[-1] / avg_volume) if avg_volume > 0 else 0.0

    # Search only prior completed candles. The latest candle is the retest/trigger,
    # not an OB candidate. The most recent opposing candle followed by displacement
    # is selected; no future candles beyond the current dataframe are accessed.
    start = max(0, len(d) - 21)
    bullish_ob = None
    bearish_ob = None
    for idx in range(len(d) - 2, start - 1, -1):
        later_closes = c[idx + 1:]
        if bullish_ob is None and o[idx] > c[idx] and np.nanmax(later_closes) > h[idx]:
            bullish_ob = (float(l[idx]), float(h[idx]))
        if bearish_ob is None and c[idx] > o[idx] and np.nanmin(later_closes) < l[idx]:
            bearish_ob = (float(l[idx]), float(h[idx]))
        if bullish_ob is not None and bearish_ob is not None:
            break

    bullish_text = f"{bullish_ob[0]:.2f} - {bullish_ob[1]:.2f}" if bullish_ob else "NONE"
    bearish_text = f"{bearish_ob[0]:.2f} - {bearish_ob[1]:.2f}" if bearish_ob else "NONE"

    bull_touch = bullish_ob is not None and lo <= bullish_ob[1] and hi >= bullish_ob[0]
    bear_touch = bearish_ob is not None and hi >= bearish_ob[0] and lo <= bearish_ob[1]
    bull_broken = bullish_ob is not None and cl < bullish_ob[0]
    bear_broken = bearish_ob is not None and cl > bearish_ob[1]
    bull_retest = bool(bull_touch and cl > op and cl >= bullish_ob[0])
    bear_retest = bool(bear_touch and cl < op and cl <= bearish_ob[1])

    if bull_retest and bear_retest:
        ob_status = "CONFLICTING OB — WAIT"
    elif bull_retest:
        ob_status = "BULLISH OB RETEST"
    elif bear_retest:
        ob_status = "BEARISH OB RETEST"
    elif bull_broken:
        ob_status = "BULLISH OB BROKEN"
    elif bear_broken:
        ob_status = "BEARISH OB BROKEN"
    elif bull_touch or bear_touch:
        ob_status = "OB TOUCH — WAIT"
    else:
        ob_status = "NO ACTIVE RETEST"

    # Prior 20 completed candles define local resistance/support. The current
    # candle must wick through/near the level and close back inside it.
    resistance = float(np.nanmax(h[-21:-1]))
    support = float(np.nanmin(l[-21:-1]))
    tolerance = max(atr * 0.25, cl * 0.001)
    top_rejection = bool(
        hi >= resistance - tolerance and cl < resistance and cl < op
        and upper_wick >= max(body * 1.2, candle_range * 0.30)
    )
    bottom_rejection = bool(
        lo <= support + tolerance and cl > support and cl > op
        and lower_wick >= max(body * 1.2, candle_range * 0.30)
    )

    up_score = 35 if bull_retest else 0
    down_score = 35 if bear_retest else 0
    reasons = []
    if bull_retest:
        reasons.append("Bullish OB retest")
    if bear_retest:
        reasons.append("Bearish OB retest")
    if bottom_rejection:
        up_score += 35
        reasons.append("Bottom price rejection")
    if top_rejection:
        down_score += 35
        reasons.append("Top price rejection")
    if bottom_rejection and rvol >= 1.5:
        up_score += 10
        reasons.append("Bottom rejection RVOL confirmed")
    if top_rejection and rvol >= 1.5:
        down_score += 10
        reasons.append("Top rejection RVOL confirmed")

    up_score = min(100, up_score)
    down_score = min(100, down_score)
    if up_score >= 35 and down_score >= 35:
        direction = "SIDEWAYS"
        score = max(up_score, down_score)
        reasons.append("Conflicting bullish and bearish evidence")
    elif up_score >= 35:
        direction, score = "UP", up_score
    elif down_score >= 35:
        direction, score = "DOWN", down_score
    else:
        direction, score = "SIDEWAYS", 0
        reasons.append("No qualifying OB retest or rejection")

    return {
        "Bullish OB Zone": bullish_text,
        "Bearish OB Zone": bearish_text,
        "OB Status": ob_status,
        "Top Rejection": "YES" if top_rejection else "NO",
        "Bottom Rejection": "YES" if bottom_rejection else "NO",
        "Rejection Strength": max(up_score, down_score),
        "PA Direction": direction,
        "PA Direction Score": int(score),
        "PA Reason": "; ".join(reasons),
    }


def _combine_price_action_direction(row):
    """Combine 1H context, 15M confirmation and 5M trigger as an additive view."""
    weights = {"1H": 0.35, "15M": 0.40, "5M": 0.25}
    up_score = 0.0
    down_score = 0.0
    directions = {}
    reasons = []
    for tf, weight in weights.items():
        direction = str(row.get(f"{tf} PA Direction", "SIDEWAYS") or "SIDEWAYS").upper()
        score = max(0.0, min(100.0, _safe_num(row.get(f"{tf} PA Direction Score"), 0.0)))
        directions[tf] = direction
        if direction == "UP":
            up_score += weight * score
        elif direction == "DOWN":
            down_score += weight * score
        reason = str(row.get(f"{tf} PA Reason", "") or "").strip()
        if reason and reason != "Insufficient completed candles":
            reasons.append(f"{tf}: {reason}")

    difference = up_score - down_score
    if up_score >= 45 and difference >= 15:
        direction, strength = "UP", round(up_score)
    elif down_score >= 45 and difference <= -15:
        direction, strength = "DOWN", round(down_score)
    else:
        direction, strength = "SIDEWAYS", round(max(up_score, down_score))

    aligned = all(directions[tf] == direction for tf in ("1H", "15M", "5M"))
    if direction == "SIDEWAYS":
        status = "WAIT"
    elif aligned and strength >= 60:
        status = "CONFIRMED"
    else:
        status = "WATCH"

    return {
        "Price Direction": direction,
        "Direction Score": int(strength),
        "Prediction Status": status,
        "Prediction Reason": " | ".join(reasons) if reasons else "Insufficient price-action confirmation",
    }

def _make_result_row(symbol, yahoo_symbol, payload):
    frames = payload.get("frames", {})
    quality = _data_quality_gate(frames)
    regime = _market_regime_analysis(frames.get("15M", pd.DataFrame()))
    analyses = {tf: _analyse_timeframe(frames.get(tf, pd.DataFrame()), timeframe=tf) for tf in TIMEFRAMES}
    valid = quality["status"] == "PASS" and all(
        analyses[tf]["direction"] != "NO DATA" for tf in TIMEFRAMES
    )

    weighted = 0.0
    if not valid:
        final_signal, strength = "NO DATA", 0
    else:
        weights = {"5M": .25, "15M": .45, "1H": .30}
        weighted = sum(analyses[tf]["score"] * weights[tf] for tf in weights)
        directions = [analyses[tf]["direction"] for tf in weights]
        buy_tf, sell_tf = directions.count("BUY"), directions.count("SELL")
        pre_buy = sum(analyses[tf]["agents"]["Pre-Big Movement"]["direction"] == "PRE-BIG BUY" for tf in weights)
        pre_sell = sum(analyses[tf]["agents"]["Pre-Big Movement"]["direction"] == "PRE-BIG SELL" for tf in weights)

        # High-selectivity live entry gate:
        # 5M is the trigger, 15M must confirm, and 1H must not oppose.
        # This intentionally produces fewer signals rather than forcing trades.
        d5, d15, d1h = directions
        if d5 == "BUY" and d15 == "BUY" and d1h != "SELL" and weighted >= 5:
            final_signal = "BUY"
        elif d5 == "SELL" and d15 == "SELL" and d1h != "BUY" and weighted <= -5:
            final_signal = "SELL"
        # PRE-BIG remains an early watch, never a confirmed entry.
        elif pre_buy >= 2 and sell_tf == 0 and weighted > 0:
            final_signal = "PRE-BIG BUY"
        elif pre_sell >= 2 and buy_tf == 0 and weighted < 0:
            final_signal = "PRE-BIG SELL"
        else:
            final_signal = "WAIT"
        strength = min(100, round(abs(weighted) / 20 * 100))

    # Signal timestamp is the close time of the latest completed 15M candle.
    # Entry/SL are populated only for actionable BUY/SELL signals.
    entry_price = None
    stop_loss = None
    atr_15m = None
    frame_5m = frames.get("5M", pd.DataFrame())
    frame_15m = frames.get("15M", pd.DataFrame())
    frame_1h = frames.get("1H", pd.DataFrame())
    # Signal Time is explicitly the latest completed 15M candle CLOSE, not scan-run time.
    signal_time = _last_candle_close_time(frame_15m, 15)
    candle_close_5m = _last_candle_close_time(frame_5m, 5)
    candle_close_15m = _last_candle_close_time(frame_15m, 15)
    candle_close_1h = _last_candle_close_time(frame_1h, 60)
    if frame_15m is not None and not frame_15m.empty:
        try:
            high = frame_15m["High"].astype(float)
            low = frame_15m["Low"].astype(float)
            close = frame_15m["Close"].astype(float)
            open_ = frame_15m["Open"].astype(float)
            day = pd.to_datetime(frame_15m["Time"]).dt.date
            first_bar = day.ne(day.shift(1))
            previous_close = close.shift(1).where(~first_bar, open_)
            true_range = pd.concat(
                [(high - low), (high - previous_close).abs(), (low - previous_close).abs()],
                axis=1,
            ).max(axis=1)
            # Wilder smoothing matches the regime/ADX ATR implementation.
            atr_value = true_range.ewm(alpha=1/14, adjust=False, min_periods=14).mean().iloc[-1]
            if pd.notna(atr_value) and float(atr_value) > 0:
                atr_15m = float(atr_value)
        except Exception:
            atr_15m = None

    if final_signal in ("BUY", "PRE-BIG BUY") and analyses["15M"]["close"] is not None and atr_15m:
        entry_price = float(analyses["15M"]["close"])
        stop_loss = entry_price - (1.5 * atr_15m)
    elif final_signal in ("SELL", "PRE-BIG SELL") and analyses["15M"]["close"] is not None and atr_15m:
        entry_price = float(analyses["15M"]["close"])
        stop_loss = entry_price + (1.5 * atr_15m)

    row = {
        "Symbol": symbol, "Yahoo Symbol": yahoo_symbol, "Final Signal": final_signal,
        "Signal Time (IST)": signal_time,
        "5M Candle Close (IST)": candle_close_5m,
        "5M Candle High": _safe_num(frame_5m["High"].iloc[-1], np.nan) if isinstance(frame_5m, pd.DataFrame) and not frame_5m.empty else None,
        "5M Candle Low": _safe_num(frame_5m["Low"].iloc[-1], np.nan) if isinstance(frame_5m, pd.DataFrame) and not frame_5m.empty else None,
        "15M Candle Close (IST)": candle_close_15m,
        "1H Candle Close (IST)": candle_close_1h,
        "Entry Price": round(entry_price, 2) if entry_price is not None else None,
        "Stop Loss": round(stop_loss, 2) if stop_loss is not None else None,
        "15M ATR": round(atr_15m, 2) if atr_15m is not None else None,
        "Consensus Score": round(weighted, 2), "Confirmation Strength %": strength,
        "5M": analyses["5M"]["direction"], "15M": analyses["15M"]["direction"],
        "1H": analyses["1H"]["direction"], "5M Score": analyses["5M"]["score"],
        "15M Score": analyses["15M"]["score"], "1H Score": analyses["1H"]["score"],
        "5M Candles": analyses["5M"]["candles"], "15M Candles": analyses["15M"]["candles"],
        "1H Candles": analyses["1H"]["candles"],
        "Last Price": analyses["5M"]["close"] if analyses["5M"].get("close") is not None else analyses["15M"]["close"],
        "15M Close": analyses["15M"]["close"],
        "15M RSI": analyses["15M"]["rsi"], "Errors": " | ".join(payload.get("errors", [])),
        "Data Quality": quality["status"],
        "Data Quality Reason": quality["reason"],
        "Market Regime": regime["regime"],
        "Regime Strength": regime["strength"],
        "Regime ADX": regime["adx"],
        "Regime ATR %": regime["atr_pct"],
        "Regime BB Width %": regime["bb_width_pct"],
        "Regime Reason": regime["reason"],
    }
    # ADDITIVE PRICE-ACTION LAYER: preserves existing 17-agent and trade signals.
    for tf in TIMEFRAMES:
        pa_result = _ob_rejection_price_action(frames.get(tf, pd.DataFrame()), timeframe=tf)
        for key, value in pa_result.items():
            row[f"{tf} {key}"] = value
    row.update(_combine_price_action_direction(row))

    # Causal 5M features are shared by the ML training and inference paths.
    ml_features = _real_ai_feature_frame(frame_5m)
    if not ml_features.empty:
        for feature_name in AI_FEATURE_COLUMNS:
            value = ml_features[feature_name].iloc[-1]
            row[feature_name] = float(value) if pd.notna(value) else None
    else:
        for feature_name in AI_FEATURE_COLUMNS:
            row[feature_name] = None
    row.update(_early_20m_analysis(payload.get("early_1m", pd.DataFrame())))
    row["1M Candle Close (IST)"] = _last_candle_close_time(payload.get("early_1m", pd.DataFrame()), 1)
    row.update(_prebig_5m_analysis(frame_5m))
    row.update(_slow_price_volume_analysis(frame_5m, frame_15m))
    row.update(_advanced_big_movement_analysis(frame_5m, frame_15m, frame_1h))
    impulse_result = _big_impulse_analysis(frame_5m, frame_15m, frame_1h)
    row.update(impulse_result)
    row.update(_extended_move_warning(impulse_result))
    row.update(_amd_stage_analysis(frame_5m, frame_15m))
    row.update(_directional_pre_move_engine(frame_5m))
    pre_direction = row.get("Pre-Move Direction", "WAIT")
    direction_15m = analyses["15M"]["direction"]
    if pre_direction == "UP":
        row["Pre-Move 15M Alignment"] = (
            "ALIGNED" if direction_15m == "BUY"
            else "NOT ALIGNED" if direction_15m == "SELL" else "WAIT"
        )
    elif pre_direction == "DOWN":
        row["Pre-Move 15M Alignment"] = (
            "ALIGNED" if direction_15m == "SELL"
            else "NOT ALIGNED" if direction_15m == "BUY" else "WAIT"
        )
    else:
        row["Pre-Move 15M Alignment"] = "NOT APPLICABLE"
    # A 1.5R target is displayed only when the source row has a valid entry/stop pair.
    entry_for_target = _safe_num(row.get("Entry Price"), np.nan)
    stop_for_target = _safe_num(row.get("Stop Loss"), np.nan)
    side_for_target = str(row.get("Final Signal", "")).upper()
    if np.isfinite(entry_for_target) and np.isfinite(stop_for_target) and entry_for_target > 0 and stop_for_target > 0:
        risk_for_target = abs(entry_for_target - stop_for_target)
        if risk_for_target > 0 and side_for_target in ("BUY", "PRE-BIG BUY") and stop_for_target < entry_for_target:
            row["Target Price"] = round(entry_for_target + 1.5 * risk_for_target, 2)
        elif risk_for_target > 0 and side_for_target in ("SELL", "PRE-BIG SELL") and stop_for_target > entry_for_target:
            row["Target Price"] = round(entry_for_target - 1.5 * risk_for_target, 2)
        else:
            row["Target Price"] = None
    else:
        row["Target Price"] = None
    # New early-decision layer is additive; legacy Final Signal and Action Signal stay untouched.
    row.update(_early_signal_decision(row))
    for tf in TIMEFRAMES:
        liquidity = _liquidity_levels_and_sweeps(frames.get(tf, pd.DataFrame()), timeframe_minutes=TIMEFRAMES[tf][1])
        for key, value in liquidity.items():
            row[f"{tf} {key}"] = value
    # Stable 5M RVOL alias consumed by liquidity-touch/event capture and dashboard tables.
    _rvol_5m_primary = _safe_num(row.get("5M RVOL"), np.nan)
    if not np.isfinite(_rvol_5m_primary):
        _rvol_5m_primary = _safe_num(row.get("5M RVOL SMA20"), np.nan)
    row["5M RVOL"] = round(float(_rvol_5m_primary), 2) if np.isfinite(_rvol_5m_primary) else None
    # 1H defines the liquidity context; completed 5M candles provide the entry confirmation.
    liq_confirmation = _one_hour_liquidity_5m_confirmation(frame_5m, frame_1h, rvol_min=2.0)
    if quality["status"] != "PASS":
        liq_confirmation["1H→5M Signal"] = "WAIT"
        liq_confirmation["1H→5M Confirmation"] = "NOT CONFIRMED"
        liq_confirmation["1H→5M Liquidity Setup"] = "WAIT — DATA QUALITY FAIL"
        liq_confirmation["1H→5M Reason"] = (
            "Data Quality Gate failed: " + str(quality.get("reason", "invalid or stale candles"))[:140]
        )
    row.update(liq_confirmation)
    # Keep simple unprefixed fields for the main report, using 15M as the reference.
    row.update(_liquidity_levels_and_sweeps(frame_15m, timeframe_minutes=15))
    # Additive Pine-compatible 15M pivot/sweep calculation; legacy liquidity fields stay intact.
    row.update(_pine_15m_liquidity_engine(frame_15m, pivot_len=5, atr_len=14, equal_atr_tolerance=0.15))
    row.update(_early_compression_agent(frame_5m, frame_15m, frame_1h, row))
    row.update(_extra_formulas(frame_5m, row))
    row.update(_chart_observation(frame_15m, row))
    row.update(_breakout_breakdown_signal(frame_15m))
    row.update(_multi_tf_breakout(frames))
    main_break = row.get("Breakout Signal", "WAIT")
    up_retest = _breakout_retest_confirmation(frame_15m, "UP")
    down_retest = _breakout_retest_confirmation(frame_15m, "DOWN")
    if up_retest == "RETEST HELD":
        row["Breakout Retest"] = up_retest
    elif down_retest == "RETEST REJECTED":
        row["Breakout Retest"] = down_retest
    elif main_break == "BREAKOUT":
        row["Breakout Retest"] = up_retest
    elif main_break == "BREAKDOWN":
        row["Breakout Retest"] = down_retest
    else:
        row["Breakout Retest"] = "WAIT — NO RECENT BREAKOUT RETEST"
    # Explicit event label is separate from the trend consensus. A sweep is a
    # liquidity event, not an automatic BUY/SELL entry; breakout needs confirmation.
    advanced_status = str(row.get("Advanced Big Move", "WAIT")).upper()
    if advanced_status == "BUY CONFIRMED":
        row["Action Signal"] = ("BUY CONFIRMED (+SWEEP UP — BEARISH CONTEXT)"
                                 if row.get("Upside Sweep") == "YES" else
                                 "BUY CONFIRMED (+SWEEP DOWN — BULLISH CONTEXT)"
                                 if row.get("Downside Sweep") == "YES" else "BUY CONFIRMED")
    elif advanced_status == "SELL CONFIRMED":
        row["Action Signal"] = ("SELL CONFIRMED (+SWEEP UP — BEARISH CONTEXT)"
                                 if row.get("Upside Sweep") == "YES" else
                                 "SELL CONFIRMED (+SWEEP DOWN — BULLISH CONTEXT)"
                                 if row.get("Downside Sweep") == "YES" else "SELL CONFIRMED")
    elif advanced_status in ("BREAKOUT DETECTED", "RETEST WAITING", "RETEST HELD — 15M WAIT"):
        row["Action Signal"] = "BREAKOUT DETECTED — WAIT RETEST / 15M"
    elif advanced_status in ("BREAKDOWN DETECTED", "RETEST REJECTED — 15M WAIT"):
        row["Action Signal"] = "BREAKDOWN DETECTED — WAIT RETEST / 15M"
    elif advanced_status == "FALSE BREAKOUT RISK":
        row["Action Signal"] = "FALSE BREAKOUT — WAIT"
    elif row.get("Multi-TF Breakout") == "BREAKOUT CONFIRMED":
        row["Action Signal"] = "BREAKOUT DETECTED — WAIT RETEST / 15M"
    elif row.get("Multi-TF Breakout") == "BREAKDOWN CONFIRMED":
        row["Action Signal"] = "BREAKDOWN DETECTED — WAIT RETEST / 15M"
    elif final_signal in ("BUY", "SELL") and row.get("Upside Sweep") == "YES":
        row["Action Signal"] = f"{final_signal} (+SWEEP UP — BEARISH CONTEXT)"
    elif final_signal in ("BUY", "SELL") and row.get("Downside Sweep") == "YES":
        row["Action Signal"] = f"{final_signal} (+SWEEP DOWN — BULLISH CONTEXT)"
    elif row.get("Upside Sweep") == "YES":
        row["Action Signal"] = "SWEEP UP"
    elif row.get("Downside Sweep") == "YES":
        row["Action Signal"] = "SWEEP DOWN"
    elif final_signal in ("BUY", "SELL"):
        row["Action Signal"] = final_signal
    else:
        row["Action Signal"] = "WAIT"
    if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
        row["Advanced Big Move"] = "NO DATA"
        row["Impulse Status"] = "NO DATA"
        row["Early Compression Status"] = "NO DATA"
        row["Impulse Direction"] = "WAIT"
        row["Early Compression Direction"] = "WAIT"
        row["Action Signal"] = "NO DATA"
        row["Early Signal"] = "WAIT — DATA QUALITY FAIL"
        row["Early Direction"] = "WAIT"
        row["Early Confirmation"] = "NOT CONFIRMED"
        row["Early Signal Reason"] = str(row.get("Data Quality Reason", "Data Quality gate failed"))
    for tf in TIMEFRAMES:
        for name in AGENT_NAMES:
            item = analyses[tf]["agents"][name]
            safe = name.replace(" ", "_").replace("/", "_")
            row[f"{tf} {safe}"] = item["direction"]
            row[f"{tf} {safe} Score"] = item["score"]
            row[f"{tf} {safe} Reason"] = item["reason"]
    row["15M Agent Reasons"] = " | ".join(
        f"{n}: {analyses['15M']['agents'][n]['reason']}" for n in AGENT_NAMES
    )

    # Additive Common Indicator Engine. It is a second strict gate; the 17 agents
    # and all existing reports remain available as independent context.
    common_gate = _common_indicator_engine(frames)
    if quality["status"] != "PASS":
        common_gate.update({
            "Common Signal": "WAIT", "Common Direction": "WAIT",
            "Common Gate Status": "INSUFFICIENT DATA",
            "Common Gate Reason": "Data Quality Gate failed: " + str(quality.get("reason", "invalid or stale candles"))[:180],
            "Common Failed Checks": "Data Quality Gate failed",
            "Common Buy Watch": "NO", "Common Sell Watch": "NO",
        })
    row.update(common_gate)

    # Dedicated non-executable PRE-BIG watch channel. Keep it separate from
    # Final Signal, which the strict gate below reserves for confirmed entries.
    _prebig_status = str(row.get("PRE-BIG Status", "") or "").strip().upper()
    _prebig_direction = str(row.get("PRE-BIG Direction", "") or "").strip().upper()
    _legacy_prebig = str(row.get("Final Signal", "WAIT") or "WAIT").strip().upper()
    if _legacy_prebig in ("PRE-BIG BUY", "PRE-BIG SELL"):
        _early_watch = _legacy_prebig
    elif _prebig_status == "PRE-BIG BULLISH WATCH":
        _early_watch = "PRE-BIG BUY"
    elif _prebig_status == "PRE-BIG BEARISH WATCH":
        _early_watch = "PRE-BIG SELL"
    else:
        _early_watch = "WAIT"
    row["Early Watch Signal"] = _early_watch
    row["Early Watch Only"] = "YES" if _early_watch.startswith("PRE-BIG") else "NO"

    # ==============================================================
    # STRICT FINAL ENTRY GATE — 1H LIQUIDITY + NEXT COMPLETED 5M BAR
    # PRE-BIG, AI, breakout, AMD and other agents remain informational.
    # They cannot independently create a final BUY/SELL.
    # ==============================================================
    legacy_final_signal = str(row.get("Final Signal", "WAIT") or "WAIT").strip().upper()
    legacy_action_signal = str(row.get("Action Signal", "") or "").strip()
    row["Legacy Final Signal"] = legacy_final_signal
    row["Legacy Action Signal"] = legacy_action_signal
    liq_signal = str(row.get("1H→5M Signal", "WAIT") or "WAIT").strip().upper()
    liq_confirmation = str(
        row.get("1H→5M Confirmation", "NOT CONFIRMED") or "NOT CONFIRMED"
    ).strip().upper()
    data_quality_ok = str(row.get("Data Quality", "FAIL") or "FAIL").strip().upper() == "PASS"

    common_gate_ok = (
        str(row.get("Common Gate Status", "FAIL")).upper() == "PASS"
        and str(row.get("Common Direction", "WAIT")).upper() == liq_signal
    )
    if (data_quality_ok and liq_confirmation == "CONFIRMED"
            and liq_signal in ("BUY", "SELL") and common_gate_ok):
        # Use the completed confirmation candle close as the entry reference.
        confirmed_close = _safe_num(row.get("1H→5M Confirm Close"), np.nan)
        atr_for_risk = _safe_num(row.get("15M ATR"), np.nan)
        if np.isfinite(confirmed_close) and confirmed_close > 0:
            row["Final Signal"] = liq_signal
            row["Entry Price"] = round(float(confirmed_close), 2)
            if np.isfinite(atr_for_risk) and atr_for_risk > 0:
                risk_distance = 1.5 * atr_for_risk
                if liq_signal == "BUY":
                    row["Stop Loss"] = round(float(confirmed_close) - risk_distance, 2)
                    row["Target 1"] = round(float(confirmed_close) + (1.0 * risk_distance), 2)
                    row["Target 2"] = round(float(confirmed_close) + (1.5 * risk_distance), 2)
                    row["Target 3"] = round(float(confirmed_close) + (2.0 * risk_distance), 2)
                    row["Target Price"] = row["Target 2"]
                else:
                    row["Stop Loss"] = round(float(confirmed_close) + risk_distance, 2)
                    row["Target 1"] = round(float(confirmed_close) - (1.0 * risk_distance), 2)
                    row["Target 2"] = round(float(confirmed_close) - (1.5 * risk_distance), 2)
                    row["Target 3"] = round(float(confirmed_close) - (2.0 * risk_distance), 2)
                    row["Target Price"] = row["Target 2"]
            else:
                row["Stop Loss"] = None
                row["Target 1"] = None
                row["Target 2"] = None
                row["Target 3"] = None
                row["Target Price"] = None
            row["Action Signal"] = f"{liq_signal} — 1H LIQUIDITY + 5M CONFIRMED + COMMON STRICT GATE PASS"
        else:
            row["Final Signal"] = "WAIT"
            row["Action Signal"] = "WAIT — CONFIRMATION PRICE UNAVAILABLE"
            row["Entry Price"] = None
            row["Stop Loss"] = None
            row["Target Price"] = None
    else:
        # A data-quality failure must remain NO DATA. For valid data, strict
        # final BUY/SELL still requires the 1H sweep + next completed 5M bar.
        if not data_quality_ok:
            row["Final Signal"] = "NO DATA"
            row["Action Signal"] = "NO DATA — " + str(row.get("Data Quality Reason", "DATA QUALITY FAIL"))
        else:
            row["Final Signal"] = "WAIT"
            # Preserve informative agent labels (PRE-BIG, SWEEP, BREAKOUT,
            # IMPULSE/WATCH) without promoting them to executable entries.
            keep_prefixes = ("PRE-BIG", "SWEEP", "BREAKOUT", "BREAKDOWN", "FALSE", "BIG IMPULSE", "IMPULSE", "WATCH", "EXTENDED", "BUY CONFIRMED", "SELL CONFIRMED")
            if legacy_action_signal and legacy_action_signal.upper().startswith(keep_prefixes):
                row["Action Signal"] = legacy_action_signal
            elif legacy_final_signal.startswith(("PRE-BIG", "SWEEP", "BREAKOUT", "BREAKDOWN")):
                row["Action Signal"] = legacy_final_signal
            else:
                if str(row.get("Common Gate Status", "FAIL")).upper() != "PASS":
                    row["Action Signal"] = "WAIT — COMMON STRICT GATE: " + str(row.get("Common Gate Reason", "conditions not aligned"))[:220]
                elif str(row.get("Common Direction", "WAIT")).upper() != liq_signal:
                    row["Action Signal"] = "WAIT — COMMON DIRECTION DOES NOT MATCH 1H→5M LIQUIDITY SIGNAL"
                else:
                    row["Action Signal"] = "WAIT — 1H LIQUIDITY SWEEP + NEXT COMPLETED 5M CONFIRMATION REQUIRED"
        row["Entry Price"] = None
        row["Stop Loss"] = None
        row["Target 1"] = None
        row["Target 2"] = None
        row["Target 3"] = None
        row["Target Price"] = None

    # Research-only ATR comparison. The active stop remains 1.5 x 15M ATR above.
    row["5M ATR Stop Alternative (Research)"] = None
    row["5M ATR Stop Distance % (Research)"] = None
    row["15M ATR Stop Distance % (Active)"] = None
    comparison_entry = _safe_num(row.get("Entry Price"), np.nan)
    comparison_5m_atr = _safe_num(row.get("5M ATR 14"), np.nan)
    comparison_15m_atr = _safe_num(row.get("15M ATR"), np.nan)
    comparison_side = str(row.get("Final Signal", "WAIT")).upper()
    if comparison_side in ("BUY", "SELL") and np.isfinite(comparison_entry) and comparison_entry > 0:
        if np.isfinite(comparison_5m_atr) and comparison_5m_atr > 0:
            alt_distance = 1.5 * comparison_5m_atr
            alt_stop = comparison_entry - alt_distance if comparison_side == "BUY" else comparison_entry + alt_distance
            row["5M ATR Stop Alternative (Research)"] = round(float(alt_stop), 2)
            row["5M ATR Stop Distance % (Research)"] = round(100.0 * alt_distance / comparison_entry, 3)
        if np.isfinite(comparison_15m_atr) and comparison_15m_atr > 0:
            row["15M ATR Stop Distance % (Active)"] = round(150.0 * comparison_15m_atr / comparison_entry, 3)

    # Confirmation misses are measured from persisted WATCH and Final BUY/SELL ledger events.
    return row


def _no_data_row(symbol, ticker, message):
    return _make_result_row(symbol, ticker, {
        "frames": {tf: pd.DataFrame() for tf in TIMEFRAMES}, "errors": [message]
    })


def _fetch_interval(tickers, interval, minutes, period, retries=0):
    frames = {t: pd.DataFrame() for t in tickers}
    errors, pending = {}, list(tickers)
    for attempt in range(retries + 1):
        if not pending:
            break
        try:
            raw = _download_yahoo_batch_cached(tuple(pending), interval, period)
        except Exception as exc:
            for ticker in pending:
                errors[ticker] = str(exc)[:200]
            if attempt < retries:
                time.sleep(0.6)
            continue
        missing = []
        for ticker in pending:
            clean = _closed_candles(_extract_one_ticker(raw, ticker), minutes)
            if clean.empty:
                missing.append(ticker)
                errors[ticker] = "No completed valid NSE-session candles / ticker missing"
            else:
                frames[ticker] = clean
                errors.pop(ticker, None)
        if len(missing) == len(pending):
            break
        pending = missing
    return frames, errors


def _cache_gap_fetch_period(frame, full_period="60d"):
    """Choose a Yahoo overlap large enough to cover the gap since cached candles."""
    if frame is None or frame.empty or "Time" not in frame.columns:
        return full_period
    try:
        last = pd.Timestamp(frame["Time"].max())
        last = last.tz_localize(IST) if last.tzinfo is None else last.tz_convert(IST)
        now = pd.Timestamp.now(tz=IST)
        gap_days = max(0, (now.date() - last.date()).days)
        stamps = pd.to_datetime(frame["Time"], errors="coerce").dropna().sort_values().drop_duplicates()
        # Illiquid stocks may legitimately have multi-hour intraday gaps. Check
        # only for wholly missing recent weekdays; holidays merely cause a small
        # harmless 5-day overlap refresh.
        days = sorted({stamp.date() for stamp in stamps})
        if days:
            present_days = set(days)
            recent_weekdays = [
                day for day in pd.bdate_range(days[0], days[-1]).date
                if (now.date() - day).days <= 5
            ]
            if any(day not in present_days for day in recent_weekdays):
                return "5d"
        if gap_days <= 1:
            return "2d"
        if gap_days <= 4:
            return "5d"
        return full_period
    except Exception:
        return full_period


def _scan_batch(batch, period, include_early=True):
    tickers = [ticker for _, ticker in batch]
    per_tf, fresh_per_tf, problems = {}, {}, {ticker: [] for ticker in tickers}
    original_by_ticker = {ticker: original for original, ticker in batch}

    # If SQLite already has data for every ticker, fetch only a short overlap window.
    # First scan remains a full-history warm-up. The overlap refreshes late/adjusted bars.
    for label, (interval, minutes) in TIMEFRAMES.items():
        cached = _load_candle_memory_batch(
            [original_by_ticker[t] for t in tickers], label
        )
        cached = {ticker: cached.get(original_by_ticker[ticker], pd.DataFrame()) for ticker in tickers}
        # Common Gate requires 200 completed candles for both 1H and 5M EMA200.
        # A short 59d 1H cache is not assumed sufficient: force a 180d backfill
        # whenever the saved 1H history is below 200 completed bars.
        # FIX 2A: a "fresh" 1H cache with <200 bars can never satisfy EMA200 -> force refetch
        stale_tickers = [
            t for t in tickers
            if (not _cached_candles_are_fresh(cached[t], minutes))
            # A newly listed stock may never reach 200 hourly bars.
            # Backfill it once when empty, but do not download 180d on every scan.
            or (label == "1H" and cached[t].empty)
        ]
        # Only request symbols whose saved candle set is stale or missing. This is
        # faster than downloading a 2-day overlap for every stock on every scan.
        fresh_frames, errors = {}, {}
        if stale_tickers:
            # Do not let one old/missing cache force every symbol to download 30/60 days.
            period_groups = {}
            for ticker in stale_tickers:
                # Common gate uses 1H EMA200. A recently refreshed but legacy
                # 30d cache is still inadequate; force a long-history backfill.
                if label == "1H" and cached[ticker].empty:
                    required_period = "180d"  # Initial hourly warm-up only; do not repeat for short-history listings
                else:
                    required_period = _cache_gap_fetch_period(cached[ticker], period)
                period_groups.setdefault(required_period, []).append(ticker)
            for required_period, group_tickers in period_groups.items():
                group_frames, group_errors = _fetch_interval(group_tickers, interval, minutes, required_period)
                fresh_frames.update(group_frames)
                errors.update(group_errors)
        frames = {}
        for ticker in tickers:
            frames[ticker] = _merge_candle_frames(cached[ticker], fresh_frames.get(ticker))
            if frames[ticker].empty:
                problems[ticker].append(f"{label}: {errors.get(ticker, 'No cached or fresh data')}")
        per_tf[label] = frames
        fresh_per_tf[label] = fresh_frames

    # Optional 1-minute feed. It is the most expensive extra request set, so
    # the fast core scan can finish without downloading 1M candles for every stock.
    if include_early:
        early_cached_by_symbol = _load_candle_memory_batch(
            [original_by_ticker[t] for t in tickers], "1M"
        )
        early_cached = {
            ticker: early_cached_by_symbol.get(original_by_ticker[ticker], pd.DataFrame())
            for ticker in tickers
        }
        early_stale = [t for t in tickers if not _cached_candles_are_fresh(early_cached[t], 1)]
        early_fresh, early_errors = {}, {}
        if early_stale:
            early_period_groups = {}
            for ticker in early_stale:
                required_period = _cache_gap_fetch_period(early_cached[ticker], "7d")
                early_period_groups.setdefault(required_period, []).append(ticker)
            for required_period, group_tickers in early_period_groups.items():
                group_frames, group_errors = _fetch_interval(group_tickers, "1m", 1, required_period)
                early_fresh.update(group_frames)
                early_errors.update(group_errors)
        early_frames = {
            ticker: _merge_candle_frames(early_cached[ticker], early_fresh.get(ticker))
            for ticker in tickers
        }
        per_tf["1M"] = early_frames
        fresh_per_tf["1M"] = early_fresh
        for ticker in tickers:
            if early_frames[ticker].empty:
                problems[ticker].append(f"1M: {early_errors.get(ticker, 'No 1M data')}")
    else:
        per_tf["1M"] = {ticker: pd.DataFrame() for ticker in tickers}
        fresh_per_tf["1M"] = {}

    try:
        _save_candle_memory(batch, fresh_per_tf)
    except Exception:
        pass

    rows = []
    for original, ticker in batch:
        try:
            rows.append(_make_result_row(original, ticker, {
                "frames": {tf: per_tf[tf][ticker] for tf in TIMEFRAMES},
                "early_1m": per_tf["1M"][ticker],
                "errors": problems[ticker],
            }))
        except Exception as exc:
            rows.append(_no_data_row(original, ticker, f"Analysis error: {exc}"))
    return rows


def _sort_results(result):
    result = result.copy()
    if result.empty:
        return result
    if "Final Signal" not in result.columns:
        result["Final Signal"] = "NO DATA"
    if "Confirmation Strength %" not in result.columns:
        result["Confirmation Strength %"] = 0
    if "Symbol" not in result.columns:
        result["Symbol"] = ""
    result["_priority"] = result["Final Signal"].map(SIGNAL_PRIORITY).fillna(9)
    return result.sort_values(
        ["_priority", "Confirmation Strength %", "Symbol"],
        ascending=[True, False, True],
    ).drop(columns="_priority").reset_index(drop=True)


def _best_stock_analyst(row):
    """18th agent: rank already-scanned stocks; never invent a trade signal.

    The score is a transparent screening score (0-100), not a probability.
    It rewards multi-timeframe alignment, agent consensus, volume/structure,
    and OHLCV volume/structure confirmation.
    """
    signal = str(row.get("Final Signal", "NO DATA")).upper()
    if signal == "WAIT":
        watch_signal = str(row.get("Early Watch Signal", "WAIT") or "WAIT").upper()
        if watch_signal in ("PRE-BIG BUY", "PRE-BIG SELL"):
            signal = watch_signal
    if signal in ("BUY", "PRE-BIG BUY"):
        side, expected = "BUY", "BUY"
    elif signal in ("SELL", "PRE-BIG SELL"):
        side, expected = "SELL", "SELL"
    else:
        return {
            "18th Agent": "REJECT / WAIT", "Best Stock Score": 0,
            "Best Stock Side": "WAIT", "Best Stock Grade": "NOT QUALIFIED",
            "Best Stock Reason": "No actionable BUY/SELL consensus",
            "Best Stock Filter": "REJECT",
        }

    # Reversal qualification: a confirmed 1H liquidity sweep followed by a
    # completed 5M confirmation can qualify before 15M trend fully turns.
    liq = str(row.get("1H→5M Confirmation", "")).upper() == "CONFIRMED"
    if liq and signal in ("BUY", "SELL"):
        rv = _safe_num(row.get("1H→5M Confirm RVOL"), 0)
        score = 60 + min(25, max(0, (rv - 2.0) * 10))
        if str(row.get("Market Regime", "")).upper() != "HIGH VOLATILITY":
            score += 10
        opp15 = (
            (signal == "BUY" and str(row.get("15M", "")).upper() == "SELL")
            or (signal == "SELL" and str(row.get("15M", "")).upper() == "BUY")
        )
        if opp15:
            score -= 10
        total = int(max(0, min(100, round(score))))
        return {
            "18th Agent": "QUALIFIED" if total >= 75 else "WATCHLIST",
            "Best Stock Score": total,
            "Best Stock Side": signal,
            "Best Stock Grade": "A" if total >= 85 else "B" if total >= 75 else "BELOW 75",
            "Best Stock Reason": (
                f"1H sweep + 5M confirm; RVOL {rv:.2f}x; "
                f"15M {'opposes' if opp15 else 'not opposing'}"
            ),
            "Best Stock Filter": "PASS" if total >= 75 else "BELOW 75",
        }

    # Direct trend has priority; if it is WAIT, use that timeframe's Pre-Big agent.
    tfs = []
    for tf in ("5M", "15M", "1H"):
        direct = str(row.get(tf, "NO DATA") or "NO DATA").upper()
        pre = str(row.get(f"{tf} Pre-Big_Movement", "WAIT") or "WAIT").upper()
        tfs.append(direct if direct in ("BUY", "SELL") else pre)
    aligned = sum(x in (expected, f"PRE-BIG {expected}") for x in tfs)
    opposing = sum(x in (("SELL", "PRE-BIG SELL") if expected == "BUY"
                         else ("BUY", "PRE-BIG BUY")) for x in tfs)
    if aligned < 2 or opposing:
        return {
            "18th Agent": "REJECT / CONFLICT", "Best Stock Score": 0,
            "Best Stock Side": side, "Best Stock Grade": "NOT QUALIFIED",
            "Best Stock Reason": "Timeframes are mixed or an opposite timeframe exists",
            "Best Stock Filter": "REJECT",
        }

    strength = max(0.0, min(100.0, _safe_num(row.get("Confirmation Strength %"))))
    score_consensus = strength * 0.25                         # 25 points
    score_alignment = 25 if aligned == 3 else 18             # 25 points
    agent_votes = 0
    agent_total = 0
    for tf in ("5M", "15M", "1H"):
        for name in AGENT_NAMES:
            key = f"{tf} {name.replace(' ', '_').replace('/', '_')}"
            direction = str(row.get(key, "WAIT")).upper()
            if direction in ("BUY", "SELL", "PRE-BIG BUY", "PRE-BIG SELL"):
                agent_total += 1
                if (expected == "BUY" and direction in ("BUY", "PRE-BIG BUY")) or (
                    expected == "SELL" and direction in ("SELL", "PRE-BIG SELL")
                ):
                    agent_votes += 1
    vote_ratio = agent_votes / max(agent_total, 1)
    # Do not award a high consensus score from only one isolated agent vote.
    score_agents = (min(20.0, vote_ratio * 20.0) if agent_votes >= 3
                    else agent_votes / 3.0 * 10.0)             # 20 points

    volume_dirs = [str(row.get(f"{tf} Volume_Analysis", "WAIT")).upper()
                   for tf in ("15M", "1H")]
    volume_aligned = sum(
        d in (("BUY", "PRE-BIG BUY") if expected == "BUY" else ("SELL", "PRE-BIG SELL"))
        for d in volume_dirs
    )
    score_volume = 10 if volume_aligned == 2 else 5 if volume_aligned == 1 else 0

    structure_names = ("SMC_Structure", "Order_Block", "Buy_Sell_Pressure")
    structure_votes = 0
    for tf in ("15M", "1H"):
        for name in structure_names:
            d = str(row.get(f"{tf} {name}", "WAIT")).upper()
            if d in (("BUY", "PRE-BIG BUY") if expected == "BUY" else ("SELL", "PRE-BIG SELL")):
                structure_votes += 1
    score_structure = min(10.0, structure_votes / 6.0 * 10.0)

    # No order-book feed is connected. Keep this component neutral; never
    # infer displayed bid/ask pressure from Yahoo OHLCV candles.
    score_depth, depth_note = 5, "Order-book depth not available (Yahoo OHLCV only)"

    total = int(round(score_consensus + score_alignment + score_agents
                      + score_volume + score_structure + score_depth))
    total = max(0, min(100, total))
    qualified = total >= 75 and opposing == 0
    grade = "A+" if total >= 90 else "A" if total >= 85 else "B" if total >= 75 else "BELOW 75"
    reasons = [
        f"{aligned}/3 timeframes aligned", f"agent agreement {vote_ratio:.0%}",
        f"15M/1H volume confirmation {volume_aligned}/2", depth_note,
    ]
    return {
        "18th Agent": "QUALIFIED" if qualified else "WATCHLIST",
        "Best Stock Score": total, "Best Stock Side": side,
        "Best Stock Grade": grade,
        "Best Stock Reason": "; ".join(reasons),
        "Best Stock Filter": "PASS" if qualified else "BELOW 75",
    }


def _direction_movement(row):
    """Summarise direct trend and per-timeframe Pre-Big Movement agent votes."""
    directions = []
    for tf in ("5M", "15M", "1H"):
        direct = str(row.get(tf, "NO DATA") or "NO DATA").upper()
        pre = str(row.get(f"{tf} Pre-Big_Movement", "WAIT") or "WAIT").upper()
        if direct in ("BUY", "SELL"):
            directions.append(direct)
        elif pre in ("PRE-BIG BUY", "PRE-BIG SELL"):
            directions.append(pre)
        else:
            directions.append(direct)

    buy_votes = sum(x in ("BUY", "PRE-BIG BUY") for x in directions)
    sell_votes = sum(x in ("SELL", "PRE-BIG SELL") for x in directions)
    direct_buy = sum(x == "BUY" for x in directions)
    direct_sell = sum(x == "SELL" for x in directions)
    pre_buy = sum(x == "PRE-BIG BUY" for x in directions)
    pre_sell = sum(x == "PRE-BIG SELL" for x in directions)

    if buy_votes >= 2 and sell_votes == 0:
        movement = "PRE-BIG UP" if pre_buy >= 2 and direct_buy == 0 else "UP"
    elif sell_votes >= 2 and buy_votes == 0:
        movement = "PRE-BIG DOWN" if pre_sell >= 2 and direct_sell == 0 else "DOWN"
    elif buy_votes == 0 and sell_votes == 0 and all(x in ("WAIT", "NO DATA") for x in directions):
        movement = "SIDEWAYS" if all(x == "WAIT" for x in directions) else "NO DATA"
    elif directions.count("NO DATA") >= 2:
        movement = "NO DATA"
    else:
        movement = "MIXED"

    return movement



# =====================================================================
# NIFTY MARKET DIRECTION GATE — additive report-only filter
# Uses completed Yahoo ^NSEI candles on 5M / 15M / 1H. It does not alter
# the underlying 17-agent stock calculations, signal ledger or order flow.
# =====================================================================
def _nifty_completed_frame(interval, minutes, period="10d"):
    """Fetch and clean completed NIFTY index OHLC candles (index volume is optional)."""
    ticker = "^NSEI"
    raw = _download_yahoo_batch_cached((ticker,), interval, period)
    frame = _extract_one_ticker(raw, ticker)
    frame = _flatten_single_ticker_columns(frame)
    if frame is None or frame.empty:
        return pd.DataFrame()
    if "Time" not in frame.columns:
        frame["Time"] = frame.index
    frame["Time"] = pd.to_datetime(frame["Time"], errors="coerce")
    frame = frame.dropna(subset=["Time"]).copy()
    if frame.empty or not {"Open", "High", "Low", "Close"}.issubset(frame.columns):
        return pd.DataFrame()
    try:
        if frame["Time"].dt.tz is None:
            frame["Time"] = frame["Time"].dt.tz_localize(IST, ambiguous="NaT", nonexistent="shift_forward")
        else:
            frame["Time"] = frame["Time"].dt.tz_convert(IST)
    except Exception:
        return pd.DataFrame()
    for col in ("Open", "High", "Low", "Close"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["Open", "High", "Low", "Close"])
    frame = frame[(frame["Open"] > 0) & (frame["High"] > 0) & (frame["Low"] > 0) & (frame["Close"] > 0)]
    frame = frame[(frame["High"] >= frame[["Open", "Close", "Low"]].max(axis=1)) &
                  (frame["Low"] <= frame[["Open", "Close", "High"]].min(axis=1))]
    frame = frame.sort_values("Time").drop_duplicates("Time", keep="last")
    tod = frame["Time"] - frame["Time"].dt.normalize()
    end_time = frame["Time"] + pd.to_timedelta(minutes, unit="m")
    session_ok = (tod >= SESSION_OPEN) & (tod < SESSION_CLOSE) & (end_time <= frame["Time"].dt.normalize() + SESSION_CLOSE)
    if minutes == 60:
        session_ok &= tod.ne(pd.Timedelta(hours=15, minutes=15))
    completed = end_time <= (pd.Timestamp.now(tz=IST) - pd.Timedelta(seconds=5))
    return frame.loc[session_ok & completed].reset_index(drop=True)


def _nifty_market_context():
    """Return strict multi-timeframe NIFTY direction; fail closed on missing/conflicting data."""
    intervals = {"5M": ("5m", 5), "15M": ("15m", 15), "1H": ("60m", 60)}
    details = {}
    reasons = []
    for label, (interval, minutes) in intervals.items():
        try:
            frame = _nifty_completed_frame(interval, minutes, "10d")
            if len(frame) < 25:
                details[label] = "NO DATA"
                reasons.append(f"{label}: insufficient completed NIFTY candles ({len(frame)}/25)")
                continue
            close = frame["Close"].astype(float)
            ema9 = close.ewm(span=9, adjust=False).mean()
            ema21 = close.ewm(span=21, adjust=False).mean()
            if close.iloc[-1] > ema9.iloc[-1] > ema21.iloc[-1] and ema9.iloc[-1] > ema9.iloc[-3]:
                details[label] = "UP"
            elif close.iloc[-1] < ema9.iloc[-1] < ema21.iloc[-1] and ema9.iloc[-1] < ema9.iloc[-3]:
                details[label] = "DOWN"
            else:
                details[label] = "SIDEWAYS"
        except Exception as exc:
            details[label] = "NO DATA"
            reasons.append(f"{label}: {str(exc)[:120]}")
    dirs = [details.get(x, "NO DATA") for x in ("5M", "15M", "1H")]
    if all(x == "UP" for x in dirs):
        final = "UP"
    elif all(x == "DOWN" for x in dirs):
        final = "DOWN"
    elif "NO DATA" in dirs:
        final = "NO DATA"
        reasons.append("NIFTY filter closed: one or more timeframes unavailable")
    else:
        final = "MIXED"
        reasons.append("NIFTY 5M/15M/1H directions are not fully aligned")
    return {"5M": details.get("5M", "NO DATA"), "15M": details.get("15M", "NO DATA"),
            "1H": details.get("1H", "NO DATA"), "Final": final,
            "Reason": "; ".join(reasons) if reasons else "All three completed timeframes aligned"}


def _apply_nifty_market_filter(frame, context):
    """Keep only confirmed stock BUYs matching NIFTY UP or SELLs matching NIFTY DOWN."""
    if not isinstance(frame, pd.DataFrame):
        return pd.DataFrame()
    out = frame.copy()
    out["NIFTY 5M Direction"] = context.get("5M", "NO DATA")
    out["NIFTY 15M Direction"] = context.get("15M", "NO DATA")
    out["NIFTY 1H Direction"] = context.get("1H", "NO DATA")
    out["NIFTY Final Trend"] = context.get("Final", "NO DATA")
    stock_dir = out.get("Direction Movement", pd.Series("MIXED", index=out.index)).fillna("MIXED").astype(str).str.upper()
    final_sig = out.get("Final Signal", pd.Series("WAIT", index=out.index)).fillna("WAIT").astype(str).str.upper()
    action_sig = out.get("Action Signal", pd.Series("WAIT", index=out.index)).fillna("WAIT").astype(str).str.upper()
    quality = out.get("Data Quality", pd.Series("FAIL", index=out.index)).fillna("FAIL").astype(str).str.upper()
    nifty = str(context.get("Final", "NO DATA")).upper()
    buy_ok = (nifty == "UP") & stock_dir.eq("UP") & final_sig.eq("BUY") & action_sig.str.startswith("BUY")
    sell_ok = (nifty == "DOWN") & stock_dir.eq("DOWN") & final_sig.eq("SELL") & action_sig.str.startswith("SELL")
    out["NIFTY Match Status"] = np.where(buy_ok | sell_ok, "MATCH", "HIDE — NIFTY / STOCK CONFLICT")
    out["NIFTY Filter Signal"] = np.where(buy_ok, "BUY", np.where(sell_ok, "SELL", "HIDE"))
    out["NIFTY Filter Reason"] = np.where(
        quality.ne("PASS"), "HIDE — DATA QUALITY NOT PASS",
        np.where(nifty not in ("UP", "DOWN"), "HIDE — NIFTY NOT FULLY ALIGNED",
                 np.where(stock_dir.isin(["UP", "DOWN"]),
                          np.where(stock_dir.eq(nifty), "MATCHED DIRECTION AND CONFIRMED SIGNAL", "HIDE — STOCK DIRECTION OPPOSES NIFTY"),
                          "HIDE — STOCK DIRECTION NOT CONFIRMED")))
    eligible = (buy_ok | sell_ok) & quality.eq("PASS")
    return out.loc[eligible].copy()

def _expire_stale_scan_jobs(max_age_hours=4):
    """Release jobs from an earlier day or jobs with no progress for more than four hours."""
    now = pd.Timestamp.now(tz=IST)
    cutoff = now - pd.Timedelta(hours=float(max_age_hours))
    with _memory_connect() as conn:
        rows = conn.execute(
            "SELECT job_id,status,updated_at FROM scan_jobs WHERE status IN ('RUNNING','PAUSED','DONE')"
        ).fetchall()
        for job_id, status, updated_text in rows:
            stamp = _as_ist_timestamp(updated_text)
            stale = stamp is None or stamp.date() != now.date() or stamp < cutoff
            if not stale:
                continue
            if status == "DONE":
                # Preserve completed rows so the regular restore path can still load them.
                conn.execute("UPDATE scan_jobs SET status='FINALIZED' WHERE job_id=? AND status='DONE'", (job_id,))
            else:
                conn.execute(
                    "UPDATE scan_jobs SET status='CANCELLED',updated_at=?,error=? WHERE job_id=? AND status IN ('RUNNING','PAUSED')",
                    (now.strftime("%Y-%m-%d %H:%M:%S %Z"), "Auto-expired: previous trading day or no progress for over 4 hours.", job_id),
                )


def _prune_scan_jobs(keep=3):
    """Expire stalled jobs, then retain the latest completed result and short history."""
    _expire_stale_scan_jobs()
    keep = max(1, int(keep))
    with _memory_connect() as conn:
        old_ids = [row[0] for row in conn.execute(
            """SELECT job_id FROM scan_jobs WHERE status IN ('FINALIZED','CANCELLED')
               ORDER BY created_at DESC LIMIT -1 OFFSET ?""", (keep,)
        ).fetchall()]
        old_done = [row[0] for row in conn.execute(
            """SELECT job_id FROM scan_jobs WHERE status='DONE'
               ORDER BY created_at DESC LIMIT -1 OFFSET 1"""
        ).fetchall()]
        for old_id in set(old_ids + old_done):
            conn.execute("DELETE FROM scan_job_rows WHERE job_id=?", (old_id,))
            conn.execute("DELETE FROM scan_jobs WHERE job_id=?", (old_id,))


def _scan_job_create(config):
    """Create a durable scan job and return its unique ID."""
    _prune_scan_jobs(keep=3)
    job_id = uuid.uuid4().hex
    now_text = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
    config_text = json.dumps(config, ensure_ascii=False)
    with _memory_connect() as conn:
        conn.execute(
            """INSERT INTO scan_jobs
               (job_id,status,config_json,total_symbols,completed_symbols,created_at,updated_at,error)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, "RUNNING", config_text, len(config.get("symbols", [])), 0,
             now_text, now_text, None),
        )
    return job_id


def _scan_job_get(job_id):
    if not job_id:
        return None
    try:
        with _memory_connect() as conn:
            row = conn.execute(
                """SELECT job_id,status,config_json,total_symbols,completed_symbols,
                          created_at,updated_at,error
                   FROM scan_jobs WHERE job_id=?""", (str(job_id),)
            ).fetchone()
        if not row:
            return None
        return {
            "job_id": row[0], "status": row[1], "config": json.loads(row[2]),
            "total": int(row[3]), "completed": int(row[4]),
            "created_at": row[5], "updated_at": row[6], "error": row[7],
        }
    except Exception:
        return None


def _scan_job_latest_active():
    try:
        _expire_stale_scan_jobs()
        with _memory_connect() as conn:
            row = conn.execute(
                """SELECT job_id FROM scan_jobs
                   WHERE status IN ('RUNNING','PAUSED','DONE')
                   ORDER BY updated_at DESC, created_at DESC LIMIT 1"""
            ).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def _scan_job_load_rows(job_id):
    """Restore completed technical rows in original scan-universe order."""
    job = _scan_job_get(job_id)
    if not job:
        return []
    config_symbols = job["config"].get("symbols", [])
    try:
        with _memory_connect() as conn:
            rows = conn.execute(
                "SELECT symbol,payload FROM scan_job_rows WHERE job_id=?",
                (str(job_id),),
            ).fetchall()
        payload_by_symbol = {
            symbol: pickle.loads(payload) for symbol, payload in rows
        }
        return [
            payload_by_symbol[item[0]]
            for item in config_symbols
            if item[0] in payload_by_symbol
        ]
    except Exception:
        return []


def _scan_job_worker(job_id):
    """Background scanner with one retry; never convert a batch exception into dead tickers."""
    job = _scan_job_get(job_id)
    if not job:
        return
    config = job["config"]
    symbols = [(str(x[0]), str(x[1])) for x in config.get("symbols", [])]
    batch_size = max(10, min(int(config.get("batch_size", 50)), 100))
    period = str(config.get("period", "59d"))
    include_early = bool(config.get("include_early", False))
    try:
        with _memory_connect() as conn:
            done_rows = conn.execute("SELECT symbol FROM scan_job_rows WHERE job_id=?", (job_id,)).fetchall()
        completed_symbols = {x[0] for x in done_rows}
        pending = [x for x in symbols if x[0] not in completed_symbols]

        for start in range(0, len(pending), batch_size):
            current_job = _scan_job_get(job_id)
            if not current_job or current_job["status"] == "CANCELLED":
                return
            batch = pending[start:start + batch_size]
            batch_rows = None
            batch_error = None
            # First attempt plus one complete retry on exception or zero-candle rows.
            for attempt in range(2):
                try:
                    rows = _scan_batch(batch, period, include_early=include_early)
                    if not isinstance(rows, list) or len(rows) != len(batch):
                        raise RuntimeError(f"Yahoo batch returned {len(rows) if isinstance(rows, list) else 'invalid'} rows for {len(batch)} symbols")
                    batch_rows = rows
                    bad = [i for i, row in enumerate(batch_rows)
                           if int(row.get("5M Candles", 0) or 0) == 0
                           and int(row.get("15M Candles", 0) or 0) == 0
                           and int(row.get("1H Candles", 0) or 0) == 0]
                    if not bad or attempt == 1:
                        break
                    time.sleep(1.0)
                    retry_rows = _scan_batch([batch[i] for i in bad], period, include_early=include_early)
                    if not isinstance(retry_rows, list) or len(retry_rows) != len(bad):
                        raise RuntimeError("Yahoo retry returned an incomplete batch")
                    for i, retry_row in zip(bad, retry_rows):
                        batch_rows[i] = retry_row
                    break
                except Exception as exc:
                    batch_error = exc
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
            if batch_rows is None:
                # Keep all symbols unresolved; a true exception is not a delisted ticker.
                batch_rows = [_no_data_row(sym, ticker, f"Yahoo download failed: {str(batch_error)[:180]}")
                              for sym, ticker in batch]
                unresolved_indices = list(range(len(batch)))
            else:
                unresolved_indices = [i for i, row in enumerate(batch_rows)
                                      if int(row.get("5M Candles", 0) or 0) == 0
                                      and int(row.get("15M Candles", 0) or 0) == 0
                                      and int(row.get("1H Candles", 0) or 0) == 0]
                # If any unresolved rows remain, probe Yahoo directly, bypassing TTL cache.
                # Healthy Yahoo => these are per-symbol misses; unhealthy Yahoo => pause and retry later.
                if unresolved_indices and _yahoo_is_healthy():
                    unresolved_indices = []

            current_job = _scan_job_get(job_id)
            if not current_job or current_job["status"] == "CANCELLED":
                return
            saved_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
            unresolved_set = set(unresolved_indices)
            payload_rows = [
                (job_id, str(row.get("Symbol", symbol)), str(row.get("Yahoo Symbol", ticker)),
                 sqlite3.Binary(pickle.dumps(row, protocol=pickle.HIGHEST_PROTOCOL)), saved_at)
                for i, ((symbol, ticker), row) in enumerate(zip(batch, batch_rows))
                if i not in unresolved_set
            ]
            with _memory_connect() as conn:
                conn.executemany(
                    """INSERT INTO scan_job_rows(job_id,symbol,ticker,payload,saved_at)
                       VALUES (?,?,?,?,?) ON CONFLICT(job_id,symbol) DO UPDATE SET
                       ticker=excluded.ticker,payload=excluded.payload,saved_at=excluded.saved_at""",
                    payload_rows,
                )
                total_done = conn.execute("SELECT COUNT(*) FROM scan_job_rows WHERE job_id=?", (job_id,)).fetchone()[0]
                conn.execute(
                    """UPDATE scan_jobs SET status='RUNNING',completed_symbols=?,updated_at=?,error=NULL
                       WHERE job_id=? AND status!='CANCELLED'""",
                    (int(total_done), saved_at, job_id),
                )
            # Capture each healthy batch immediately. This prevents the first
            # NSE/F&O batches from ageing out while the rest of the universe scans.
            try:
                capture_rows = [
                    row for i, row in enumerate(batch_rows)
                    if i not in unresolved_set
                ]
                if capture_rows:
                    _capture_all_dashboard_events(
                        pd.DataFrame(capture_rows),
                        reference_time=_as_ist_timestamp(saved_at),
                    )
            except Exception:
                # Dashboard ledgers must never stop the core scan worker.
                pass
            if unresolved_indices:
                paused_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
                with _memory_connect() as conn:
                    conn.execute(
                        "UPDATE scan_jobs SET status='PAUSED',updated_at=?,error=? WHERE job_id=? AND status!='CANCELLED'",
                        (paused_at, f"Yahoo download unresolved for {len(unresolved_indices)} symbols after retry; no permanent NO DATA rows saved. Press RESUME.", job_id),
                    )
                return

        # Third-pass zero-candle refetch skipped to avoid repeated Yahoo requests.
        finished_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
        with _memory_connect() as conn:
            total_done = conn.execute("SELECT COUNT(*) FROM scan_job_rows WHERE job_id=?", (job_id,)).fetchone()[0]
            conn.execute(
                """UPDATE scan_jobs SET status='DONE',completed_symbols=?,updated_at=?,error=NULL
                   WHERE job_id=? AND status!='CANCELLED'""",
                (int(total_done), finished_at, job_id),
            )
    except Exception as exc:
        paused_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
        try:
            with _memory_connect() as conn:
                conn.execute("UPDATE scan_jobs SET status='PAUSED',updated_at=?,error=? WHERE job_id=? AND status!='CANCELLED'",
                             (paused_at, str(exc)[:1000], job_id))
        except Exception:
            pass
    finally:
        with _SCAN_WORKERS_LOCK:
            _SCAN_WORKERS.pop(job_id, None)

def _scan_job_start_worker(job_id):
    """Start or resume one job; a live worker is never duplicated."""
    if not job_id:
        return False
    with _SCAN_WORKERS_LOCK:
        current = _SCAN_WORKERS.get(job_id)
        if current is not None and current.is_alive():
            return True
        job = _scan_job_get(job_id)
        if not job or job["status"] not in ("RUNNING", "PAUSED"):
            return False
        with _memory_connect() as conn:
            conn.execute(
                "UPDATE scan_jobs SET status='RUNNING',updated_at=?,error=NULL WHERE job_id=? AND status IN ('RUNNING','PAUSED')",
                (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z"), job_id),
            )
        worker = threading.Thread(
            target=_scan_job_worker, args=(job_id,),
            name=f"nse-scan-{job_id[:8]}", daemon=True,
        )
        _SCAN_WORKERS[job_id] = worker
        worker.start()
        return True


# ============================================================
# REAL AI BRAIN — supervised ML layer (additive; keeps 17 agents)
# The 17 agents remain transparent technical feature generators.
# This model learns 3-bar forward direction from saved completed 5M candles.
# It is NOT an LLM and does not guarantee future performance.
# ============================================================
AI_FEATURE_COLUMNS = [
    "AI Ret 1", "AI Ret 3", "AI Ret 6", "AI Momentum 10",
    "AI Range %", "AI Body %", "AI Close Location", "AI RVOL 20",
    "AI EMA Gap %", "AI RSI", "AI Volume Change", "AI ATR %",
    "AI Compression", "AI VWAP Gap %",
]
AI_LABELS = {0: "DOWN", 1: "SIDEWAYS", 2: "UP"}


def _real_ai_feature_frame(frame):
    """Causal features only: each row uses that candle and earlier candles."""
    cols = ["Open", "High", "Low", "Close", "Volume"]
    if frame is None or frame.empty or not set(cols).issubset(frame.columns):
        return pd.DataFrame(columns=AI_FEATURE_COLUMNS)
    d = frame.copy()
    for col in cols:
        d[col] = pd.to_numeric(d[col], errors="coerce")
    o, h, l, c, v = (d[x] for x in cols)
    session_key = (pd.to_datetime(d["Time"], errors="coerce", utc=True).dt.tz_convert(IST).dt.date
                   if "Time" in d.columns else pd.Series(0, index=d.index))
    prev = c.groupby(session_key).shift(1)  # first bar each session uses High-Low, not overnight gap
    tr = pd.concat([(h-l), (h-prev).abs(), (l-prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14, min_periods=7).mean()
    avg_vol = v.shift(1).rolling(20, min_periods=8).mean()
    ema9 = c.ewm(span=9, adjust=False).mean()
    ema21 = c.ewm(span=21, adjust=False).mean()
    typical = (h + l + c) / 3
    cum_pv = (typical * v).groupby(session_key).cumsum()
    cum_v = v.groupby(session_key).cumsum().replace(0, np.nan)
    session_vwap = cum_pv / cum_v
    candle_range = (h-l).replace(0, np.nan)
    close_loc = ((c-l) / candle_range).clip(0, 1)
    vol_ratio = v / avg_vol.replace(0, np.nan)
    range_pct = (h-l) / c.replace(0, np.nan) * 100
    rolling_range = (h.rolling(10, min_periods=5).max() -
                     l.rolling(10, min_periods=5).min()) / c.replace(0, np.nan) * 100
    prior_range = (h.rolling(30, min_periods=15).max() -
                   l.rolling(30, min_periods=15).min()) / c.replace(0, np.nan) * 100
    out = pd.DataFrame(index=d.index)
    out["AI Ret 1"] = c.pct_change(1) * 100
    out["AI Ret 3"] = c.pct_change(3) * 100
    out["AI Ret 6"] = c.pct_change(6) * 100
    out["AI Momentum 10"] = c.pct_change(10) * 100
    out["AI Range %"] = range_pct
    out["AI Body %"] = (c-o) / c.replace(0, np.nan) * 100
    out["AI Close Location"] = close_loc
    out["AI RVOL 20"] = vol_ratio.clip(0, 10)
    out["AI EMA Gap %"] = (ema9-ema21) / c.replace(0, np.nan) * 100
    out["AI RSI"] = _rsi(c) / 100.0
    out["AI Volume Change"] = v.pct_change().replace([np.inf, -np.inf], np.nan).clip(-5, 5)
    out["AI ATR %"] = atr / c.replace(0, np.nan) * 100
    out["AI Compression"] = rolling_range / prior_range.replace(0, np.nan)
    out["AI VWAP Gap %"] = (c-session_vwap) / c.replace(0, np.nan) * 100
    return out.replace([np.inf, -np.inf], np.nan)


def _real_ai_training_data():
    """Build time-labelled examples from SQLite 5M candles; future bars are labels only."""
    samples = []
    try:
        with _memory_connect() as conn:
            symbols = [r[0] for r in conn.execute(
                "SELECT DISTINCT symbol FROM candles WHERE timeframe='5M'"
            ).fetchall()]
            for symbol in symbols:
                rows = conn.execute(
                    """SELECT candle_time,open,high,low,close,volume FROM candles
                       WHERE symbol=? AND timeframe='5M' ORDER BY candle_time""",
                    (symbol,),
                ).fetchall()
                if len(rows) < 45:
                    continue
                d = pd.DataFrame(rows, columns=["Time", "Open", "High", "Low", "Close", "Volume"])
                d["Time"] = pd.to_datetime(d["Time"], errors="coerce", utc=True)
                feat = _real_ai_feature_frame(d)
                # Forward horizon stays inside one NSE session; no overnight label leakage.
                session_key = d["Time"].dt.tz_convert(IST).dt.date
                future_close = d["Close"].groupby(session_key).shift(-3)
                future_time = d["Time"].groupby(session_key).shift(-3)
                future_return = future_close / d["Close"] - 1
                atr_pct = feat["AI ATR %"] / 100.0
                deadband = np.maximum(0.0010, 0.80 * atr_pct * math.sqrt(3.0))
                label = pd.Series(np.where(future_return > deadband, 2,
                                           np.where(future_return < -deadband, 0, 1)), index=d.index)
                valid = feat.notna().all(axis=1) & future_return.notna() & future_time.notna()
                part = feat.loc[valid].copy()
                part["__label"] = label.loc[valid].astype(int)
                part["__time"] = d.loc[valid, "Time"].values
                part["__target_time"] = future_time.loc[valid].values
                samples.append(part)
    except Exception:
        return pd.DataFrame()
    if not samples:
        return pd.DataFrame()
    data = pd.concat(samples, ignore_index=True)
    return data.sort_values("__time").reset_index(drop=True)


def _load_persisted_ai_brain():
    """Load the most recently trained local model bundle, if present."""
    try:
        model_path = Path(__file__).with_name("ai_multi_agent_brain.pkl")
        if model_path.exists():
            with model_path.open("rb") as fh:
                bundle = pickle.load(fh)
            if (isinstance(bundle, dict) and "model" in bundle and "metrics" in bundle
                    and bundle.get("features") == list(AI_FEATURE_COLUMNS)):
                return bundle
    except Exception:
        return None
    return None


def _train_real_ai_brain(force=False):
    """Train a time-ordered RandomForest model; optional sklearn dependency."""
    if not force and st.session_state.get("ma_real_ai_model"):
        current_bundle = st.session_state["ma_real_ai_model"]
        if (isinstance(current_bundle, dict)
                and current_bundle.get("features") == list(AI_FEATURE_COLUMNS)):
            return current_bundle, None
        st.session_state["ma_real_ai_model"] = None
    if not force:
        persisted = _load_persisted_ai_brain()
        if persisted:
            st.session_state["ma_real_ai_model"] = persisted
            return persisted, None
    try:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.metrics import accuracy_score, balanced_accuracy_score
    except Exception as exc:
        return None, f"scikit-learn unavailable: {exc}"
    data = _real_ai_training_data()
    # Bound training cost while preserving the latest chronological samples.
    if len(data) > 300_000:
        data = data.tail(300_000).reset_index(drop=True)
    if len(data) < 500:
        return None, f"Training data insufficient: {len(data)} labelled samples; need at least 500."
    X = data[AI_FEATURE_COLUMNS].astype(float)
    y = data["__label"].astype(int)
    split = int(len(data) * 0.80)
    if split < 300 or len(data)-split < 100:
        return None, "Need at least 300 training rows and 100 later test rows."
    cutoff_time = pd.to_datetime(data.iloc[split]["__time"], utc=True)
    # Purge training samples whose 3-candle label horizon crosses into test time.
    train_mask = pd.to_datetime(data["__target_time"], utc=True) < cutoff_time
    test_mask = pd.to_datetime(data["__time"], utc=True) >= cutoff_time
    X_train, X_test = X.loc[train_mask], X.loc[test_mask]
    y_train, y_test = y.loc[train_mask], y.loc[test_mask]
    if len(X_train) < 300 or len(X_test) < 100:
        return None, "After purging the 3-candle boundary, need 300 train and 100 test rows."
    if y_train.nunique() < 3 or y_test.nunique() < 2:
        return None, "Historical labels do not contain enough direction classes."
    model = RandomForestClassifier(
        n_estimators=220, max_depth=8, min_samples_leaf=5,
        class_weight="balanced_subsample", random_state=42, n_jobs=2,
    )
    model.fit(X_train, y_train)
    predicted = model.predict(X_test)
    # Three expanding-window, chronological validation folds. Each fold purges
    # examples whose 3-bar target horizon overlaps the validation start.
    wf_scores = []
    time_values = pd.to_datetime(data["__time"], utc=True)
    target_values = pd.to_datetime(data["__target_time"], utc=True)
    n_rows = len(data)
    for train_fraction, test_end_fraction in ((0.50, 0.65), (0.65, 0.80), (0.80, 0.95)):
        start_i = int(n_rows * train_fraction)
        end_i = int(n_rows * test_end_fraction)
        if end_i <= start_i + 50:
            continue
        fold_start = time_values.iloc[start_i]
        fold_end = time_values.iloc[end_i]
        fold_train = (time_values < fold_start) & (target_values < fold_start)
        fold_test = (time_values >= fold_start) & (time_values < fold_end)
        if int(fold_train.sum()) < 300 or int(fold_test.sum()) < 100:
            continue
        if y.loc[fold_train].nunique() < 3 or y.loc[fold_test].nunique() < 2:
            continue
        fold_model = RandomForestClassifier(
            n_estimators=120, max_depth=8, min_samples_leaf=5,
            class_weight="balanced_subsample", random_state=42, n_jobs=2,
        )
        fold_model.fit(X.loc[fold_train], y.loc[fold_train])
        fold_pred = fold_model.predict(X.loc[fold_test])
        wf_scores.append(float(balanced_accuracy_score(y.loc[fold_test], fold_pred)))
    metrics = {
        "samples": int(len(data)), "train_samples": int(len(X_train)),
        "test_samples": int(len(X_test)),
        "accuracy": float(accuracy_score(y_test, predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(y_test, predicted)),
        "walk_forward_balanced_accuracy": float(np.mean(wf_scores)) if wf_scores else None,
        "walk_forward_folds": len(wf_scores),
        "trained_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
    }
    bundle = {
        "model": model,
        "metrics": metrics,
        "features": list(AI_FEATURE_COLUMNS),
    }
    try:
        model_path = Path(__file__).with_name("ai_multi_agent_brain.pkl")
        temp_path = model_path.with_suffix(".pkl.tmp")
        with temp_path.open("wb") as fh:
            pickle.dump(bundle, fh, protocol=pickle.HIGHEST_PROTOCOL)
        temp_path.replace(model_path)
    except Exception as exc:
        metrics["persistence_warning"] = str(exc)[:180]
    return bundle, None


def _apply_real_ai_brain(result):
    """Attach model estimates in one batch; never overwrite the 17-agent signal."""
    result = result.copy()
    # Clear any error text left by a previous failed prediction run.
    if "AI Prediction Error" in result.columns:
        result = result.drop(columns=["AI Prediction Error"])
    defaults = {
        "AI Direction": "NOT TRAINED", "AI Up Model Estimate %": None,
        "AI Down Model Estimate %": None, "AI Sideways Model Estimate %": None,
        "AI Brain Signal": "MODEL NOT TRAINED", "AI Model Status": "NOT TRAINED",
    }
    for col, default in defaults.items():
        # Clear old predictions before applying the currently loaded model.
        result[col] = default
    bundle = st.session_state.get("ma_real_ai_model")
    if (not isinstance(bundle, dict)
            or bundle.get("features") != list(AI_FEATURE_COLUMNS)
            or not all(c in result.columns for c in AI_FEATURE_COLUMNS)):
        return result
    try:
        x = result[AI_FEATURE_COLUMNS].apply(pd.to_numeric, errors="coerce")
        values = x.to_numpy(dtype=float)
        valid = np.isfinite(values).all(axis=1)
        if not valid.any():
            return result
        model = bundle["model"]
        prob_matrix = model.predict_proba(values[valid])
        class_to_col = {int(k): i for i, k in enumerate(model.classes_)}
        down = prob_matrix[:, class_to_col[0]] if 0 in class_to_col else np.zeros(len(prob_matrix))
        sideways = prob_matrix[:, class_to_col[1]] if 1 in class_to_col else np.zeros(len(prob_matrix))
        up = prob_matrix[:, class_to_col[2]] if 2 in class_to_col else np.zeros(len(prob_matrix))
        probs = np.column_stack([down, sideways, up])
        best_idx = probs.argmax(axis=1)
        labels = np.array(["DOWN", "SIDEWAYS", "UP"], dtype=object)[best_idx]
        confidence = probs.max(axis=1)
        row_indices = np.flatnonzero(valid)
        result.loc[result.index[row_indices], "AI Direction"] = labels
        result.loc[result.index[row_indices], "AI Down Model Estimate %"] = np.round(down * 100, 1)
        result.loc[result.index[row_indices], "AI Sideways Model Estimate %"] = np.round(sideways * 100, 1)
        result.loc[result.index[row_indices], "AI Up Model Estimate %"] = np.round(up * 100, 1)
        result.loc[result.index[row_indices], "AI Model Status"] = "TRAINED"

        technical = result["Final Signal"].fillna("WAIT").astype(str).str.upper().to_numpy()
        metrics = bundle.get("metrics", {})
        balanced = _safe_num(metrics.get("walk_forward_balanced_accuracy", metrics.get("balanced_accuracy")), 0.0)
        reliable = balanced >= 0.55 and int(metrics.get("walk_forward_folds", 0) or 0) >= 3
        brain = np.full(len(result), "MODEL NOT TRAINED", dtype=object)
        brain[valid] = "WATCH — VALIDATION WEAK" if not reliable else "WATCH — LOW MODEL CONFIDENCE"
        if reliable:
            for local_i, global_i in enumerate(row_indices):
                side = labels[local_i]
                if confidence[local_i] < 0.60:
                    brain[global_i] = "WATCH — LOW MODEL CONFIDENCE"
                elif side == "UP" and technical[global_i] in ("BUY", "PRE-BIG BUY"):
                    brain[global_i] = "AI BUY"
                elif side == "DOWN" and technical[global_i] in ("SELL", "PRE-BIG SELL"):
                    brain[global_i] = "AI SELL"
                elif side in ("UP", "DOWN"):
                    brain[global_i] = "WATCH — TECHNICAL CONFLICT"
                else:
                    brain[global_i] = "WATCH — SIDEWAYS"
        result["AI Brain Signal"] = brain
    except Exception as exc:
        result["AI Model Status"] = "PREDICTION ERROR"
        result["AI Brain Signal"] = "WATCH — AI PREDICTION ERROR"
        result["AI Prediction Error"] = str(exc)[:160]
    return result



def _build_ai_total_top5(result, limit=5):
    """
    Read-only composite ranking across the scanner's existing AI/technical reports.
    If the supervised model is not trained, ranks using available technical reports
    and labels the basis explicitly; it never fabricates AI model estimates.
    """
    columns = [
        "AI Total Rank", "Symbol", "AI Total Score /100", "AI Report Direction",
        "AI Report Status", "AI Model Status", "AI Direction",
        "AI Up Model Estimate %", "AI Down Model Estimate %",
        "Best Stock Score", "Confirmation Strength %", "20M Pre-Move Score",
        "Big Move V2 Score", "Direction Score", "Final Signal", "Action Signal",
        "Common Gate Status", "1H→5M Confirmation", "Last Price",
        "Entry Price", "Stop Loss", "Target 1", "Signal Time (IST)",
        "Best Stock Reason", "Prediction Reason",
    ]
    if not isinstance(result, pd.DataFrame) or result.empty:
        return pd.DataFrame(columns=columns)

    d = result.copy()

    def numeric(names, default=0.0):
        for name in names:
            if name in d.columns:
                return pd.to_numeric(d[name], errors="coerce").fillna(default)
        return pd.Series(default, index=d.index, dtype=float)

    def text_col(names, default=""):
        for name in names:
            if name in d.columns:
                return d[name].fillna(default).astype(str).str.strip()
        return pd.Series(default, index=d.index, dtype=str)

    # Exclude rows that the existing Data Quality gate explicitly rejected.
    quality = text_col(["Data Quality"], "PASS").str.upper()
    d = d.loc[~quality.isin(["FAIL", "REJECT", "INVALID"])].copy()
    if d.empty:
        return pd.DataFrame(columns=columns)

    # Rebuild aligned series after filtering.
    def n(names, default=0.0):
        for name in names:
            if name in d.columns:
                return pd.to_numeric(d[name], errors="coerce").fillna(default)
        return pd.Series(default, index=d.index, dtype=float)

    def t(names, default=""):
        for name in names:
            if name in d.columns:
                return d[name].fillna(default).astype(str).str.strip()
        return pd.Series(default, index=d.index, dtype=str)

    best_score = n(["Best Stock Score"]).clip(0, 100)
    confirmation = n(["Confirmation Strength %"]).clip(0, 100)
    premove = n(["20M Pre-Move Score", "Big Move V2 Score", "Big Move Score"]).clip(0, 100)
    pa_score = n(["Direction Score", "15M PA Direction Score", "5M PA Direction Score"]).clip(0, 100)

    ai_status = t(["AI Model Status"], "NOT TRAINED").str.upper()
    ai_up = n(["AI Up Model Estimate %"])
    ai_down = n(["AI Down Model Estimate %"])
    ai_side = n(["AI Sideways Model Estimate %"])
    ai_direction = t(["AI Direction"], "NOT TRAINED").str.upper()
    ai_trained = ai_status.eq("TRAINED") & ai_direction.isin(["UP", "DOWN", "SIDEWAYS"])
    ai_confidence = pd.concat([ai_up, ai_down, ai_side], axis=1).max(axis=1).clip(0, 100)

    # Technical direction fallback when the supervised ML model is unavailable.
    final_signal = t(["Final Signal"], "WAIT").str.upper()
    action_signal = t(["Action Signal"], "WAIT").str.upper()

    def normalize_direction(value):
        value = str(value).upper().strip()
        if value.startswith(("BUY", "UP", "BULL")):
            return "UP"
        if value.startswith(("SELL", "DOWN", "BEAR")):
            return "DOWN"
        return "SIDEWAYS"

    # Try each existing technical report field until a directional result is found.
    tech_dir = pd.Series("SIDEWAYS", index=d.index, dtype=str)
    for direction_col in (
        "Price Direction", "PA Direction", "15M PA Direction",
        "Direction Movement", "Big Move V2 Direction", "Big Move Direction",
    ):
        if direction_col in d.columns:
            candidate = d[direction_col].fillna("SIDEWAYS").astype(str).map(normalize_direction)
            tech_dir = tech_dir.where(tech_dir.ne("SIDEWAYS"), candidate)
    fallback_signal_dir = final_signal.map(normalize_direction)
    tech_dir = tech_dir.where(tech_dir.ne("SIDEWAYS"), fallback_signal_dir)
    report_direction = ai_direction.where(ai_trained, tech_dir)
    report_direction = report_direction.where(report_direction.isin(["UP", "DOWN"]), "SIDEWAYS")

    # Use only existing report fields; missing components are omitted and weights
    # are renormalized so an untrained model does not create fake AI confidence.
    parts = [
        ("best", best_score, 0.30),
        ("confirmation", confirmation, 0.20),
        ("premove", premove, 0.15),
        ("price_action", pa_score, 0.10),
    ]
    raw_score = sum(series * weight for _, series, weight in parts)
    total_weight = sum(weight for _, _, weight in parts)

    if bool(ai_trained.any()):
        # Per-row AI contribution is zero for rows with no valid model estimate.
        raw_score = raw_score + ai_confidence.where(ai_trained, 0.0) * 0.20
        total_weight = total_weight + ai_trained.astype(float) * 0.20

    gate = t(["Common Gate Status"], "UNKNOWN").str.upper()
    liquidity_confirm = t(["1H→5M Confirmation"], "NOT CONFIRMED").str.upper()
    confirmed_bonus = (
        gate.eq("PASS") | liquidity_confirm.eq("CONFIRMED")
    ).astype(float) * 100.0
    raw_score = raw_score + confirmed_bonus * 0.05
    total_weight = total_weight + 0.05

    denominator = (
        total_weight if isinstance(total_weight, pd.Series)
        else pd.Series(float(total_weight), index=d.index, dtype=float)
    )
    d["AI Total Score /100"] = (raw_score / denominator.replace(0, np.nan)).fillna(0).clip(0, 100).round(1)
    d["AI Report Direction"] = report_direction
    aligned = ai_trained & ai_direction.eq(tech_dir)
    d["AI Report Status"] = np.select(
        [
            ai_trained & aligned & ai_direction.isin(["UP", "DOWN"]),
            ai_trained & ~aligned,
            ~ai_trained,
        ],
        [
            "AI + TECHNICAL ALIGNED",
            "AI / TECHNICAL DIVERGENCE",
            "TECHNICAL RANK — AI MODEL NOT TRAINED",
        ],
        default="SIDEWAYS / WAIT"
    )
    d["AI Total Rank"] = d["AI Total Score /100"].rank(method="first", ascending=False).astype(int)

    # Show the AI Brain's signal and existing trade-plan fields, without changing them.
    for col in columns:
        if col not in d.columns:
            if col in ("AI Total Rank", "AI Total Score /100"):
                continue
            d[col] = np.nan

    out = d.sort_values(
        ["AI Total Score /100", "Best Stock Score", "Confirmation Strength %"],
        ascending=[False, False, False],
        na_position="last"
    ).head(max(1, int(limit))).copy()
    out["AI Total Rank"] = range(1, len(out) + 1)
    return out[[c for c in columns if c in out.columns]]

def _build_excel(result, stamp):
    """Build the complete dashboard + scanner workbook from the current result DataFrame."""
    try:
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.formatting.rule import CellIsRule, FormulaRule
        from openpyxl.chart import BarChart, Reference

        buffer = io.BytesIO()
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            result.to_excel(writer, index=False, sheet_name="AI Scanner")
            sig = result.get("Action Signal", pd.Series(dtype=str)).fillna("WAIT").astype(str).str.upper()
            cnt = lambda prefix: int(sig.str.startswith(prefix).sum())
            dash_rows = [
                ["NSE AI PRO V18 — ADVANCED BIG MOVEMENT DASHBOARD", ""],
                ["Generated (IST)", stamp.strftime("%Y-%m-%d %H:%M:%S IST")],
                ["Total Stocks Scanned", int(len(result))],
                ["BUY", cnt("BUY")],
                ["SELL", cnt("SELL")],
                ["SWEEP UP", cnt("SWEEP UP")],
                ["SWEEP DOWN", cnt("SWEEP DOWN")],
                ["BREAKOUT", cnt("BREAKOUT")],
                ["BREAKDOWN", cnt("BREAKDOWN")],
                ["WAIT", cnt("WAIT")],
                ["", ""],
                ["TOP QUALIFIED STOCKS", ""],
            ]
            pd.DataFrame(dash_rows, columns=["Metric", "Value"]).to_excel(
                writer, index=False, header=False, sheet_name="Dashboard", startrow=0
            )
            top_cols = [c for c in [
                "Symbol", "Action Signal", "Final Signal", "Best Stock Score",
                "Confirmation Strength %", "Last Price", "Buy-side Liquidity", "Buy-side Liquidity Time (IST)",
                "Sell-side Liquidity", "Sell-side Liquidity Time (IST)", "Upside Sweep", "Upside Sweep Time (IST)",
                "Downside Sweep", "Downside Sweep Time (IST)", "Breakout Signal",
                "Multi-TF Breakout", "Breakout Retest", "AI Direction",
                "AI Up Model Estimate %", "AI Down Model Estimate %", "AI Brain Signal",
            ] if c in result.columns]
            top = result.copy()
            if "Best Stock Filter" in top.columns:
                top = top[top["Best Stock Filter"] == "PASS"]
            if "Best Stock Score" in top.columns:
                top = top.sort_values("Best Stock Score", ascending=False)
            top[top_cols].head(15).to_excel(
                writer, index=False, sheet_name="Dashboard", startrow=len(dash_rows)+1
            )

            # Dedicated all-report composite ranking (read-only; does not change signals).
            ai_top5 = _build_ai_total_top5(result, limit=5)
            if ai_top5.empty:
                ai_top5 = pd.DataFrame({"Status": ["No valid scanner rows for AI total ranking"]})
            ai_top5.to_excel(writer, index=False, sheet_name="AI_TOP_5")

            # Focused signal sheets. Existing full AI Scanner and Dashboard remain intact.
            def _write_filtered_sheet(sheet_name, frame):
                safe = frame.copy() if isinstance(frame, pd.DataFrame) else pd.DataFrame()
                if safe.empty:
                    safe = pd.DataFrame({"Status": ["No matching records in this scan"]})
                safe.to_excel(writer, index=False, sheet_name=sheet_name)

            final_col = result.get("Final Signal", pd.Series("", index=result.index)).fillna("").astype(str).str.upper()
            action_col = result.get("Action Signal", pd.Series("", index=result.index)).fillna("").astype(str).str.upper()
            _write_filtered_sheet("BUY_SELL", result[final_col.str.contains(r"^(?:BUY|SELL)", regex=True) | action_col.str.contains(r"^(?:BUY|SELL)", regex=True)])
            pre_mask = result.get("PRE-BIG Status", pd.Series("", index=result.index)).fillna("").astype(str).str.contains("PRE-BIG|BREAKOUT CONFIRMED|BREAKDOWN CONFIRMED", case=False, regex=True)
            _write_filtered_sheet("PRE_BIG", result[pre_mask])
            amd = result.get("AMD Stage", pd.Series("", index=result.index)).fillna("").astype(str).str.upper()
            _write_filtered_sheet("BULL_REVERSAL", result[amd.str.contains("MANIPULATION DOWN-SWEEP|DISTRIBUTION UP", regex=True)])
            _write_filtered_sheet("BEAR_REVERSAL", result[amd.str.contains("MANIPULATION UP-SWEEP|DISTRIBUTION DOWN", regex=True)])
            liq_cols = [c for c in result.columns if c.startswith("1H→5M") or c in (
                "Buy-side Liquidity", "Sell-side Liquidity", "Buy-side Liquidity Time (IST)",
                "Sell-side Liquidity Time (IST)", "Upside Sweep", "Upside Sweep Time (IST)",
                "Downside Sweep", "Downside Sweep Time (IST)", "Liquidity Sweep Detail")]
            liq_mask = result.get("1H→5M Early Signal", pd.Series("WAIT", index=result.index)).fillna("WAIT").astype(str).ne("WAIT") | result.get("1H→5M Confirmation", pd.Series("NOT CONFIRMED", index=result.index)).fillna("NOT CONFIRMED").astype(str).eq("CONFIRMED")
            _write_filtered_sheet("LIQUIDITY", result.loc[liq_mask, ["Symbol"] + liq_cols] if liq_cols else result.loc[liq_mask])
            slow_mask = result.get("Slow Volume Status", pd.Series("NO SETUP", index=result.index)).fillna("NO SETUP").astype(str).isin(["SLOW PRICE + VOLUME WATCH", "UP CONFIRMED", "DOWN CONFIRMED"])
            _write_filtered_sheet("SLOW_VOLUME", result[slow_mask])
            try:
                with _memory_connect() as conn:
                    history = pd.read_sql_query("""SELECT scanned_at AS 'Scan Time (IST)', symbol AS Stock,
                        final_signal AS 'Final Signal', direction_movement AS 'Direction Movement',
                        last_price AS 'Last Price', yahoo_signal_time AS 'Signal Time (IST)'
                        FROM scan_history ORDER BY scanned_at DESC LIMIT 10000""", conn)
            except Exception:
                history = pd.DataFrame()
            _write_filtered_sheet("SIGNAL_HISTORY", history)

            wb = writer.book
            ws = wb["Dashboard"]
            ws.freeze_panes = "A3"
            ws.column_dimensions["A"].width = 30
            ws.column_dimensions["B"].width = 34
            for col in range(3, max(ws.max_column, 2) + 1):
                ws.column_dimensions[ws.cell(1, col).column_letter].width = 22
            ws.merge_cells("A1:B1")
            ws["A1"].font = Font(bold=True, size=16, color="FFFFFF")
            ws["A1"].fill = PatternFill("solid", fgColor="17365D")
            ws["A1"].alignment = Alignment(horizontal="center")
            ws[2][0].font = Font(bold=True, color="17365D")
            ws[3][0].font = Font(bold=True, color="17365D")
            for r in range(3, 11):
                ws.cell(r, 1).font = Font(bold=True)
            header_row = len(dash_rows) + 2
            for cell in ws[header_row]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="305496")
            for row_cells in ws.iter_rows(min_row=header_row + 1):
                for cell in row_cells:
                    cell.alignment = Alignment(vertical="center")

            chart = BarChart()
            chart.type = "bar"
            chart.style = 10
            chart.title = "Signal Counts"
            chart.x_axis.title = "Signal"
            chart.y_axis.title = "Stocks"
            chart.x_axis.delete = False
            chart.y_axis.delete = False
            chart.height, chart.width = 7, 12
            chart.add_data(Reference(ws, min_col=2, min_row=4, max_row=10), titles_from_data=False)
            chart.set_categories(Reference(ws, min_col=1, min_row=4, max_row=10))
            # Anchored to the right of the top-stocks table (columns A-M) so it never covers it.
            ws.add_chart(chart, "O2")

            report = wb["AI Scanner"]
            report.freeze_panes = "A2"
            last_col = report.cell(1, report.max_column).column_letter
            report.auto_filter.ref = f"A1:{last_col}{max(report.max_row, 1)}"
            for cell in report[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="17365D")
                cell.alignment = Alignment(wrap_text=True, vertical="center")
            report.row_dimensions[1].height = 32
            for col_cells in report.columns:
                letter = col_cells[0].column_letter
                header = str(col_cells[0].value or "")
                report.column_dimensions[letter].width = min(max(len(header) + 2, 13), 28)
            headers = {str(c.value): c.column for c in report[1]}
            for key in ("Action Signal", "Final Signal", "Breakout Signal", "Multi-TF Breakout"):
                if key in headers:
                    col_letter = report.cell(1, headers[key]).column_letter
                    cell_range = f"{col_letter}2:{col_letter}{report.max_row}"
                    if key == "Action Signal":
                        # Action labels may include explanatory suffixes after BUY/SELL.
                        report.conditional_formatting.add(
                            cell_range,
                            FormulaRule(formula=[f'LEFT({col_letter}2,3)="BUY"'],
                                        fill=PatternFill("solid", fgColor="C6EFCE")),
                        )
                        report.conditional_formatting.add(
                            cell_range,
                            FormulaRule(formula=[f'LEFT({col_letter}2,4)="SELL"'],
                                        fill=PatternFill("solid", fgColor="F4CCCC")),
                        )
                    else:
                        report.conditional_formatting.add(
                            cell_range,
                            CellIsRule(operator="equal", formula=['"BUY"'],
                                       fill=PatternFill("solid", fgColor="C6EFCE")),
                        )
                        report.conditional_formatting.add(
                            cell_range,
                            CellIsRule(operator="equal", formula=['"SELL"'],
                                       fill=PatternFill("solid", fgColor="F4CCCC")),
                        )
            preferred_order = ["Dashboard", "BUY_SELL", "PRE_BIG", "BULL_REVERSAL",
                               "BEAR_REVERSAL", "LIQUIDITY", "SLOW_VOLUME", "SIGNAL_HISTORY", "AI Scanner"]
            wb._sheets = [wb[name] for name in preferred_order if name in wb.sheetnames]
        return buffer.getvalue(), ""
    except Exception as exc:
        return None, str(exc)



def _prescan_supabase_config():
    """Read Supabase credentials from Streamlit secrets or environment."""
    url = str(os.getenv("SUPABASE_URL", "") or "").strip().rstrip("/")
    key = str(os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or "").strip()
    if not url or not key:
        try:
            url = url or str(st.secrets.get("SUPABASE_URL", "")).strip().rstrip("/")
            key = key or str(st.secrets.get("SUPABASE_SERVICE_ROLE_KEY", "")).strip()
        except Exception:
            pass
    if not url or not key:
        raise RuntimeError("Supabase credentials missing. Configure SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in Streamlit Secrets.")
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    return url, key, headers


def _merge_remote_candle_cache(url, headers):
    """Merge cloud candle rows into the local DB without replacing local ledgers."""
    bucket = str(os.getenv("SUPABASE_STORAGE_BUCKET", "ai-scanner-memory"))
    resp = requests.get(
        f"{url}/storage/v1/object/{bucket}/ai_multi_agent_candle_memory.sqlite3",
        headers=headers, timeout=90,
    )
    if not (resp.ok and resp.content):
        return 0
    tmp = MEMORY_DB_PATH.with_suffix(".remote.tmp")
    tmp.write_bytes(resp.content)
    merged = 0
    try:
        with _memory_connect() as conn:
            conn.execute("ATTACH DATABASE ? AS remote", (str(tmp),))
            try:
                before = conn.total_changes
                conn.execute("""INSERT INTO candles
                    (symbol,timeframe,candle_time,open,high,low,close,volume,saved_at)
                    SELECT symbol,timeframe,candle_time,open,high,low,close,volume,saved_at
                    FROM remote.candles
                    WHERE 1
                    ON CONFLICT(symbol,timeframe,candle_time) DO UPDATE SET
                        open=excluded.open, high=excluded.high, low=excluded.low,
                        close=excluded.close, volume=excluded.volume, saved_at=excluded.saved_at
                    WHERE COALESCE(excluded.saved_at, '') > COALESCE(candles.saved_at, '')""")
                conn.execute("DELETE FROM candles WHERE timeframe='1H' AND substr(candle_time,12,5)='15:15'")
                merged = conn.total_changes - before
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("DETACH DATABASE remote")
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(tmp) + suffix).unlink()
            except Exception:
                pass
    return merged


def _load_latest_prescan_to_local_job(universe, batch_size=50, period="59d"):
    """Download a completed cloud pre-scan and hydrate existing SQLite job rows.

    The normal V18 report-finalization path then adds its existing AI/18th-agent/UI
    logic. No technical-agent formulas are changed here.
    """
    url, _key, headers = _prescan_supabase_config()
    # Restore the same persistent candle cache used by the scheduled worker.
    # A missing cache is non-fatal: the saved report can still be loaded.
    try:
        _merge_remote_candle_cache(url, headers)
    except Exception:
        pass
    runs_url = f"{url}/rest/v1/prescan_runs"
    run_resp = requests.get(
        runs_url, headers=headers,
        params={"select": "id,status,universe,scheduled_type,started_at,completed_at,total_symbols,completed_symbols,symbols",
                "status": "eq.DONE", "universe": f"eq.{universe}",
                "order": "completed_at.desc", "limit": "1"}, timeout=30,
    )
    run_resp.raise_for_status()
    runs = run_resp.json()
    if not runs:
        raise RuntimeError(f"No completed background report found for universe: {universe}")
    run = runs[0]
    symbols = run.get("symbols") or []
    if not symbols:
        raise RuntimeError("The latest background report has no saved symbol list.")
    rows = []
    offset, page_size = 0, 1000
    while True:
        resp = requests.get(
            f"{url}/rest/v1/prescan_rows", headers={**headers, "Range-Unit": "items", "Range": f"{offset}-{offset + page_size - 1}"},
            params={"select": "symbol,ticker,payload", "scan_id": f"eq.{run['id']}", "order": "symbol.asc", "limit": str(page_size)},
            timeout=60,
        )
        resp.raise_for_status()
        page = resp.json()
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    payload_by_symbol = {str(item.get("symbol")): item.get("payload") for item in rows if isinstance(item.get("payload"), dict)}
    ordered_rows = [payload_by_symbol[str(item[0])] for item in symbols if str(item[0]) in payload_by_symbol]
    if not ordered_rows:
        raise RuntimeError("The background report exists, but no stock result rows could be loaded.")
    config = {
        "universe": universe, "source_symbols": len(symbols), "symbols": symbols,
        "batch_size": int(batch_size), "period": str(period), "include_early": False,
        "news_enabled": False, "news_limit": 50,
        "prescan_run_id": run["id"], "prescan_completed_at": run.get("completed_at"),
    }
    job_id = _scan_job_create(config)
    completed_ts = _as_ist_timestamp(run.get("completed_at")) or datetime.now(IST)
    saved_at = completed_ts.strftime("%Y-%m-%d %H:%M:%S %Z")
    insert_rows = []
    for payload in ordered_rows:
        sym = str(payload.get("Symbol", ""))
        ticker = str(payload.get("Yahoo Symbol", ""))
        if sym and ticker:
            insert_rows.append((job_id, sym, ticker, sqlite3.Binary(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)), saved_at))
    with _memory_connect() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO scan_job_rows(job_id,symbol,ticker,payload,saved_at) VALUES (?,?,?,?,?)",
            insert_rows,
        )
        conn.execute(
            "UPDATE scan_jobs SET status='DONE',completed_symbols=?,updated_at=?,error=NULL WHERE job_id=?",
            (len(insert_rows), saved_at, job_id),
        )
    return job_id, run, len(insert_rows)

# =====================================================================
# V18 PATCH — paste this whole block into your scanner file ABOVE
# `def show_ai_multi_agent_scanner(...)`. It uses the names that already
# exist in your file (_memory_connect, _safe_num, _as_ist_timestamp, IST,
# TIMEFRAMES, _risk_levels_for_event, _is_fresh_signal_time, _stretch ...).
# Then apply the 4 small edits listed in the chat reply.
# =====================================================================

BIG_VOL_RVOL_MIN = 2.0        # alert threshold: >=2x prior 20 completed candles
LIQ_NEAR_PCT = 0.5            # "near liquidity" = within 0.5% of the level
BIG_MOVE_MIN_SCORE = 50       # minimum screening score to cache a big-move stock

_PATCH_TABLES_READY = False
_PATCH_LOCK = threading.Lock()


def _ensure_patch_tables():
    """Create the persistent caches once (safe on old databases)."""
    global _PATCH_TABLES_READY
    if _PATCH_TABLES_READY:
        return
    with _PATCH_LOCK:
        if _PATCH_TABLES_READY:
            return
        with _memory_connect() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS big_move_events (
                event_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, status TEXT NOT NULL,
                direction TEXT, score REAL, price REAL, range_high REAL, range_low REAL,
                rvol REAL, source TEXT, reason TEXT,
                first_seen_ist TEXT NOT NULL, last_seen_ist TEXT NOT NULL, candle_time_ist TEXT)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS liquidity_watch (
                symbol TEXT PRIMARY KEY, price REAL, buy_level REAL, buy_dist_pct REAL,
                sell_level REAL, sell_dist_pct REAL, state TEXT, bias TEXT,
                sweep_tf TEXT, sweep_time_ist TEXT, rvol REAL, updated_at_ist TEXT NOT NULL,
                buy_level_time_ist TEXT, sell_level_time_ist TEXT)""")
            # Additive migration for existing SQLite databases; preserve old rows.
            watch_columns = {r[1] for r in conn.execute("PRAGMA table_info(liquidity_watch)")}
            for col_name in ("buy_level_time_ist", "sell_level_time_ist"):
                if col_name not in watch_columns:
                    conn.execute(f"ALTER TABLE liquidity_watch ADD COLUMN {col_name} TEXT")
            conn.execute("""CREATE TABLE IF NOT EXISTS liquidity_touch_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                source_timeframe TEXT NOT NULL DEFAULT '15M',
                level REAL NOT NULL,
                touch_price REAL NOT NULL,
                candle_high REAL,
                candle_low REAL,
                rvol REAL,
                signal_time_ist TEXT NOT NULL,
                captured_at_ist TEXT NOT NULL)""")
            # Migrate databases created by earlier V18 builds without losing history.
            touch_columns = {r[1] for r in conn.execute("PRAGMA table_info(liquidity_touch_events)")}
            if "source_timeframe" not in touch_columns:
                conn.execute("ALTER TABLE liquidity_touch_events ADD COLUMN source_timeframe TEXT NOT NULL DEFAULT '15M'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_liquidity_touch_time ON liquidity_touch_events(signal_time_ist)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_big_move_seen ON big_move_events(last_seen_ist)")
            # One-time per-process cleanup: legacy sweep observations are WATCH-only, never trades.
            conn.execute("""UPDATE signal_events
                SET status='WATCH', outcome='NOT A TRADE', data_status='SWEEP WATCH'
                WHERE UPPER(signal_type) IN ('SWEEP UP','SWEEP DOWN')
                  AND (UPPER(status)='ACTIVE' OR UPPER(outcome) IN ('PENDING','ACTIVE'))""")
        _PATCH_TABLES_READY = True


def _today_text():
    return datetime.now(IST).strftime("%Y-%m-%d")


def _candle_is_recent(value, max_age_min, now=None):
    """True only for a completed candle from the reference day and within max_age_min."""
    stamp = _as_ist_timestamp(value)
    if stamp is None:
        return False
    now = _as_ist_timestamp(now) if now is not None else pd.Timestamp.now(tz=IST)
    if now is None:
        now = pd.Timestamp.now(tz=IST)
    if stamp.date() != now.date():
        return False
    age = (now - stamp).total_seconds() / 60.0
    return -2.0 <= age <= float(max_age_min)


# ---------------------------------------------------------------------
# NEW FORMULAS (additive; 17 agents untouched)
# ---------------------------------------------------------------------
_EXTRA_FORMULA_DEFAULTS = {
    "5M MACD State": "NO DATA", "5M MACD Hist": None,
    "5M BB Squeeze": "NO DATA", "5M BB Width Pctile": None,
    "5M ATR Expansion": None, "5M OBV Slope": None, "5M Volume Z": None,
    "Big Volume RVOL": None, "5M Turnover Cr": None, "Session Turnover Cr": None,
    "ORB State": "NO DATA", "Day High Dist %": None, "Day Low Dist %": None,
    "Gap %": None, "Big Volume Class": "NO DATA", "Big Volume Side": "WAIT",
    "Liq Buy Dist %": None, "Liq Sell Dist %": None, "Liquidity State": "NO DATA",
    "Big Move V2 Direction": "WAIT", "Big Move V2 Score": 0,
    "Big Move V2 Reason": "Need 35 completed 5M candles", "Formula Status": "NO DATA",
}


def _extra_formulas(frame_5m, row=None):
    """MACD, Bollinger squeeze, ATR expansion, OBV slope, volume z-score, turnover,
    opening-range state, day-high/low distance, gap %, liquidity distance and a
    Big Move V2 screening score. Scores are NOT probabilities."""
    out = dict(_EXTRA_FORMULA_DEFAULTS)
    row = row or {}
    req = ["Time", "Open", "High", "Low", "Close", "Volume"]
    try:
        if not isinstance(frame_5m, pd.DataFrame) or not set(req).issubset(frame_5m.columns):
            return out
        d = frame_5m[req].copy()
        d["Time"] = pd.to_datetime(d["Time"], errors="coerce")
        for col in req[1:]:
            d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna().sort_values("Time").drop_duplicates("Time", keep="last").reset_index(drop=True)
        if len(d) < 35:
            out["Formula Status"] = f"NEED 35 5M CANDLES; HAVE {len(d)}"
            return out
        o, h, l, c, v = (d[k].astype(float) for k in ("Open", "High", "Low", "Close", "Volume"))
        price = float(c.iloc[-1])
        if price <= 0:
            return out
        day = d["Time"].dt.date
        last_day = day.iloc[-1]
        sess = d[day == last_day].reset_index(drop=True)
        prev = d[day < last_day]

        # 1) MACD (12,26,9) histogram
        macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        hist = macd - macd.ewm(span=9, adjust=False).mean()
        hn, hp = float(hist.iloc[-1]), float(hist.iloc[-2])
        if hn > 0:
            macd_state = "BULL RISING" if hn > hp else "BULL FADING"
        else:
            macd_state = "BEAR FALLING" if hn < hp else "BEAR FADING"

        # 2) Bollinger squeeze (width in lowest 20% of last 60 bars)
        mid = c.rolling(20).mean()
        sd = c.rolling(20).std(ddof=0)
        width = (4 * sd / mid.replace(0, np.nan) * 100).dropna().tail(60)
        pctile = float((width <= width.iloc[-1]).mean() * 100) if len(width) >= 20 else np.nan
        squeeze = bool(np.isfinite(pctile) and pctile <= 20)

        # 3) ATR expansion: ATR(5) / ATR(20)
        pc = c.shift(1)
        tr = pd.concat([(h - l), (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
        atr20 = float(tr.tail(20).mean())
        atr_ratio = float(tr.tail(5).mean()) / atr20 if atr20 > 0 else np.nan

        # 4) OBV slope on the current session, normalised to -1..+1
        obv_slope = np.nan
        if len(sess) >= 8:
            sc, sv = sess["Close"].astype(float), sess["Volume"].astype(float)
            obv = (np.sign(sc.diff().fillna(0)) * sv).cumsum()
            n = min(7, len(sess) - 1)
            obv_slope = float(np.clip((obv.iloc[-1] - obv.iloc[-1 - n]) / max(sv.tail(n).sum(), 1.0), -1, 1))

        # 5) Volume z-score + RVOL against the previous 20 candles
        base = v.iloc[-21:-1]
        mu, sig = float(base.mean()), float(base.std(ddof=0))
        rvol = float(v.iloc[-1]) / mu if mu > 0 else 0.0
        vz = (float(v.iloc[-1]) - mu) / sig if sig > 0 else 0.0

        # 6) Turnover (INR crore)
        turn_last = price * float(v.iloc[-1]) / 1e7
        typ = (sess["High"] + sess["Low"] + sess["Close"]) / 3
        turn_sess = float((typ * sess["Volume"]).sum() / 1e7)

        # 7) Opening range (first 3 x 5M = 15 minutes)
        orb = "INSIDE OR"
        if len(sess) < 4:
            orb = "OR FORMING"
        else:
            orh, orl = float(sess["High"].iloc[:3].max()), float(sess["Low"].iloc[:3].min())
            orb = "ORB UP" if price > orh else "ORB DOWN" if price < orl else "INSIDE OR"

        # 8) Day high/low distance and gap %
        dh, dl = float(sess["High"].max()), float(sess["Low"].min())
        dist_high = (dh - price) / price * 100
        dist_low = (price - dl) / price * 100
        gap = np.nan
        if not prev.empty and len(sess):
            pclose = float(prev["Close"].iloc[-1])
            if pclose > 0:
                gap = (float(sess["Open"].iloc[0]) / pclose - 1) * 100

        # 9) Big-volume class (candle direction decides the side)
        side = "BUY" if c.iloc[-1] > o.iloc[-1] else "SELL" if c.iloc[-1] < o.iloc[-1] else "WAIT"
        if rvol >= 3.0:
            vclass = "EXTREME VOLUME"
        elif rvol >= 2.0:
            vclass = "BIG VOLUME"
        elif rvol >= 1.5:
            vclass = "RISING VOLUME"
        else:
            vclass = "NORMAL"

        # 10) Liquidity distance (15M levels vs latest 5M close)
        buy = _safe_num(row.get("15M Buy-side Liquidity"), np.nan)
        sell = _safe_num(row.get("15M Sell-side Liquidity"), np.nan)
        buy_dist = (buy - price) / price * 100 if np.isfinite(buy) else np.nan
        sell_dist = (price - sell) / price * 100 if np.isfinite(sell) else np.nan
        if str(row.get("15M Upside Sweep", "NO")).upper() == "YES":
            liq_state = "SWEEP UP"
        elif str(row.get("15M Downside Sweep", "NO")).upper() == "YES":
            liq_state = "SWEEP DOWN"
        elif np.isfinite(buy_dist) and 0 <= buy_dist <= LIQ_NEAR_PCT:
            liq_state = "NEAR BUY-SIDE LIQUIDITY"
        elif np.isfinite(sell_dist) and 0 <= sell_dist <= LIQ_NEAR_PCT:
            liq_state = "NEAR SELL-SIDE LIQUIDITY"
        else:
            liq_state = "NOT NEAR"

        # 11) Big Move V2 — directional votes + volatility/volume context
        d15 = str(row.get("15M", "WAIT")).upper()
        bull = [hn > 0, np.isfinite(obv_slope) and obv_slope >= 0.10, orb == "ORB UP",
                dist_high <= 0.30, side == "BUY", d15 == "BUY"]
        bear = [hn < 0, np.isfinite(obv_slope) and obv_slope <= -0.10, orb == "ORB DOWN",
                dist_low <= 0.30, side == "SELL", d15 == "SELL"]
        nb, ns = sum(bull), sum(bear)
        if nb >= 3 and nb >= ns + 2:
            direction, votes = "UP", nb
        elif ns >= 3 and ns >= nb + 2:
            direction, votes = "DOWN", ns
        else:
            direction, votes = "WAIT", max(nb, ns)
        score = (15 if squeeze else 0)
        score += 15 if (np.isfinite(atr_ratio) and atr_ratio >= 1.3) else 8 if (np.isfinite(atr_ratio) and atr_ratio >= 1.1) else 0
        score += 20 if rvol >= 2.0 else 10 if rvol >= 1.5 else 0
        score += int(round(votes * 7.5))
        score = int(min(100, score))
        if direction == "WAIT":
            score = min(score, 55)
        reason = (f"votes UP {nb}/6, DOWN {ns}/6; squeeze={'Y' if squeeze else 'N'}; "
                  f"ATR x{atr_ratio:.2f}; RVOL {rvol:.2f}x; MACD {macd_state}; {orb}")

        out.update({
            "5M MACD State": macd_state, "5M MACD Hist": round(hn, 4),
            "5M BB Squeeze": "SQUEEZE" if squeeze else "NORMAL",
            "5M BB Width Pctile": round(pctile, 1) if np.isfinite(pctile) else None,
            "5M ATR Expansion": round(atr_ratio, 2) if np.isfinite(atr_ratio) else None,
            "5M OBV Slope": round(obv_slope, 3) if np.isfinite(obv_slope) else None,
            "5M Volume Z": round(vz, 2), "Big Volume RVOL": round(rvol, 2),
            "5M Turnover Cr": round(turn_last, 3), "Session Turnover Cr": round(turn_sess, 2),
            "ORB State": orb, "Day High Dist %": round(dist_high, 3), "Day Low Dist %": round(dist_low, 3),
            "Gap %": round(gap, 2) if np.isfinite(gap) else None,
            "Big Volume Class": vclass, "Big Volume Side": side,
            "Liq Buy Dist %": round(buy_dist, 3) if np.isfinite(buy_dist) else None,
            "Liq Sell Dist %": round(sell_dist, 3) if np.isfinite(sell_dist) else None,
            "Liquidity State": liq_state,
            "Big Move V2 Direction": direction, "Big Move V2 Score": score,
            "Big Move V2 Reason": reason + ". Screening score, not probability.",
            "Formula Status": "OK",
        })
        return out
    except Exception as exc:
        out["Formula Status"] = "ERROR: " + str(exc)[:120]
        return out


# ---------------------------------------------------------------------
# FIXED CAPTURE: BUY / SELL / SWEEP signals (replaces _capture_signal_events)
# Old bug: any 15M breakout flag threw away even valid BUY/SELL signals,
# and pure breakouts could never be saved.
# ---------------------------------------------------------------------
def _nifty_trend_for_ledger():
    """Return a thread-safe cached NIFTY trend for signal-ledger snapshots."""
    key = ("nifty_trend_ledger",)
    cached = _ttl_cache_get(key, 120)
    if cached is not None:
        return cached
    try:
        trend = str(_nifty_market_context().get("Final", "NO DATA") or "NO DATA")
    except Exception:
        trend = "NO DATA"
    if trend != "NO DATA":
        _ttl_cache_set(key, trend)
    return trend


def _capture_signal_events(result, reference_time=None):
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    actionable = {"BUY", "SELL"}
    rows = []
    early_watch_rows = []
    # Compute once per capture call; safe for the background scan worker.
    nifty_trend = _nifty_trend_for_ledger()
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "")).strip()
        if not symbol:
            continue
        final_signal = str(row.get("Final Signal", "WAIT") or "WAIT").strip().upper()
        breakout = str(row.get("Breakout Signal", "WAIT") or "WAIT").strip().upper()
        multi = str(row.get("Multi-TF Breakout", "WAIT") or "WAIT").strip().upper()
        advanced = str(row.get("Advanced Big Move", "") or "").strip().upper()
        signal_type, direction = None, None
        # Accuracy ledger is deliberately strict: only the strict-gate Final
        # Signal can create a trade. Advanced/Breakout confirmations remain
        # informational and are displayed in their own scanner reports.
        if final_signal in actionable:
            direction = "UP" if final_signal == "BUY" else "DOWN"
            opposite_confirmed = (
                (direction == "UP" and multi == "BREAKDOWN CONFIRMED") or
                (direction == "DOWN" and multi == "BREAKOUT CONFIRMED") or
                (direction == "UP" and advanced == "SELL CONFIRMED") or
                (direction == "DOWN" and advanced == "BUY CONFIRMED")
            )
            if opposite_confirmed:
                continue
            signal_type = final_signal
        # Record the early liquidity sweep independently of any later
        # confirmed/agent signal. It is WATCH-only and never an accuracy trade.
        early_label = str(row.get("1H→5M Early Signal", "WAIT") or "WAIT").strip().upper()
        early_stamp = _as_ist_timestamp(row.get("1H→5M Early Signal Time (IST)"))
        if early_label.startswith(("EARLY BUY", "EARLY SELL")) and early_stamp is not None and _is_fresh_signal_time(early_stamp, now=reference_time, max_age_minutes=15):
            early_direction = "UP" if early_label.startswith("EARLY BUY") else "DOWN"
            early_price = _safe_num(row.get("Last Price"), 0.0)
            if early_price > 0:
                early_text = early_stamp.isoformat(timespec="seconds")
                early_type = f"1H→5M {early_label} — WATCH ONLY"
                early_key = f"{symbol}|{early_type}|{early_text}"
                early_watch_rows.append((early_key, symbol, str(row.get("Yahoo Symbol", "") or "").strip(),
                    early_type, early_direction, float(early_price), early_text, now_text, now_text))
        # A false breakout suppresses a trade event, not the independent early-sweep WATCH above.
        if advanced == "FALSE BREAKOUT RISK":
            continue
        if not signal_type:
            continue
        # Confirmed 1H→5M entries are timestamped at the 5M confirmation
        # candle close, not the older 15M reporting candle close.
        event_time_value = row.get("1H→5M Confirm Candle Time (IST)") if (
            final_signal in ("BUY", "SELL") and
            str(row.get("1H→5M Confirmation", "")).strip().upper() == "CONFIRMED"
        ) else row.get("Signal Time (IST)")
        candle_time = _as_ist_timestamp(event_time_value)
        # Strict Final BUY/SELL ledger entries use the shorter actionable-entry
        # window; informational signal types retain the general event window.
        event_max_age = SIGNAL_MAX_AGE_MINUTES if final_signal in ("BUY", "SELL") else OTHER_EVENT_MAX_AGE_MINUTES
        if candle_time is None or not _is_fresh_signal_time(
            candle_time, now=reference_time, max_age_minutes=event_max_age
        ):
            continue
        price = _safe_num(row.get("Entry Price"), 0.0)
        if price <= 0:
            price = _safe_num(row.get("Last Price"), 0.0)
        if price <= 0:
            continue
        stop, target = _risk_levels_for_event(row, direction, price)
        yahoo_symbol = str(row.get("Yahoo Symbol", "") or "").strip()
        ctext = candle_time.isoformat(timespec="seconds")
        # Patch A: snapshot the exact context used to judge this signal.
        # NIFTY trend comes from a thread-safe cached calculation, not session_state.
        ctx = (
            str(row.get("Market Regime", "") or ""),
            _safe_num(row.get("1H→5M Confirm RVOL"), None),
            nifty_trend,
            str(row.get("1H→5M Liquidity Strength Grade", "") or ""),
            int(candle_time.hour),
            str(row.get("1H Common Trend", "") or ""),
        )
        rows.append((f"{symbol}|{signal_type}|{ctext}", symbol, yahoo_symbol, signal_type, direction,
                     float(price), ctext, now_text, now_text, stop, target, *ctx))
    if not rows and not early_watch_rows:
        return 0
    with _memory_connect() as conn:
        rows = _drop_recent_duplicate_events(conn, rows) if rows else []
        before = conn.total_changes
        if rows:
            conn.executemany("""INSERT OR IGNORE INTO signal_events
            (event_key,symbol,yahoo_symbol,signal_type,direction,signal_price,
             signal_time_ist,created_at_ist,current_price_time_ist,stop_price,target_price,
             regime,rvol_at_signal,nifty_trend,liq_strength,signal_hour,htf_trend,
             risk_reward,data_status,status,outcome)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1.5,'WAITING','ACTIVE','PENDING')""", rows)
        if rows:
            # Research outcomes are recorded only for actual Final BUY/SELL ledger events.
            # Same entry and target are used for both stop variants to isolate stop distance.
            for event_row in rows:
                event_key, symbol, yahoo_symbol, signal_type, direction, entry, signal_time = event_row[:7]
                stop_15m = _safe_num(event_row[9], np.nan) if len(event_row) > 9 else np.nan
                target = _safe_num(event_row[10], np.nan) if len(event_row) > 10 else np.nan
                source_row = result[result["Symbol"].astype(str).str.strip() == str(symbol)]
                atr_5m = _safe_num(source_row.iloc[0].get("5M ATR 14"), np.nan) if not source_row.empty else np.nan
                entry_value = _safe_num(entry, np.nan)
                stop_5m = (float(entry_value) - 1.5 * atr_5m if direction == "UP" else float(entry_value) + 1.5 * atr_5m) if np.isfinite(atr_5m) and atr_5m > 0 else None
                stop_15m_value = float(stop_15m) if np.isfinite(stop_15m) and stop_15m > 0 else None
                if not np.isfinite(entry_value) or entry_value <= 0:
                    continue
                # Each stop has its own 1.5R target, isolating complete stop/target systems.
                target_5m = (entry_value + 1.5 * abs(entry_value - stop_5m) if direction == "UP" else
                             entry_value - 1.5 * abs(entry_value - stop_5m)) if stop_5m is not None else None
                target_15m = (entry_value + 1.5 * abs(entry_value - stop_15m_value) if direction == "UP" else
                              entry_value - 1.5 * abs(entry_value - stop_15m_value)) if stop_15m_value is not None else None
                target_value = float(target) if np.isfinite(target) and target > 0 else None
                event = conn.execute("SELECT event_id FROM signal_events WHERE event_key=?", (event_key,)).fetchone()
                if not event:
                    continue
                event_id = int(event[0])
                status_5m = "PENDING" if stop_5m is not None and target_5m is not None else "UNAVAILABLE"
                status_15m = "PENDING" if stop_15m_value is not None and target_15m is not None else "UNAVAILABLE"
                conn.execute("""INSERT OR IGNORE INTO signal_atr_research_outcomes
                    (event_id,symbol,direction,entry_price,signal_time_ist,stop_5m,stop_15m,shared_target,
                     outcome_5m,outcome_15m,updated_at_ist,target_5m,target_15m)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (event_id, symbol, direction, float(entry_value), signal_time, stop_5m, stop_15m_value,
                     target_value, status_5m, status_15m, now_text, target_5m, target_15m))
        if early_watch_rows:
            # WATCH rows are excluded from ACTIVE price tracking and accuracy stats.
            conn.executemany("""INSERT OR IGNORE INTO signal_events
                (event_key,symbol,yahoo_symbol,signal_type,direction,signal_price,
                 signal_time_ist,created_at_ist,current_price_time_ist,data_status,status,outcome)
                VALUES (?,?,?,?,?,?,?,?,?,'EARLY WATCH','WATCH','NOT A TRADE')""", early_watch_rows)
        return conn.total_changes - before


# ---------------------------------------------------------------------
# FIXED CAPTURE: BIG VOLUME (replaces _capture_volume_expansion_events)
# Old bug: no freshness check, so yesterday's / restored candles showed as "live".
# ---------------------------------------------------------------------
def _capture_volume_expansion_events(result, threshold=BIG_VOL_RVOL_MIN, reference_time=None):
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    max_age = {"5M": 30, "15M": 60, "1H": 120}
    rows = []
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "") or "").strip()
        if not symbol:
            continue
        for tf in TIMEFRAMES:
            rvol = _safe_num(row.get(f"{tf} RVOL"), 0.0)
            direction = str(row.get(f"{tf} Candle Direction", "WAIT")).upper()
            volume = _safe_num(row.get(f"{tf} Candle Volume"), 0.0)
            average = _safe_num(row.get(f"{tf} Average Volume 20"), 0.0)
            price = _safe_num(row.get("Last Price"), 0.0)
            close_text = row.get(f"{tf} Candle Close (IST)")
            stamp = _as_ist_timestamp(close_text)
            if (rvol < threshold or direction not in ("BUY", "SELL") or volume <= 0
                    or average <= 0 or stamp is None or not _candle_is_recent(close_text, max_age[tf], now=reference_time)):
                continue
            stext = stamp.isoformat(timespec="seconds")
            rows.append((f"{symbol}|{tf}|{direction}|{stext}", symbol, tf, direction, volume, average,
                         rvol, price if price > 0 else None, stext, now_text))
    if not rows:
        return 0
    with _memory_connect() as conn:
        before = conn.total_changes
        conn.executemany("""INSERT OR IGNORE INTO volume_expansion_events
            (event_key,symbol,timeframe,direction,candle_volume,average_volume,rvol,last_price,
             signal_time_ist,captured_at_ist) VALUES (?,?,?,?,?,?,?,?,?,?)""", rows)
        return conn.total_changes - before


# ---------------------------------------------------------------------
# NEW PERSISTENT CACHES: big-movement stocks + liquidity watch
# ---------------------------------------------------------------------
_BIG_MOVE_STATUSES = {
    "PRE-BIG WATCH", "BREAKOUT DETECTED", "BREAKDOWN DETECTED", "RETEST WAITING",
    "BUY CONFIRMED", "SELL CONFIRMED", "RETEST HELD — 15M WAIT", "RETEST REJECTED — 15M WAIT",
    "BREAKOUT WATCH", "BREAKDOWN WATCH", "PRE-BIG BULLISH WATCH", "PRE-BIG BEARISH WATCH",
}
_PREBIG_STATUSES = {
    "PRE-BIG BULLISH WATCH", "PRE-BIG BEARISH WATCH",
    "BULLISH BREAKOUT CONFIRMED", "BEARISH BREAKDOWN CONFIRMED",
}


def _capture_big_move_events(result, reference_time=None):
    """Cache big-movement stocks in SQLite (one row per symbol/source/status/day, updated in place)."""
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    _ensure_patch_tables()
    today, now_text = _today_text(), datetime.now(IST).isoformat(timespec="seconds")
    rows = []
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "") or "").strip()
        close_text = row.get("5M Candle Close (IST)")
        if not symbol or not _candle_is_recent(close_text, 30, now=reference_time):
            continue
        price = _safe_num(row.get("Last Price"), 0.0)
        cands = []
        adv = str(row.get("Advanced Big Move", "") or "").upper()
        if adv in _BIG_MOVE_STATUSES and _safe_num(row.get("Big Move Score"), 0) >= BIG_MOVE_MIN_SCORE:
            cands.append((adv, str(row.get("Big Move Direction", "WAIT")), _safe_num(row.get("Big Move Score")),
                          "ADVANCED", row.get("Big Move Range High"), row.get("Big Move Range Low"),
                          row.get("Big Move RVOL"), row.get("Big Move Reason")))
        pre = str(row.get("PRE-BIG Status", "") or "").upper()
        if pre in _PREBIG_STATUSES and _safe_num(row.get("PRE-BIG Score"), 0) >= BIG_MOVE_MIN_SCORE:
            cands.append((pre, str(row.get("PRE-BIG Direction", "WAIT")), _safe_num(row.get("PRE-BIG Score")),
                          "5M PRE-BIG", row.get("PRE-BIG Range High"), row.get("PRE-BIG Range Low"),
                          row.get("PRE-BIG RVOL"), row.get("PRE-BIG Reason")))
        # New additive 3-layer system: compression watch + impulse + extension warning.
        comp_dir = str(row.get("Early Compression Direction", "WAIT") or "WAIT").upper()
        comp_status = str(row.get("Early Compression Status", "") or "").upper()
        comp_score = _safe_num(row.get("Early Compression Score"), 0)
        if comp_dir in ("UP", "DOWN") and comp_status in ("PRE-BIG BUY WATCH", "PRE-BIG SELL WATCH") and comp_score >= 55:
            cands.append(("PRE-BIG BUY WATCH" if comp_dir == "UP" else "PRE-BIG SELL WATCH", comp_dir,
                          comp_score, "EARLY COMPRESSION", row.get("Big Move Range High"), row.get("Big Move Range Low"),
                          row.get("Impulse RVOL"), row.get("Early Compression Reason")))
        impulse_status = str(row.get("Impulse Status", "") or "").upper()
        impulse_dir = str(row.get("Impulse Direction", "WAIT") or "WAIT").upper()
        impulse_score = _safe_num(row.get("Impulse Score"), 0)
        if impulse_status in ("BIG IMPULSE UP", "BIG IMPULSE DOWN") and impulse_dir in ("UP", "DOWN") and impulse_score >= 60:
            cands.append((impulse_status, impulse_dir, impulse_score, "5M IMPULSE",
                          None, None, row.get("Impulse RVOL"),
                          f"{row.get('Impulse Stage')}: {row.get('Impulse Reason')}"))
        elif impulse_status in ("IMPULSE BUILDING UP", "IMPULSE BUILDING DOWN") and impulse_dir in ("UP", "DOWN") and impulse_score >= 55:
            cands.append((impulse_status, impulse_dir, impulse_score, "5M IMPULSE BUILDING",
                          None, None, row.get("Impulse RVOL"),
                          row.get("Impulse Reason")))
        v2_dir = str(row.get("Big Move V2 Direction", "WAIT") or "WAIT").upper()
        if v2_dir in ("UP", "DOWN") and _safe_num(row.get("Big Move V2 Score"), 0) >= 70:
            cands.append((f"BIG MOVE V2 {v2_dir}", v2_dir, _safe_num(row.get("Big Move V2 Score")),
                          "V2 FORMULA", None, None, row.get("Big Volume RVOL"), row.get("Big Move V2 Reason")))

        # Preserve early watch states even when they are not yet confirmed entries.
        # These are deliberately labelled WATCH, not BUY/SELL execution signals.
        early_status = str(row.get("20M Status", "") or "").strip().upper()
        early_dir = str(row.get("20M Direction", "WAIT") or "WAIT").strip().upper()
        early_score = _safe_num(row.get("20M Pre-Move Score"), 0)
        if early_status in ("WATCH", "BREAKOUT WATCH — VOLUME/BODY NOT CONFIRMED",
                            "CONFIRMED BREAKOUT") and early_dir in ("UP", "DOWN"):
            watch_name = ("BIG BUY WATCH" if early_dir == "UP" else "BIG SELL WATCH")
            if early_status == "BREAKOUT WATCH — VOLUME/BODY NOT CONFIRMED":
                watch_name = "BREAKOUT WATCH" if early_dir == "UP" else "BREAKDOWN WATCH"
            elif early_status == "CONFIRMED BREAKOUT":
                watch_name = "BREAKOUT CONFIRMED" if early_dir == "UP" else "BREAKDOWN CONFIRMED"
            cands.append((watch_name, early_dir, early_score, "20M PRE-MOVE",
                          row.get("20M Range High"), row.get("20M Range Low"),
                          row.get("20M RVOL"), row.get("20M Reason")))

        multi_break = str(row.get("Multi-TF Breakout", "") or "").upper()
        breakout_signal = str(row.get("Breakout Signal", "") or "").upper()
        if multi_break == "PROVISIONAL — WAIT" and breakout_signal in ("BREAKOUT", "BREAKDOWN"):
            bdir = "UP" if breakout_signal == "BREAKOUT" else "DOWN"
            cands.append(("BREAKOUT WATCH" if bdir == "UP" else "BREAKDOWN WATCH",
                          bdir, max(50, _safe_num(row.get("Big Move Score"), 0)),
                          "15M BREAKOUT", row.get("Breakout Level"), row.get("Breakdown Level"),
                          row.get("15M RVOL"), row.get("Breakout Reason")))

        for status, direction, score, source, hi, lo, rvol, reason in cands:
            rows.append((f"{symbol}|{source}|{status}|{today}", symbol, status, direction, float(score),
                         price if price > 0 else None, _safe_num(hi, np.nan), _safe_num(lo, np.nan),
                         _safe_num(rvol, np.nan), source, str(reason or "")[:300],
                         now_text, now_text, str(close_text or "")))
    if not rows:
        return 0
    clean = [tuple(None if (isinstance(x, float) and not math.isfinite(x)) else x for x in r) for r in rows]
    with _memory_connect() as conn:
        conn.executemany("""INSERT INTO big_move_events
            (event_key,symbol,status,direction,score,price,range_high,range_low,rvol,source,reason,
             first_seen_ist,last_seen_ist,candle_time_ist) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(event_key) DO UPDATE SET score=excluded.score, price=excluded.price,
              range_high=excluded.range_high, range_low=excluded.range_low, rvol=excluded.rvol,
              reason=excluded.reason, last_seen_ist=excluded.last_seen_ist,
              candle_time_ist=excluded.candle_time_ist""", clean)
    return len(clean)


def _capture_liquidity_watch(result, reference_time=None):
    """Cache all scanned stocks against 1H liquidity levels; near list uses 0.5% distance."""
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    _ensure_patch_tables()
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    rows = []
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "") or "").strip()
        if not symbol or not _candle_is_recent(row.get("5M Candle Close (IST)"), 30, now=reference_time):
            continue
        price = _safe_num(row.get("Last Price"), 0.0)
        buy = _safe_num(row.get("1H Buy-side Liquidity"), np.nan)
        sell = _safe_num(row.get("1H Sell-side Liquidity"), np.nan)
        if price <= 0 or not (np.isfinite(buy) or np.isfinite(sell)):
            continue
        buy_time = row.get("1H Buy-side Liquidity Time (IST)")
        sell_time = row.get("1H Sell-side Liquidity Time (IST)")
        # Absolute distance means the watch still catches price sitting just beyond a swept level.
        buy_d = abs((buy - price) / price * 100.0) if np.isfinite(buy) else np.nan
        sell_d = abs((price - sell) / price * 100.0) if np.isfinite(sell) else np.nan

        state = bias = sweep_tf = sweep_time = None
        # Fresh 1H sweep gets priority, but remains a WATCH state, not an entry signal.
        for flag, tcol, st_name, st_bias in (
            ("1H Upside Sweep", "1H Upside Sweep Time (IST)", "1H BUY-SIDE SWEPT", "SELL WATCH"),
            ("1H Downside Sweep", "1H Downside Sweep Time (IST)", "1H SELL-SIDE SWEPT", "BUY WATCH"),
        ):
            if str(row.get(flag, "NO")).upper() == "YES" and _candle_is_recent(row.get(tcol), 120, now=reference_time):
                candidate = _as_ist_timestamp(row.get(tcol))
                current = _as_ist_timestamp(sweep_time) if sweep_time else None
                if candidate is not None and (current is None or candidate > current):
                    state, bias, sweep_tf = st_name, st_bias, "1H"
                    sweep_time = candidate.isoformat(timespec="seconds")

        buy_near = np.isfinite(buy_d) and buy_d <= LIQ_NEAR_PCT
        sell_near = np.isfinite(sell_d) and sell_d <= LIQ_NEAR_PCT
        if state is None:
            if buy_near and sell_near:
                state, bias = "NEAR BOTH 1H LIQUIDITY AREAS", "WAIT FOR SWEEP + CONFIRMATION"
            elif buy_near:
                state, bias = "NEAR 1H BUY-SIDE LIQUIDITY", "ABOVE/BELOW LEVEL — BREAKOUT OR REJECTION WATCH"
            elif sell_near:
                state, bias = "NEAR 1H SELL-SIDE LIQUIDITY", "ABOVE/BELOW LEVEL — BREAKDOWN OR REVERSAL WATCH"
            else:
                state, bias = "1H LEVELS — NOT NEAR", "WAIT — PRICE OUTSIDE 0.5% AREA"
        fin = lambda x: float(x) if np.isfinite(x) else None
        rows.append((symbol, price, fin(buy), fin(buy_d), fin(sell), fin(sell_d), state, bias,
                     sweep_tf, sweep_time, _safe_num(row.get("1H RVOL"), 0.0), now_text,
                     str(buy_time) if buy_time else None, str(sell_time) if sell_time else None))
    with _memory_connect() as conn:
        conn.execute("DELETE FROM liquidity_watch WHERE substr(updated_at_ist,1,10)<>?", (_today_text(),))
        if rows:
            conn.executemany("""INSERT OR REPLACE INTO liquidity_watch
                (symbol,price,buy_level,buy_dist_pct,sell_level,sell_dist_pct,state,bias,
                 sweep_tf,sweep_time_ist,rvol,updated_at_ist,buy_level_time_ist,sell_level_time_ist)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    return len(rows)


def _capture_liquidity_touch_events(result, reference_time=None):
    """Record completed 5M candle touches of both 15M and 1H liquidity levels.

    `timeframe` is the touch candle timeframe (5M); `source_timeframe` is the
    timeframe that supplied the liquidity level (15M or 1H). This is a touch
    event only, not an entry confirmation.
    """
    if not isinstance(result, pd.DataFrame) or result.empty:
        return 0
    _ensure_patch_tables()
    now_text = datetime.now(IST).isoformat(timespec="seconds")
    rows = []
    for _, row in result.iterrows():
        if str(row.get("Data Quality", "PASS")).strip().upper() != "PASS":
            continue
        symbol = str(row.get("Symbol", "") or "").strip()
        if not symbol:
            continue
        stamp = _as_ist_timestamp(row.get("5M Candle Close (IST)"))
        if stamp is None or not _candle_is_recent(stamp, 10, now=reference_time):
            continue
        high = _safe_num(row.get("5M Candle High"), np.nan)
        low = _safe_num(row.get("5M Candle Low"), np.nan)
        close = _safe_num(row.get("Last Price"), 0.0)
        rvol = _safe_num(row.get("5M RVOL"), _safe_num(row.get("5M RVOL SMA20"), 0.0))
        if not (np.isfinite(high) and np.isfinite(low) and high >= low and close > 0):
            continue

        candidates = (
            ("15M", "BUY-SIDE", _safe_num(row.get("15M Buy-side Liquidity"), np.nan), high),
            ("15M", "SELL-SIDE", _safe_num(row.get("15M Sell-side Liquidity"), np.nan), low),
            ("1H", "BUY-SIDE", _safe_num(row.get("1H Buy-side Liquidity"), np.nan), high),
            ("1H", "SELL-SIDE", _safe_num(row.get("1H Sell-side Liquidity"), np.nan), low),
        )
        for source_tf, side, level, extreme in candidates:
            if not np.isfinite(level) or level <= 0:
                continue
            if not (low <= level <= high):
                continue
            event_time = stamp.isoformat(timespec="seconds")
            event_key = f"{symbol}|{side}|{source_tf}|5M|{event_time}|{level:.8f}"
            rows.append((event_key, symbol, side, "5M", source_tf, float(level),
                         float(extreme), float(high), float(low), float(rvol),
                         event_time, now_text))
    if not rows:
        return 0
    with _memory_connect() as conn:
        before = conn.total_changes
        conn.executemany("""INSERT OR IGNORE INTO liquidity_touch_events
            (event_key,symbol,side,timeframe,source_timeframe,level,touch_price,candle_high,candle_low,rvol,
             signal_time_ist,captured_at_ist)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
        return conn.total_changes - before



def _refresh_live_liquidity_touches(max_symbols=100):
    """Poll Yahoo 1M OHLCV for the nearest saved liquidity levels, independently of full scan.

    This is a minute-bar touch monitor, not a tick feed. It intentionally limits the
    request universe to the nearest levels to reduce Yahoo throttling.
    """
    global _LIVE_LIQUIDITY_LAST_REFRESH_MONOTONIC
    if yf is None or not _is_market_hours():
        return {"checked": 0, "new_events": 0, "error": None, "skipped": True}
    with _LIVE_LIQUIDITY_REFRESH_LOCK:
        mono_now = time.monotonic()
        if mono_now - _LIVE_LIQUIDITY_LAST_REFRESH_MONOTONIC < 55:
            return {"checked": 0, "new_events": 0, "error": None, "skipped": True}
        _LIVE_LIQUIDITY_LAST_REFRESH_MONOTONIC = mono_now
    _ensure_patch_tables()
    try:
        with _memory_connect() as conn:
            watch = pd.read_sql_query("""SELECT symbol,buy_level,buy_dist_pct,sell_level,sell_dist_pct
                FROM liquidity_watch
                WHERE buy_level IS NOT NULL OR sell_level IS NOT NULL""", conn)
        if watch.empty:
            return {"checked": 0, "new_events": 0, "error": None, "message": "No saved liquidity levels; run the full scanner once."}
        watch = watch.copy()
        watch["_near"] = pd.concat([
            pd.to_numeric(watch.get("buy_dist_pct"), errors="coerce").abs(),
            pd.to_numeric(watch.get("sell_dist_pct"), errors="coerce").abs()
        ], axis=1).min(axis=1)
        watch = watch.sort_values("_near", na_position="last").head(int(max_symbols))
        ticker_to_row = {}
        for _, row in watch.iterrows():
            ticker = _to_yahoo_symbol(str(row.get("symbol", "")))
            if ticker:
                ticker_to_row[ticker] = row
        tickers = list(ticker_to_row)
        if not tickers:
            return {"checked": 0, "new_events": 0, "error": "No valid Yahoo tickers in liquidity watch."}

        detected_at = datetime.now(IST).isoformat(timespec="seconds")
        inserted = 0
        checked = 0
        for start in range(0, len(tickers), LIVE_YAHOO_BATCH_SIZE):
            batch = tuple(tickers[start:start + LIVE_YAHOO_BATCH_SIZE])
            # Isolate pending inserts per Yahoo batch; never leak rows across batches.
            rows = []
            if not _YF_LOCK.acquire(timeout=3):
                return {"checked": checked, "new_events": inserted, "error": None, "skipped": True}
            try:
                data = yf.download(
                    tickers=list(batch), period="1d", interval="1m",
                    auto_adjust=False, actions=False, progress=False,
                    threads=False, group_by="ticker", timeout=20,
                )
            finally:
                _YF_LOCK.release()
            if not isinstance(data, pd.DataFrame) or data.empty:
                continue
            for ticker in batch:
                frame = _extract_one_ticker(data, ticker)
                if frame is None or frame.empty or not {"High", "Low", "Close"}.issubset(frame.columns):
                    continue
                frame = frame.dropna(subset=["High", "Low", "Close"])
                if frame.empty:
                    continue
                idx = pd.to_datetime(frame.index, errors="coerce")
                if getattr(idx, "tz", None) is None:
                    idx = idx.tz_localize(IST)
                else:
                    idx = idx.tz_convert(IST)
                frame = frame.copy()
                frame["_time"] = idx
                frame = frame.sort_values("_time")
                # Inspect a rolling 15-minute window so a delayed poll can recover missed bars.
                now_ist = pd.Timestamp.now(tz=IST)
                recent = frame[frame["_time"] >= now_ist - pd.Timedelta(minutes=15)].copy()
                # Yahoo timestamps 1M bars at their opening minute. Ignore the
                # still-forming bar so a temporary intraminute wick is not logged
                # as a completed liquidity-touch event.
                recent = recent[(recent["_time"] + pd.Timedelta(minutes=1)) <=
                                (now_ist - pd.Timedelta(seconds=5))]
                if recent.empty:
                    continue
                # If several bars touched during a delayed poll, retain the latest
                # completed touch rather than reporting the oldest one in the window.
                recent = recent.sort_values("_time", ascending=False)
                checked += 1
                item = ticker_to_row[ticker]
                symbol = str(item.get("symbol", ticker))
                # Refresh the latest available completed 1M price and 1H-level distances.
                latest_bar = recent.iloc[0]
                latest_price = _safe_num(latest_bar.get("Close"), np.nan)
                buy_level_now = _safe_num(item.get("buy_level"), np.nan)
                sell_level_now = _safe_num(item.get("sell_level"), np.nan)
                buy_dist_now = abs((buy_level_now - latest_price) / latest_price * 100.0) if np.isfinite(buy_level_now) and np.isfinite(latest_price) and latest_price > 0 else None
                sell_dist_now = abs((latest_price - sell_level_now) / latest_price * 100.0) if np.isfinite(sell_level_now) and np.isfinite(latest_price) and latest_price > 0 else None
                if np.isfinite(latest_price) and latest_price > 0:
                    with _memory_connect() as conn:
                        conn.execute("""UPDATE liquidity_watch SET price=?,buy_dist_pct=?,sell_dist_pct=?,updated_at_ist=?
                            WHERE symbol=?""", (latest_price, buy_dist_now, sell_dist_now, detected_at, symbol))
                candidates = (
                    ("BUY-SIDE", _safe_num(item.get("buy_level"), np.nan), "High"),
                    ("SELL-SIDE", _safe_num(item.get("sell_level"), np.nan), "Low"),
                )
                for side, level, extreme_col in candidates:
                    if not np.isfinite(level) or level <= 0:
                        continue
                    # Cooldown is per stock + liquidity side, regardless of repeated minute bars.
                    with _memory_connect() as conn:
                        prior = conn.execute(
                            "SELECT MAX(captured_at_ist) FROM liquidity_touch_events WHERE symbol=? AND side=? AND timeframe='1M' AND source_timeframe='1H'",
                            (symbol, side),
                        ).fetchone()
                    prior_time = _as_ist_timestamp(prior[0]) if prior and prior[0] else None
                    for _, bar in recent.iterrows():
                        bar_time = pd.Timestamp(bar["_time"])
                        if (now_ist - bar_time).total_seconds() > 15 * 60:
                            continue
                        high = _safe_num(bar.get("High"), np.nan)
                        low = _safe_num(bar.get("Low"), np.nan)
                        close = _safe_num(bar.get("Close"), np.nan)
                        if not (np.isfinite(high) and np.isfinite(low) and np.isfinite(close) and high >= low and close > 0):
                            continue
                        if not (low <= level <= high):
                            continue
                        if prior_time is not None and (now_ist - prior_time).total_seconds() < 15 * 60:
                            break
                        event_time = bar_time.isoformat(timespec="seconds")
                        extreme = _safe_num(bar.get(extreme_col), np.nan)
                        event_key = f"{symbol}|{side}|1M|{event_time}|{level:.8f}"
                        rows.append((event_key, symbol, side, "1M", float(level), float(extreme),
                                     float(high), float(low), None, event_time, detected_at))
                        # One event per symbol/side in this polling pass; avoid minute-by-minute spam.
                        break
            if rows:
                with _memory_connect() as conn:
                    before = conn.total_changes
                    conn.executemany("""INSERT OR IGNORE INTO liquidity_touch_events
                        (event_key,symbol,side,timeframe,source_timeframe,level,touch_price,candle_high,candle_low,rvol,
                         signal_time_ist,captured_at_ist) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [(*r[:4], "1H", *r[4:]) for r in rows])
                    inserted += conn.total_changes - before
        return {"checked": checked, "new_events": inserted, "error": None, "symbols": len(tickers)}
    except Exception as exc:
        return {"checked": 0, "new_events": 0, "error": str(exc)[:240]}


def _render_live_liquidity_touch_monitor(refresh_result=None):
    """Display 1M liquidity touches with separate candle and detection timestamps."""
    st.markdown("#### ⚡ LIVE 1M TOUCH MONITOR — 1H LIQUIDITY LEVELS")
    if refresh_result and refresh_result.get("error"):
        st.warning(f"Yahoo 1M liquidity monitor: {refresh_result['error']}")
    if refresh_result and refresh_result.get("message"):
        st.info(refresh_result["message"])
    today = _today_text()
    board = _load_today_table("""SELECT symbol,side,timeframe,source_timeframe,level,touch_price,rvol,
        signal_time_ist,captured_at_ist FROM liquidity_touch_events
        WHERE substr(signal_time_ist,1,10)=? AND source_timeframe='1H' ORDER BY captured_at_ist DESC LIMIT 500""", (today,))
    if board.empty:
        st.caption("ఇంకా తాజా 1M BUY-side / SELL-side liquidity touch నమోదు కాలేదు. ముందుగా Full Scanner ద్వారా liquidity levels save చేయండి.")
        return
    board = board.copy()
    board["Candle Time (IST)"] = pd.to_datetime(board["signal_time_ist"], errors="coerce", utc=True).dt.tz_convert(IST).dt.strftime("%H:%M:%S")
    board["Detected Time (IST)"] = pd.to_datetime(board["captured_at_ist"], errors="coerce", utc=True).dt.tz_convert(IST).dt.strftime("%H:%M:%S")
    board["Level"] = pd.to_numeric(board["level"], errors="coerce").round(2)
    board["Touch Price"] = pd.to_numeric(board["touch_price"], errors="coerce").round(2)
    board = board.rename(columns={"symbol":"Stock", "side":"Liquidity Side", "timeframe":"Touch TF",
                                  "source_timeframe":"Level TF"})
    st.dataframe(board[["Detected Time (IST)","Candle Time (IST)","Stock","Liquidity Side","Touch TF",
                        "Level TF","Level","Touch Price"]].head(150), hide_index=True, **_stretch())
    st.caption("Level source = 1H chart swing liquidity. Touch TF = 1M Yahoo candle. Detected Time = app poll చేసిన సమయం; Candle Time = Yahoo 1-minute bar timestamp. ఇది tick-exact alert కాదు.")

def _capture_all_dashboard_events(result, reference_time=None):
    """Capture one scan batch; stale whole-scan captures are skipped.

    The worker captures every healthy batch immediately with its own saved_at
    timestamp, so a long full-NSE scan does not wait for the final batch.
    """
    ref = _as_ist_timestamp(reference_time) or pd.Timestamp.now(tz=IST)
    age_seconds = (pd.Timestamp.now(tz=IST) - ref).total_seconds()
    if age_seconds > 20 * 60:
        return {"skipped": "scan older than 20 min"}
    _ensure_patch_tables()
    if isinstance(result, pd.DataFrame) and "Data Quality" in result.columns:
        result = result[result["Data Quality"].astype(str).str.strip().str.upper() == "PASS"].copy()
    counts = {}
    for name, fn in (("signals", _capture_signal_events),
                     ("liquidity_sweeps", _capture_liquidity_sweep_events),
                     ("pine_15m_liquidity", _capture_pine_15m_liquidity_events),
                     ("big_volume", _capture_volume_expansion_events),
                     ("big_move", _capture_big_move_events),
                     ("liquidity_watch", _capture_liquidity_watch),
                     ("liquidity_touch", _capture_liquidity_touch_events),
                     ("liq_bigmove", _capture_liq_bigmove_events)):
        try:
            counts[name] = fn(result, reference_time=reference_time)
        except Exception as exc:
            counts[name] = f"error: {str(exc)[:80]}"
    try:
        _prune_event_ledgers()
        cut = (pd.Timestamp.now(tz=IST) - pd.Timedelta(days=14)).isoformat(timespec="seconds")
        with _memory_connect() as conn:
            conn.execute("DELETE FROM big_move_events WHERE last_seen_ist<?", (cut,))
    except Exception:
        pass
    return counts


# ---------------------------------------------------------------------
# DASHBOARD BOARDS (replace the two old panel calls with this)
# ---------------------------------------------------------------------
def _hhmmss(series):
    return pd.to_datetime(series, errors="coerce", utc=True).dt.tz_convert(IST).dt.strftime("%H:%M:%S")


def _load_today_table(sql, params=()):
    try:
        with _memory_connect() as conn:
            return pd.read_sql_query(sql, conn, params=params)
    except Exception:
        return pd.DataFrame()


def _render_live_stock_boards():
    """Render all scan-time events in one persistent, timestamped live signal box."""
    _ensure_patch_tables()
    today = _today_text()

    # Each source keeps its original event timestamp; do not replace candle time
    # with the later dashboard refresh time.
    frames = []

    sig = _load_today_table("""SELECT symbol,signal_type,direction,signal_price,
        signal_time_ist FROM signal_events
        WHERE substr(signal_time_ist,1,10)=? ORDER BY signal_time_ist DESC LIMIT 3000""", (today,))
    if not sig.empty:
        for _, r in sig.iterrows():
            frames.append({
                "Time (IST)": r.get("signal_time_ist"), "Stock": r.get("symbol"),
                "Signal": r.get("signal_type"), "Direction / Bias": r.get("direction"),
                "Timeframe": "Signal", "LTP / Level": r.get("signal_price"),
                "Score / RVOL": None, "Details": "Captured signal event"
            })

    liq = _load_today_table("""SELECT symbol,timeframe,event_type,level,direction,rvol,
        signal_time_ist FROM liquidity_sweep_events
        WHERE substr(signal_time_ist,1,10)=? AND (
            event_type IN ('SWEEP UP','SWEEP DOWN') OR id IN (
                SELECT MAX(id) FROM liquidity_sweep_events
                WHERE event_type IN ('BUY LIQUIDITY','SELL LIQUIDITY')
                  AND substr(signal_time_ist,1,10)=?
                GROUP BY symbol,timeframe,event_type))
        ORDER BY signal_time_ist DESC LIMIT 5000""", (today, today))
    if not liq.empty:
        for _, r in liq.iterrows():
            frames.append({
                "Time (IST)": r.get("signal_time_ist"), "Stock": r.get("symbol"),
                "Signal": {"BUY LIQUIDITY": "BUY-SIDE LIQUIDITY", "SELL LIQUIDITY": "SELL-SIDE LIQUIDITY"}.get(
                    str(r.get("event_type")), r.get("event_type")),
                "Direction / Bias": {"BUY LIQUIDITY": "LEVEL ABOVE PRICE", "SELL LIQUIDITY": "LEVEL BELOW PRICE"}.get(
                    str(r.get("event_type")), r.get("direction")),
                "Timeframe": r.get("timeframe"), "LTP / Level": r.get("level"),
                "Score / RVOL": r.get("rvol"), "Details": "Liquidity pivot / confirmed sweep"
            })

    touches = _load_today_table("""SELECT symbol,side,timeframe,source_timeframe,level,touch_price,candle_high,
        candle_low,rvol,signal_time_ist FROM liquidity_touch_events
        WHERE substr(signal_time_ist,1,10)=? ORDER BY signal_time_ist DESC LIMIT 3000""", (today,))
    if not touches.empty:
        for _, r in touches.iterrows():
            side = str(r.get("side") or "").upper()
            frames.append({
                "Time (IST)": r.get("signal_time_ist"), "Stock": r.get("symbol"),
                "Signal": f"{side} LIQUIDITY TOUCH",
                "Direction / Bias": "LEVEL TOUCHED — WAIT FOR BREAKOUT / REJECTION",
                "Timeframe": r.get("timeframe"),
                "LTP / Level": r.get("level"),
                "Score / RVOL": r.get("rvol"),
                "Details": f"{r.get('source_timeframe')} level; touch price { _safe_num(r.get('touch_price')):.2f} | "
                           f"{r.get('timeframe')} bar range "
                           f"{_safe_num(r.get('candle_low')):.2f}–{_safe_num(r.get('candle_high')):.2f}"
            })

    vol = _load_today_table("""SELECT symbol,timeframe,direction,candle_volume,average_volume,
        rvol,last_price,signal_time_ist FROM volume_expansion_events
        WHERE substr(signal_time_ist,1,10)=? ORDER BY signal_time_ist DESC LIMIT 3000""", (today,))
    if not vol.empty:
        for _, r in vol.iterrows():
            side = str(r.get("direction") or "").upper()
            frames.append({
                "Time (IST)": r.get("signal_time_ist"), "Stock": r.get("symbol"),
                "Signal": "BIG VOLUME " + side, "Direction / Bias": side,
                "Timeframe": r.get("timeframe"), "LTP / Level": r.get("last_price"),
                "Score / RVOL": r.get("rvol"),
                "Details": f"Volume { _safe_num(r.get('candle_volume')):,.0f} vs 20-bar avg { _safe_num(r.get('average_volume')):,.0f}"
            })

    big = _load_today_table("""SELECT symbol,status,direction,score,price,rvol,source,
        first_seen_ist,last_seen_ist,reason FROM big_move_events
        WHERE substr(first_seen_ist,1,10)=? ORDER BY first_seen_ist DESC LIMIT 3000""", (today,))
    if not big.empty:
        for _, r in big.iterrows():
            frames.append({
                "Time (IST)": r.get("first_seen_ist"), "Stock": r.get("symbol"),
                "Signal": "BIG MOVEMENT — " + str(r.get("status") or ""),
                "Direction / Bias": r.get("direction"), "Timeframe": str(r.get("source") or ""),
                "LTP / Level": r.get("price"), "Score / RVOL": r.get("score"),
                "Details": str(r.get("reason") or "")[:240]
            })

    # Near-liquidity states are stored separately from confirmed sweeps.
    # Include them here too; otherwise the cache is populated but invisible.
    watch = _load_today_table("""SELECT symbol,price,buy_level,buy_dist_pct,sell_level,
        sell_dist_pct,state,bias,sweep_tf,sweep_time_ist,rvol,updated_at_ist
        FROM liquidity_watch WHERE substr(updated_at_ist,1,10)=?
        ORDER BY updated_at_ist DESC LIMIT 3000""", (today,))
    if not watch.empty:
        for _, r in watch.iterrows():
            _st = str(r.get("state", "")).upper()
            level = r.get("buy_level") if ("BUY" in _st or _st == "SWEEP UP") else r.get("sell_level")
            frames.append({
                "Time (IST)": r.get("sweep_time_ist") or r.get("updated_at_ist"),
                "Stock": r.get("symbol"),
                "Signal": str(r.get("state") or "LIQUIDITY WATCH"),
                "Direction / Bias": r.get("bias"),
                "Timeframe": r.get("sweep_tf") or "15M LEVEL",
                "LTP / Level": level if pd.notna(level) else r.get("price"),
                "Score / RVOL": r.get("rvol"),
                "Details": (
                    f"BUY-side { _safe_num(r.get('buy_level'), 0):.2f} "
                    f"({ _safe_num(r.get('buy_dist_pct'), 0):.2f}%) | "
                    f"SELL-side { _safe_num(r.get('sell_level'), 0):.2f} "
                    f"({ _safe_num(r.get('sell_dist_pct'), 0):.2f}%)"
                )
            })

    st.subheader("📡 ONE-BOX LIVE SIGNAL FEED — ALL STOCK EVENTS")
    st.caption(
        "Scanner run చేసినప్పుడు capture అయిన BIG MOVEMENT, BIG VOLUME, BUY/SELL LIQUIDITY, "
        "SWEEP UP/DOWN మరియు BUY/SELL signals అన్నీ ఒకే పట్టికలో. సమయం event/candle time ప్రకారం IST."
    )

    if not frames:
        st.info("ఈ రోజు ఇంకా signal / liquidity events save కాలేదు. Scanner full scan పూర్తయ్యాక ఇక్కడ కనిపిస్తాయి.")
        feed = pd.DataFrame(columns=["Time (IST)", "Stock", "Signal", "Direction / Bias", "Timeframe",
                                    "LTP / Level", "Score / RVOL", "Details"])
    else:
        feed = pd.DataFrame(frames)
        _iso = lambda v: (lambda t: t.isoformat() if t is not None else None)(_as_ist_timestamp(v))
        parsed = pd.to_datetime(feed["Time (IST)"].map(_iso), errors="coerce", utc=True)
        feed["_sort_time"] = parsed
        feed["Time (IST)"] = parsed.dt.tz_convert(IST).dt.strftime("%H:%M:%S")
        feed["LTP / Level"] = pd.to_numeric(feed["LTP / Level"], errors="coerce").round(2)
        feed["Score / RVOL"] = pd.to_numeric(feed["Score / RVOL"], errors="coerce").round(2)
        feed = feed.sort_values("_sort_time", ascending=False).drop(columns=["_sort_time"])
        feed = feed[["Time (IST)", "Stock", "Signal", "Direction / Bias", "Timeframe",
                     "LTP / Level", "Score / RVOL", "Details"]]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Total Events Today", len(feed))
        c2.metric("Big Movement", int(feed["Signal"].astype(str).str.contains("BIG MOVEMENT", case=False).sum()))
        c3.metric("Liquidity / Sweeps", int(feed["Signal"].astype(str).str.contains("LIQUIDITY|SWEEP", case=False, regex=True).sum()))
        c4.metric("Buy / Sell Signals", int(feed["Signal"].astype(str).str.upper().str.contains(
            r"^(?:BUY|SELL|PRE-BIG BUY|PRE-BIG SELL)(?![- ]*(?:SIDE|LIQUIDITY))", regex=True).sum()))
        st.dataframe(feed.head(1000), hide_index=True, height=520, **_stretch())

    # Dedicated alert board: completed 5M touches of saved 15M / 1H liquidity levels.
    st.markdown("#### 🎯 LIVE BUY / SELL LIQUIDITY LEVEL TOUCH ALERTS")
    touch_board = _load_today_table(
        """SELECT symbol,side,timeframe,source_timeframe,level,touch_price,rvol,signal_time_ist
           FROM liquidity_touch_events
           WHERE substr(signal_time_ist,1,10)=?
           ORDER BY signal_time_ist DESC LIMIT 1000""",
        (today,),
    )
    if touch_board.empty:
        st.info("ఇంకా completed 5M candleలో 15M / 1H BUY-side లేదా SELL-side liquidity level touch కాలేదు. Fresh scan తర్వాత కనిపిస్తుంది.")
    else:
        touch_board = touch_board.copy()
        touch_board["Touch Time (IST)"] = _hhmmss(touch_board["signal_time_ist"])
        touch_board["Liquidity Level"] = pd.to_numeric(touch_board["level"], errors="coerce").round(2)
        touch_board["Touch Price"] = pd.to_numeric(touch_board["touch_price"], errors="coerce").round(2)
        touch_board["RVOL"] = pd.to_numeric(touch_board["rvol"], errors="coerce").round(2)
        touch_board = touch_board.rename(columns={
            "symbol": "Stock", "side": "Liquidity Side", "timeframe": "Touch TF"
        })
        touch_board = touch_board.rename(columns={"source_timeframe": "Level TF"})
        touch_cols = ["Touch Time (IST)", "Stock", "Liquidity Side", "Touch TF",
                      "Level TF", "Liquidity Level", "Touch Price", "RVOL"]
        tm1, tm2, tm3 = st.columns(3)
        tm1.metric("Stocks touched", int(touch_board["Stock"].nunique()))
        tm2.metric("BUY-side touches", int(touch_board["Liquidity Side"].eq("BUY-SIDE").sum()))
        tm3.metric("SELL-side touches", int(touch_board["Liquidity Side"].eq("SELL-SIDE").sum()))
        st.dataframe(touch_board[touch_cols].head(200), hide_index=True, **_stretch())
    st.caption("ఈ పట్టిక completed 5M touches: Level TF = 15M లేదా 1H; Touch TF = 5M. Touch ఒక్కటే entry confirmation కాదు. BUY/SELL entry కోసం పైన 1H→5M Confirmation = CONFIRMED కావాలి.")

    # Dedicated, easy-to-read high-volume stock board (today's fresh completed candles).
    st.markdown("#### 🔊 HIGH VOLUME STOCKS — BUY VOLUME / SELL VOLUME")
    volume_board = _load_today_table(
        """SELECT symbol,timeframe,direction,candle_volume,average_volume,rvol,last_price,
                  signal_time_ist
           FROM volume_expansion_events
           WHERE substr(signal_time_ist,1,10)=?
           ORDER BY signal_time_ist DESC LIMIT 5000""",
        (today,),
    )
    if volume_board.empty:
        st.info("High-volume stocks కనిపించడానికి కనీసం ఒక fresh full scan అవసరం.")
    else:
        volume_board = volume_board.copy()
        volume_board["RVOL"] = pd.to_numeric(volume_board["rvol"], errors="coerce")
        volume_board["Candle Volume"] = pd.to_numeric(volume_board["candle_volume"], errors="coerce")
        volume_board["20-Candle Avg Volume"] = pd.to_numeric(volume_board["average_volume"], errors="coerce")
        volume_board["LTP"] = pd.to_numeric(volume_board["last_price"], errors="coerce")
        volume_board["Signal Time (IST)"] = _hhmmss(volume_board["signal_time_ist"])
        volume_board["Volume Strength"] = np.select(
            [volume_board["RVOL"] >= 3.0, volume_board["RVOL"] >= 2.0],
            ["EXTREME ≥3x", "STRONG ≥2x"], default="STRONG ≥2x"
        )
        volume_board = volume_board.sort_values(["RVOL", "signal_time_ist"], ascending=[False, False])
        volume_cols = ["symbol", "timeframe", "direction", "LTP", "Candle Volume",
                       "20-Candle Avg Volume", "RVOL", "Volume Strength", "Signal Time (IST)"]
        buy_vol = volume_board[volume_board["direction"].astype(str).str.upper().eq("BUY")]
        sell_vol = volume_board[volume_board["direction"].astype(str).str.upper().eq("SELL")]
        vm1, vm2, vm3 = st.columns(3)
        vm1.metric("High-volume stocks", int(volume_board["symbol"].nunique()))
        vm2.metric("BUY-volume rows", len(buy_vol))
        vm3.metric("SELL-volume rows", len(sell_vol))
        vb1, vb2 = st.columns(2)
        with vb1:
            st.markdown("**🟢 BUY-side candle volume**")
            if buy_vol.empty:
                st.caption("No fresh BUY-volume rows.")
            else:
                st.dataframe(buy_vol[volume_cols].head(100), hide_index=True, **_stretch())
        with vb2:
            st.markdown("**🔴 SELL-side candle volume**")
            if sell_vol.empty:
                st.caption("No fresh SELL-volume rows.")
            else:
                st.dataframe(sell_vol[volume_cols].head(100), hide_index=True, **_stretch())
        st.caption("RVOL = current completed candle volume ÷ previous 20 completed candles' average volume. This is abnormal activity, not confirmed net buying/selling.")

    # Dedicated early-movement / breakout board: keep WATCH separate from confirmed entries.
    st.markdown("#### 🚀 BIG BUY / BIG SELL WATCH + BREAKOUT WATCH")
    big_watch = _load_today_table(
        """SELECT symbol,status,direction,score,price,range_high,range_low,rvol,source,
                  first_seen_ist,last_seen_ist,reason
           FROM big_move_events WHERE substr(first_seen_ist,1,10)=?
           ORDER BY score DESC,last_seen_ist DESC LIMIT 2000""",
        (today,),
    )
    if big_watch.empty:
        st.info("ఇంకా తాజా BIG BUY/SELL WATCH లేదా BREAKOUT WATCH events లేవు. Scan పూర్తయ్యాక మళ్లీ చూడండి.")
    else:
        big_watch = big_watch.copy()
        big_watch["Signal Time (IST)"] = _hhmmss(big_watch["first_seen_ist"])
        big_watch["Last Seen (IST)"] = _hhmmss(big_watch["last_seen_ist"])
        big_watch = big_watch.rename(columns={
            "symbol": "Stock", "status": "Watch / Breakout Status",
            "direction": "Direction", "score": "Score", "price": "LTP",
            "range_high": "Range High", "range_low": "Range Low",
            "rvol": "RVOL", "source": "Source", "reason": "Reason",
        })
        big_cols = ["Stock", "Watch / Breakout Status", "Direction", "Score", "LTP",
                    "Range High", "Range Low", "RVOL", "Source", "Signal Time (IST)",
                    "Last Seen (IST)", "Reason"]
        st.dataframe(big_watch[big_cols].head(300), hide_index=True, **_stretch())
        st.caption("WATCH = early setup only; BREAKOUT CONFIRMED / BUY CONFIRMED / SELL CONFIRMED remain separate states. Score is a screening score, not a probability.")

    # Standalone liquidity board: show both nearby levels and confirmed sweep bias.
    st.markdown("#### 💧 ALL STOCKS — 1H LIQUIDITY AREA NEAR CURRENT PRICE")
    liquidity_board = _load_today_table(
        """SELECT symbol,price,buy_level,buy_dist_pct,sell_level,sell_dist_pct,
                  state,bias,sweep_tf,sweep_time_ist,rvol,updated_at_ist,
                  buy_level_time_ist,sell_level_time_ist
           FROM liquidity_watch WHERE substr(updated_at_ist,1,10)=?
           ORDER BY updated_at_ist DESC LIMIT 1000""",
        (today,),
    )
    if liquidity_board.empty:
        st.info("ఇంకా తాజా scan నుంచి BUY-side / SELL-side liquidity levels రాలేదు. Scanner full scan పూర్తయ్యాక మళ్లీ చూడండి.")
    else:
        liquidity_board = liquidity_board.copy()
        liquidity_board["BUY Liquidity"] = pd.to_numeric(liquidity_board["buy_level"], errors="coerce")
        liquidity_board["BUY Dist %"] = pd.to_numeric(liquidity_board["buy_dist_pct"], errors="coerce")
        liquidity_board["SELL Liquidity"] = pd.to_numeric(liquidity_board["sell_level"], errors="coerce")
        liquidity_board["SELL Dist %"] = pd.to_numeric(liquidity_board["sell_dist_pct"], errors="coerce")
        liquidity_board["LTP"] = pd.to_numeric(liquidity_board["price"], errors="coerce")
        liquidity_board["RVOL"] = pd.to_numeric(liquidity_board["rvol"], errors="coerce")
        def _display_level_time(value):
            stamp = _as_ist_timestamp(value)
            return stamp.strftime("%Y-%m-%d %H:%M") if stamp is not None else "—"
        liquidity_board["BUY Level Time (IST)"] = liquidity_board["buy_level_time_ist"].map(_display_level_time)
        liquidity_board["SELL Level Time (IST)"] = liquidity_board["sell_level_time_ist"].map(_display_level_time)
        liquidity_board["Updated (IST)"] = _hhmmss(liquidity_board["updated_at_ist"])
        # Rank by the nearest of the two 1H levels, then keep only the configured proximity band.
        liquidity_board["Nearest 1H Distance %"] = liquidity_board[["BUY Dist %", "SELL Dist %"]].abs().min(axis=1, skipna=True)
        buy_d_abs = liquidity_board["BUY Dist %"].abs()
        sell_d_abs = liquidity_board["SELL Dist %"].abs()
        liquidity_board["Nearest 1H Side"] = np.where(
            sell_d_abs.isna() | (buy_d_abs.notna() & (buy_d_abs <= sell_d_abs)), "BUY-SIDE", "SELL-SIDE")
        near_mask = liquidity_board["Nearest 1H Distance %"].le(LIQ_NEAR_PCT)
        liquidity_board = liquidity_board.loc[near_mask].copy()
        liquidity_board = liquidity_board.sort_values(["Nearest 1H Distance %", "updated_at_ist"], ascending=[True, False], na_position="last")
        liq_cols = ["symbol", "LTP", "Nearest 1H Side", "Nearest 1H Distance %",
                    "BUY Liquidity", "BUY Dist %", "BUY Level Time (IST)",
                    "SELL Liquidity", "SELL Dist %", "SELL Level Time (IST)",
                    "state", "bias", "sweep_tf", "RVOL", "Updated (IST)"]
        st.dataframe(liquidity_board[liq_cols].head(300), hide_index=True, **_stretch())
        st.caption(f"ఈ ప్రత్యేక List: All scanned stocksలో 1H Chart Swing High/Low Liquidity Levels నుంచి ప్రస్తుత ధర ±{LIQ_NEAR_PCT:.2f}% లోపు ఉన్నవి మాత్రమే. Full scan అన్ని stocks ధరలను refresh చేస్తుంది; Live 1M polling Yahoo పరిమితుల కోసం nearest 100 stocks‌ను మాత్రమే update చేస్తుంది. BUY-side = 1H swing highs; SELL-side = 1H swing lows. Near Level అనేది entry signal కాదు; 15M direction + 5M candle confirmation తర్వాత మాత్రమే trade setup పరిశీలించాలి.")

    st.download_button(
        "Download today's complete signal feed (CSV)",
        feed.to_csv(index=False).encode("utf-8"),
        f"v18_live_signal_feed_{today}.csv",
        "text/csv",
        key="v18_one_box_signal_feed_csv",
    )
    st.caption(
        "BUY LIQUIDITY = buy-side liquidity level; SELL LIQUIDITY = sell-side liquidity level. "
        "SWEEP UP = buy-side liquidity taken (often sell-side rejection context); "
        "SWEEP DOWN = sell-side liquidity taken (often buy-side rejection context). "
        "These are scanner detections, not guaranteed trade entries."
    )



def _primary_direction_confirmation(row):
    """Primary 5M trigger + 15M confirmation; never overrides Final Signal."""
    d5 = str(row.get("5M", "WAIT") or "WAIT").strip().upper()
    d15 = str(row.get("15M", "WAIT") or "WAIT").strip().upper()
    if d5 == "BUY" and d15 == "BUY":
        return "UP CONFIRMED"
    if d5 == "SELL" and d15 == "SELL":
        return "DOWN CONFIRMED"
    if d5 in ("BUY", "SELL") and d15 in ("BUY", "SELL"):
        return "CONFLICT"
    if d5 == "BUY":
        return "EARLY UP"
    if d5 == "SELL":
        return "EARLY DOWN"
    return "WAIT"


# ================= STRATEGY SHORTLIST (additive; no signal-engine mutation) =================
def _render_strategy_shortlist(result):
    """Rank only rows already produced by V18. Screening score is not probability."""
    st.markdown("### 🎯 STRATEGY SHORTLIST — PAPER-TRADE FILTER")
    st.caption("Existing result rows are read-only here. No scanner signal or order is changed/created.")
    c1, c2, c3 = st.columns(3)
    min_rvol = c1.slider("Minimum completed 5M RVOL", 1.0, 5.0, 2.0, 0.5, key="strategy_shortlist_rvol_v1")
    max_age = c2.slider("Maximum sweep signal age (minutes)", 5, 60, 15, 5, key="strategy_shortlist_age_v1")
    min_turnover = c3.number_input("Minimum 5M turnover (₹ Cr; 0 = no filter)", min_value=0.0, value=0.0, step=1.0, key="strategy_shortlist_turnover_v1")

    if not isinstance(result, pd.DataFrame) or result.empty:
        st.info("Scanner result rows లేవు.")
        return
    df = result.copy()

    def col_num(names, default=np.nan):
        for n in names:
            if n in df.columns:
                return pd.to_numeric(df[n], errors="coerce")
        return pd.Series(default, index=df.index, dtype=float)

    def col_text(names, default=""):
        for n in names:
            if n in df.columns:
                return df[n].fillna(default).astype(str).str.strip()
        return pd.Series(default, index=df.index, dtype=str)

    quality = col_text(["Data Quality"], "FAIL").str.upper()
    early = col_text(["1H→5M Early Signal"], "WAIT").str.upper()
    confirm = col_text(["1H→5M Confirmation"], "NOT CONFIRMED").str.upper()
    sig = col_text(["1H→5M Signal"], "WAIT").str.upper()

    # Direction is determined by the signal prefix, not any BUY/SELL substring.
    direction = np.where(
        early.str.startswith("EARLY BUY"), "BUY",
        np.where(early.str.startswith("EARLY SELL"), "SELL", "")
    )
    d = pd.Series(direction, index=df.index, dtype=str)

    stamp_col = next((c for c in [
        "1H→5M Early Signal Time (IST)",
        "1H→5M Sweep Candle Time (IST)",
        "Signal Time (IST)",
    ] if c in df.columns), None)
    if stamp_col:
        parsed = df[stamp_col].map(_as_ist_timestamp)
        iso = parsed.map(lambda t: t.isoformat() if t is not None else None)
        stamps = pd.to_datetime(iso, errors="coerce", utc=True).dt.tz_convert(IST)
    else:
        stamps = pd.Series(pd.NaT, index=df.index, dtype=f"datetime64[ns, {IST}]")

    now = pd.Timestamp.now(tz=IST)
    age = (now - stamps).dt.total_seconds() / 60.0
    signal_hhmm = stamps.dt.strftime("%H:%M").fillna("")
    signal_time_ok = signal_hhmm.ge("09:30") & signal_hhmm.le("15:00")

    price = col_num(["Last Price", "LTP", "Price"])
    rvol = col_num(["5M RVOL", "5M RVOL SMA20", "RVOL"])
    turnover = col_num(["5M Turnover Cr", "Session Turnover Cr"], 0.0)
    regime = col_text(["Market Regime"], "NO DATA").str.upper()
    trend = col_text(["1H Common Trend", "1H Trend"], "NO DATA").str.upper()
    score = col_num(["Best Stock Score"], 0.0).fillna(0).clip(0, 100)
    eqh = col_text(["1H Equal High Liquidity", "Equal High Liquidity"], "NO").str.upper()
    eql = col_text(["1H Equal Low Liquidity", "Equal Low Liquidity"], "NO").str.upper()

    trend_ok = ((d.eq("BUY") & trend.str.contains("BULL", regex=False))
                | (d.eq("SELL") & trend.str.contains("BEAR", regex=False)))
    # Relevant swept-side equal liquidity: BUY setup uses equal lows; SELL uses equal highs.
    eq_relevant = (d.eq("BUY") & eql.eq("YES")) | (d.eq("SELL") & eqh.eq("YES"))
    final_signal = col_text(["Final Signal"], "WAIT").str.upper()
    common_gate = col_text(["Common Gate Status"], "FAIL").str.upper()
    confirmed = (
        confirm.eq("CONFIRMED")
        & sig.isin(["BUY", "SELL"])
        & sig.eq(d)
        & final_signal.eq(d)
        & common_gate.eq("PASS")
    )

    mask = (
        quality.eq("PASS") & d.isin(["BUY", "SELL"]) & stamps.notna()
        & age.ge(-2) & age.le(max_age) & signal_time_ok
        & price.gt(100) & rvol.ge(min_rvol) & trend_ok
        & ~regime.str.contains("HIGH VOLATILITY|SIDEWAYS", regex=True)
        & turnover.fillna(0).ge(min_turnover)
    )
    out = df.loc[mask].copy()
    if out.empty:
        st.warning("ఈ కఠిన filters ప్రకారం shortlist లేదు. ఇది సాధారణం; filter pass కాకపోతే trade force చేయవద్దు.")
        return

    ix = out.index
    # Raw components max to 115; normalized to a bounded screening score /100.
    raw = (
        40.0 + eq_relevant.loc[ix].astype(float) * 20.0
        + ((rvol.loc[ix].clip(2, 5) - 2) / 3 * 20).fillna(0)
        + ((max_age - age.loc[ix]).clip(0, max_age) / max_age * 10).fillna(0)
        + score.loc[ix] / 10.0
        + confirmed.loc[ix].astype(float) * 15.0
    )
    out["Shortlist Direction"] = d.loc[ix]
    out["Setup Status"] = np.where(
        confirmed.loc[ix], "CONFIRMED — ENTRY READY (PAPER ONLY)",
        "SWEPT — WAIT 5M CONFIRM"
    )
    out["Signal Age (min)"] = age.loc[ix].round(1)
    out["Shortlist Score /100"] = (raw / 115.0 * 100.0).clip(0, 100).round(1)
    out["Trend Alignment"] = trend.loc[ix]
    out["RVOL Used"] = rvol.loc[ix].round(2)
    out["Turnover Cr"] = turnover.loc[ix]
    # Stable business priority: confirmed entries first, then swept/waiting setups.
    out["_Setup Priority"] = out["Setup Status"].map({
        "CONFIRMED — ENTRY READY (PAPER ONLY)": 0,
        "SWEPT — WAIT 5M CONFIRM": 1,
    }).fillna(9).astype(int)
    out = out.sort_values(["_Setup Priority", "Shortlist Score /100"],
                          ascending=[True, False]).head(15).drop(columns=["_Setup Priority"])

    preferred = [
        "Symbol", "Shortlist Direction", "Setup Status", "Shortlist Score /100", "Signal Age (min)",
        "Last Price", "5M RVOL", "5M Turnover Cr", "1H Common Trend", "1H→5M Early Signal",
        "1H→5M Early Signal Time (IST)", "1H→5M Confirmation", "1H→5M Confirm Candle Time (IST)",
        "Best Stock Score", "Best Stock Reason", "Stop Loss", "Target 1",
    ]
    cols = [c for c in preferred if c in out.columns]
    st.dataframe(out[cols], hide_index=True, **_stretch())
    st.caption(
        "Shortlist Score /100 is a normalized screening rank—not win probability. "
        "ENTRY READY means V18 confirmation fields agree; independently validate spread, liquidity, "
        "risk and SL before any paper order. This widget does not place trades."
    )



# =====================================================================
# GANN 90/180 REJECTION GALLERY — additive chart-only report
# Uses saved Yahoo OHLCV candles. Signals are heuristic and informational.
# =====================================================================
def _gann_rejection_scan(frame_15m, symbol=""):
    """Detect a completed-candle rejection near the auto/overridden Gann 90/180 levels."""
    out = {"Gann Rejection": "NONE", "Gann Rejection Level": np.nan,
           "Gann Rejection Price": np.nan, "Gann Rejection Reason": "Insufficient candles"}
    req = {"Time", "Open", "High", "Low", "Close", "Volume"}
    if not isinstance(frame_15m, pd.DataFrame) or not req.issubset(frame_15m.columns):
        return out
    d = frame_15m.sort_values("Time").dropna(subset=["Open", "High", "Low", "Close"]).tail(120).reset_index(drop=True)
    if len(d) < 40:
        return out
    base = _safe_num(GANN_BASE_OVERRIDE.get(str(symbol).upper()), np.nan)
    base_note = "manual base"
    if not np.isfinite(base) or base <= 0:
        base = float(pd.to_numeric(d["Low"], errors="coerce").tail(100).min())
        base_note = "auto 100-candle low (approximation)"
    levels = _gann_levels(base, steps_below=2, steps_above=3)
    if not levels:
        return out
    c = d.iloc[-1]
    op, hi, lo, cl = [float(c[x]) for x in ("Open", "High", "Low", "Close")]
    vol = float(c["Volume"]) if pd.notna(c["Volume"]) else 0.0
    vavg = pd.to_numeric(d["Volume"], errors="coerce").tail(20).mean()
    rvol = vol / vavg if pd.notna(vavg) and vavg > 0 else np.nan
    body = abs(cl-op)
    lower_wick = min(op, cl)-lo
    upper_wick = hi-max(op, cl)
    price = cl
    # Choose the nearest valid 90° and 180° level within a 0.35% touch zone.
    candidates=[]
    for label, level in levels:
        deg = label.split("deg")[0]
        if deg not in ("90", "180") or level <= 0:
            continue
        if lo <= level * 1.0035 and hi >= level * 0.9965:
            candidates.append((abs(price-level)/price, deg, float(level)))
    if not candidates:
        out.update({"Gann Rejection Reason": f"No 90°/180° touch on latest 15M candle; base={base:.2f} ({base_note})"})
        return out
    _, deg, level = min(candidates)
    vol_ok = bool(np.isfinite(rvol) and rvol >= 2.0)
    if deg == "90" and lo <= level and cl > level and lower_wick > max(body, (hi-lo)*0.25):
        out.update({"Gann Rejection": "90° REJECTION BUY", "Gann Rejection Level": level,
                    "Gann Rejection Price": cl,
                    "Gann Rejection Reason": f"90° touch + bullish reclaim + lower wick; RVOL={rvol:.2f}x" if np.isfinite(rvol) else "90° touch + bullish reclaim + lower wick"})
        if not vol_ok:
            out["Gann Rejection Reason"] += " (2x volume not confirmed)"
    elif deg == "180" and hi >= level and cl < level and upper_wick > max(body, (hi-lo)*0.25):
        out.update({"Gann Rejection": "180° REJECTION SELL", "Gann Rejection Level": level,
                    "Gann Rejection Price": cl,
                    "Gann Rejection Reason": f"180° touch + bearish rejection + upper wick; RVOL={rvol:.2f}x" if np.isfinite(rvol) else "180° touch + bearish rejection + upper wick"})
        if not vol_ok:
            out["Gann Rejection Reason"] += " (2x volume not confirmed)"
    else:
        out["Gann Rejection Reason"] = f"{deg}° touched but candle rejection conditions not met"
    return out


def _render_gann_rejection_gallery(result):
    """Show all matching 90°/180° stocks together, with selectable OHLCV timeframe."""
    st.subheader("📐 GANN 90° BUY / 180° SELL — ALL MATCHING STOCK CHARTS")
    if not isinstance(result, pd.DataFrame) or result.empty or "Symbol" not in result.columns:
        st.info("Run a full scan first. Original NSE symbol mapping is not available yet.")
        return
    if st.button("🔄 Refresh Gann Rejection Analysis", key="ma_gann_rejection_refresh"):
        st.session_state.pop("ma_gann_rejection_sig", None)
    sig = (str(st.session_state.get("ma_scan_job_id", "")), len(result))
    if st.session_state.get("ma_gann_rejection_sig") != sig:
        # SQLite candles are keyed by the original NSE symbol, not Yahoo ticker.
        symbols = result["Symbol"].dropna().astype(str).unique().tolist()
        frames = _load_candle_memory_batch(symbols, "15M")
        scan_rows=[]
        for _, row in result.iterrows():
            symbol = str(row.get("Symbol", "")).strip()
            ticker = str(row.get("Yahoo Symbol", "") or "").strip()
            if not symbol:
                continue
            analysis = _gann_rejection_scan(frames.get(symbol), symbol)
            scan_rows.append({"Symbol": symbol, "Yahoo Symbol": ticker, **analysis})
        scan_df = pd.DataFrame(scan_rows)
        st.session_state["ma_gann_rejection_rows"] = scan_df
        st.session_state["ma_gann_rejection_sig"] = sig
    scan_df = st.session_state.get("ma_gann_rejection_rows", pd.DataFrame())
    if scan_df.empty:
        st.info("Gann rejection scan has no candle data yet. Run/refresh the Yahoo scan first.")
        return
    matches = scan_df[scan_df["Gann Rejection"].isin(["90° REJECTION BUY", "180° REJECTION SELL"])].copy()
    buy_n = int(matches["Gann Rejection"].eq("90° REJECTION BUY").sum())
    sell_n = int(matches["Gann Rejection"].eq("180° REJECTION SELL").sum())
    m1,m2,m3=st.columns(3)
    m1.metric("90° BUY", buy_n)
    m2.metric("180° SELL", sell_n)
    m3.metric("Matched Stocks", len(matches))
    if matches.empty:
        st.info("ఈ Scan‌లో తాజా 15M candle ఆధారంగా 90°/180° rejection stock ఏదీ లేదు. Touch మాత్రమే signal కాదు; candle close + wick rejection అవసరం.")
        return
    st.dataframe(matches[[c for c in ["Symbol","Gann Rejection","Gann Rejection Level","Gann Rejection Price","Gann Rejection Reason"] if c in matches.columns]], hide_index=True, use_container_width=True)
    timeframe = st.selectbox("Chart Timeframe", ["5M", "15M", "1H"], index=1, key="ma_gann_gallery_tf")
    try:
        import plotly.graph_objects as go
    except Exception as exc:
        st.error(f"Plotly chart dependency unavailable: {exc}")
        return
    symbol_list = matches["Symbol"].astype(str).tolist()
    candle_map = _load_candle_memory_batch(symbol_list, timeframe)
    cols = st.columns(2)
    for idx, (_, match) in enumerate(matches.iterrows()):
        symbol = str(match["Symbol"])
        frame = candle_map.get(symbol, pd.DataFrame())
        with cols[idx % 2]:
            st.markdown(f"**{symbol} — {match['Gann Rejection']}**")
            if not isinstance(frame, pd.DataFrame) or len(frame) < 10:
                st.warning(f"{timeframe} candle data not available for {symbol}. Try 15M or refresh scan.")
                continue
            d=frame.tail(80).copy()
            fig=go.Figure(data=[go.Candlestick(x=d["Time"], open=d["Open"], high=d["High"], low=d["Low"], close=d["Close"], name=symbol)])
            level=_safe_num(match.get("Gann Rejection Level"), np.nan)
            if np.isfinite(level):
                fig.add_hline(y=level, line_dash="dash", annotation_text=f"Gann {match['Gann Rejection']} · {level:.2f}")
            fig.update_layout(height=360, margin=dict(l=8,r=8,t=25,b=8), xaxis_rangeslider_visible=False,
                              showlegend=False, title=f"{symbol} · {timeframe}")
            st.plotly_chart(fig, use_container_width=True, key=f"gann_chart_{timeframe}_{symbol}")
            st.caption(str(match.get("Gann Rejection Reason", "")))

def _render_focus_reports(result):
    """Only the reports that matter for intraday decisions, in 4 tabs."""
    st.subheader("⭐ ముఖ్యమైన REPORTS — FOCUS VIEW")
    if not isinstance(result, pd.DataFrame) or result.empty:
        st.info("Scan results లేవు. ముందు RUN FULL BATCH SCAN నొక్కండి.")
        return
    d = result.copy()

    def txt(col, default=""):
        if col in d.columns:
            return d[col].fillna(default).astype(str).str.strip().str.upper()
        return pd.Series(default, index=d.index, dtype=str)

    def num(col):
        if col in d.columns:
            return pd.to_numeric(d[col], errors="coerce")
        return pd.Series(np.nan, index=d.index, dtype=float)

    ok = txt("Data Quality", "FAIL").eq("PASS")
    final = txt("Final Signal", "WAIT")
    gate = txt("Common Gate Status", "FAIL")
    early = txt("1H→5M Early Signal", "WAIT")
    buy_watch = txt("Common Buy Watch", "NO").ne("NO")
    sell_watch = txt("Common Sell Watch", "NO").ne("NO")

    confirmed = ok & final.isin(["BUY", "SELL"]) & gate.eq("PASS")
    sweep_wait = ok & early.str.startswith(("EARLY BUY", "EARLY SELL")) & ~confirmed
    watch = ok & (buy_watch | sell_watch) & ~confirmed

    price = num("Last Price").where(lambda s: s > 0)
    buy_d = (num("1H Buy-side Liquidity") - price).abs() / price * 100.0
    sell_d = (price - num("1H Sell-side Liquidity")).abs() / price * 100.0
    d["Nearest 1H Liq Dist %"] = pd.concat([buy_d, sell_d], axis=1).min(axis=1).round(3)
    d["Nearest 1H Side"] = np.where(
        sell_d.isna() | (buy_d.notna() & (buy_d <= sell_d)), "BUY-SIDE", "SELL-SIDE")
    near = ok & d["Nearest 1H Liq Dist %"].le(LIQ_NEAR_PCT)

    m = st.columns(5)
    m[0].metric("✅ Confirmed", int(confirmed.sum()))
    m[1].metric("🎯 Sweep — confirm కోసం", int(sweep_wait.sum()))
    m[2].metric("👀 Watch", int(watch.sum()))
    m[3].metric("💧 Near 1H Liquidity", int(near.sum()))
    m[4].metric("Data PASS", f"{int(ok.sum())}/{len(d)}")

    def show(mask, cols, sort_col=None, ascending=False, empty_msg="ఏమీ లేదు."):
        view = d.loc[mask]
        if view.empty:
            st.info(empty_msg)
            return
        if sort_col and sort_col in view.columns:
            view = view.sort_values(sort_col, ascending=ascending, na_position="last")
        cols = [c for c in cols if c in view.columns]
        st.dataframe(view[cols].head(100), hide_index=True, **_stretch())

    t1, t2, t3, t4 = st.tabs(["✅ Confirmed Entries", "🎯 Sweep → Confirm కోసం",
                              "👀 Watchlist", "💧 Near 1H Liquidity"])
    with t1:
        show(confirmed,
             ["Symbol", "Final Signal", "Entry Price", "Stop Loss", "Target 1", "Target 2",
              "Target 3", "1H→5M Confirm RVOL", "1H Common Trend", "Market Regime",
              "1H→5M Confirm Candle Time (IST)", "Best Stock Score"],
             "Best Stock Score",
             empty_msg="ఇప్పుడు confirmed BUY/SELL లేదు. WAIT కూడా సరైన ఫలితమే; trade force చేయవద్దు.")
        st.caption("Final Signal + Common Gate PASS + 1H sweep + next 5M confirm — అన్నీ సరిపోయినవే. Signal age ≤15–20 నిమిషాలు ఉంటేనే చూడండి.")
    with t2:
        show(sweep_wait,
             ["Symbol", "1H→5M Early Signal", "1H→5M Early Signal Time (IST)",
              "1H→5M Liquidity Setup", "Last Price", "1H→5M Confirm RVOL",
              "1H Common Trend", "1H→5M Reason"],
             "1H→5M Early Signal Time (IST)",
             empty_msg="ఇప్పుడు 1H sweep జరిగి confirm కోసం వేచి ఉన్న stocks లేవు.")
        st.caption("ఇది ముందస్తు WATCH మాత్రమే. entry కాదు; తదుపరి 5M candle confirm అయ్యే వరకు వేచి చూడండి.")
    with t3:
        show(watch,
             ["Symbol", "Common Buy Watch", "Common Sell Watch", "1H Common Trend",
              "15M Common Trend", "5M EMA Alignment", "5M RSI 14", "5M RVOL SMA20",
              "Last Price", "Best Stock Score"],
             "Best Stock Score",
             empty_msg="ప్రస్తుతం watch స్థితిలో stocks లేవు.")
        st.caption("Trend/volume/RSI షరతులు సరిపోయాయి కానీ 5M sweep trigger ఇంకా రాలేదు.")
    with t4:
        show(near,
             ["Symbol", "Last Price", "Nearest 1H Side", "Nearest 1H Liq Dist %",
              "1H Buy-side Liquidity", "1H Sell-side Liquidity", "1H Common Trend",
              "5M RVOL SMA20"],
             "Nearest 1H Liq Dist %", ascending=True,
             empty_msg=f"1H liquidity level నుంచి ±{LIQ_NEAR_PCT:.1f}% లోపు stocks లేవు.")
        st.caption("Level దగ్గర ఉండటం entry signal కాదు; sweep + 5M confirmation కావాలి.")


def show_ai_multi_agent_scanner(client=None):
    """Streamlit page. client is retained for app.py compatibility."""
    st.title("🚀 NSE AI PRO V18 — LIVE MARKET DASHBOARD + SCANNER")
    st.caption("Live Dashboard first • 17 OHLCV agents • Primary: 1H liquidity sweep + next completed 5M confirmation • 15M context • supervised ML AI Brain + optional 1M / News")
    _render_live_dashboard()
    st.info("scanner.py supplies NSE/F&O symbols only (unchanged). Yahoo Finance supplies candles. Yahoo Finance supplies all OHLCV candles; no external broker depth connection or Market Depth API is used.")
    st.caption("Smart Memory: SQLite candles are loaded first; after the initial warm-up, the scanner refreshes a short 2-day overlap and merges it with saved candles. For speed, the extra 1M/20M scan is optional.")
    st.warning(
        "Yahoo intraday data may be delayed, missing or rate-limited. "
        "17-Agent Confirmation Strength is a heuristic score, not a probability. ML vote fractions are uncalibrated model estimates, not true probabilities or guaranteed win rates."
    )
    if yf is None:
        st.error("Missing dependency: add yfinance>=0.2.50 to requirements.txt and redeploy.")
        return
    try:
        from scanner import load_nse_equity_symbols, load_fo_stocks
    except Exception as exc:
        st.error(f"Could not import symbol loaders from scanner.py: {exc}")
        st.info("scanner.py must provide load_nse_equity_symbols() and load_fo_stocks().")
        return

    c1, c2, c3 = st.columns(3)
    with c1:
        universe = st.selectbox("Universe", ["Both (NSE + F&O)", "F&O Stocks", "NSE Equity"], key="ma_universe")
    with c2:
        batch_size = st.selectbox("Batch size", [10, 25, 50, 75, 100], index=3, key="ma_batch_size_v18", help="75 is the faster balanced default. Use 25/50 if Yahoo rate-limits; use 100 only if Yahoo responses remain stable. Completed batches are checkpointed and can resume.")
    with c3:
        st.metric("Analysis", "17 Agents + ML Brain")

    try:
        # Load both universes from the existing scanner.py functions.
        # scanner.py itself is intentionally not modified.
        fo_symbols, nse_symbols = [], []
        if universe == "Both (NSE + F&O)":
            # F&O first keeps the existing priority order; NSE follows.
            fo_symbols = _normalise_symbols(load_fo_stocks())
            nse_symbols = _normalise_symbols(load_nse_equity_symbols())
            raw_symbols = fo_symbols + nse_symbols
        elif universe == "F&O Stocks":
            fo_symbols = _normalise_symbols(load_fo_stocks())
            raw_symbols = fo_symbols
        else:
            nse_symbols = _normalise_symbols(load_nse_equity_symbols())
            raw_symbols = nse_symbols
        symbols = _normalise_symbols(raw_symbols)
    except Exception as exc:
        st.error(f"Symbol list error: {exc}")
        return
    symbols = [s for s in symbols if not _is_index_symbol(s)]
    if not symbols:
        st.error("No stock symbols returned by scanner.py.")
        return

    seen, unique_items = set(), []
    for original in symbols:
        ticker = _to_yahoo_symbol(original)
        if ticker and ticker not in seen:
            seen.add(ticker)
            unique_items.append((original, ticker))

    # Count each source separately and retain membership for the report.
    _fo_tickers = {_to_yahoo_symbol(x) for x in fo_symbols if _to_yahoo_symbol(x)}
    _nse_tickers = {_to_yahoo_symbol(x) for x in nse_symbols if _to_yahoo_symbol(x)}
    _universe_map_sig = (
        universe, tuple(unique_items), tuple(sorted(_fo_tickers)), tuple(sorted(_nse_tickers))
    )
    if st.session_state.get("ma_universe_map_sig") != _universe_map_sig:
        st.session_state["ma_universe_by_ticker"] = {
            ticker: ("BOTH" if ticker in _fo_tickers and ticker in _nse_tickers
                     else "F&O" if ticker in _fo_tickers else "NSE")
            for _, ticker in unique_items
        }
        st.session_state["ma_universe_map_sig"] = _universe_map_sig
    _universe_by_ticker = st.session_state.get("ma_universe_by_ticker", {})
    _nse_unique_count = len(_nse_tickers)
    _fo_unique_count = len(_fo_tickers)
    _combined_unique_count = len(unique_items)
    _uc1, _uc2, _uc3 = st.columns(3)
    _uc1.metric("NSE Unique", f"{_nse_unique_count:,}")
    _uc2.metric("F&O Unique", f"{_fo_unique_count:,}")
    _uc3.metric("Combined Unique", f"{_combined_unique_count:,}")
    st.caption(
        f"scanner.py symbols: {len(symbols)} • Unique Yahoo tickers: {len(unique_items)}. "
        "Priority: F&O stocks first, then NSE equity (when Both is selected). "
        "Full Scan attempts every unique ticker in this universe."
    )

    a, b, c = st.columns(3)
    with a:
        period = st.selectbox("Yahoo history (1H EMA200 warm-up)", ["59d"], index=0, key="ma_period_v18")
    with b:
        news_enabled = st.checkbox("News Intelligence (shortlist only — slower)", value=False, key="ma_news_enabled")
    with c:
        news_limit = st.selectbox("News limit", [25, 50, 100, 200], index=1, key="ma_news_limit")

    early_scan_enabled = st.checkbox(
        "Run extra 1M / 20M Early-Movement scan for all stocks (slower)",
        value=False, key="ma_early_scan_enabled_v18",
        help="OFF = faster core scan on 5M/15M/1H. ON = also downloads Yahoo 1-minute candles for every stock.",
    )


    auto_col1, auto_col2 = st.columns(2)
    with auto_col1:
        auto_scan = st.checkbox("⏱️ On-Time Auto Scan (market hours only)", value=False, key="ma_auto_scan")
    with auto_col2:
        auto_interval = st.selectbox("Auto Scan Interval", [5, 10, 15, 30], index=2, key="ma_auto_interval")

    st.markdown("#### ☁️ Background Pre-Scan Memory")
    st.caption("Background worker saves NSE + F&O reports to Supabase. This button loads the latest completed cloud report into the existing V18 report pipeline.")
    if st.button("⚡ LOAD LATEST PRE-SCAN REPORT", key="ma_load_prescan", **_stretch()):
        try:
            with st.spinner("Loading latest saved NSE/F&O report..."):
                loaded_job_id, loaded_run, loaded_count = _load_latest_prescan_to_local_job(
                    universe, batch_size=batch_size, period=period
                )
            st.session_state["ma_scan_job_id"] = loaded_job_id
            st.session_state.pop("ma_scan_finalized_job", None)
            completed_ts = _as_ist_timestamp(loaded_run.get("completed_at"))
            is_stale_prescan = (
                completed_ts is None
                or (datetime.now(IST) - completed_ts).total_seconds() > 20 * 60
            )
            st.session_state["ma_restored_from_db"] = bool(is_stale_prescan)
            st.session_state["ma_discarded"] = False
            st.success(
                f"Loaded {loaded_count:,} stocks • {loaded_run.get('scheduled_type', 'BACKGROUND')} • "
                f"completed {loaded_run.get('completed_at', 'time unavailable')}. Preparing V18 reports..."
            )
            st.rerun()
        except Exception as prescan_exc:
            st.error(f"Could not load background report: {prescan_exc}")
            st.info("Check Supabase credentials, SQL tables, and whether the scheduled GitHub Action completed successfully.")

    # Streamlit fragments periodically request an app rerun. The scan itself still
    # runs through the same guarded batch path as the manual button.
    if hasattr(st, "fragment"):
        @st.fragment(run_every=f"{int(auto_interval)}m" if auto_scan else None)
        def _auto_scan_clock():
            if auto_scan and _is_market_hours():
                now_epoch = time.time()
                last_trigger = float(st.session_state.get("ma_auto_scan_last_trigger", 0.0))
                interval_seconds = int(auto_interval) * 60
                # The fragment also runs during a full app rerun. Initialise its
                # clock first, then trigger only after the selected interval; this
                # prevents st.rerun(scope='app') from creating a rerun loop.
                if last_trigger <= 0:
                    st.session_state["ma_auto_scan_last_trigger"] = now_epoch
                elif now_epoch - last_trigger >= interval_seconds:
                    st.session_state["ma_auto_scan_last_trigger"] = now_epoch
                    st.session_state["ma_auto_scan_due"] = True
                    st.rerun(scope="app")
        _auto_scan_clock()
    elif auto_scan:
        st.warning("ఈ Streamlit version‌లో scheduled fragment లేదు. Auto Scan కోసం Streamlit 1.37+ అవసరం.")

    run_scan_now = st.button("🚀 RUN FULL BATCH SCAN", type="primary", key="run_multi_agent", **_stretch())
    auto_due = bool(st.session_state.pop("ma_auto_scan_due", False))
    start_scan_requested = run_scan_now or (auto_due and auto_scan and _is_market_hours())
    resume_col, cancel_col = st.columns(2)
    with resume_col:
        resume_scan_now = st.button("▶️ RESUME / CONTINUE SCAN", key="ma_resume_scan", **_stretch())
    with cancel_col:
        cancel_scan_now = st.button("🛑 CANCEL / DISCARD SCAN", key="ma_cancel_scan", **_stretch())

    # Expire yesterday's or stalled jobs before checking the session-bound job ID.
    _expire_stale_scan_jobs()
    # A cancel is durable in SQLite. Existing candle memory is intentionally preserved.
    job_id = st.session_state.get("ma_scan_job_id")
    if cancel_scan_now:
        st.session_state["ma_discarded"] = True
        st.session_state.pop("ma_restored_from_db", None)
        if job_id:
            with _memory_connect() as conn:
                conn.execute(
                    "UPDATE scan_jobs SET status='CANCELLED',updated_at=?,error=? WHERE job_id=? AND status IN ('RUNNING','PAUSED','DONE','FINALIZED')",
                    (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z"), "Discarded by user", job_id),
                )
        st.session_state.pop("ma_scan_job_id", None)
        st.session_state.pop("ma_scan_finalized_job", None)
        st.session_state.pop("multi_agent_results", None)
        st.rerun()

    # Restore the newest finalized scan after a browser refresh. Move it to DONE
    # so the existing report-building path reloads the saved rows from SQLite.
    job_id = st.session_state.get("ma_scan_job_id")
    job = _scan_job_get(job_id) if job_id else None
    if ("multi_agent_results" not in st.session_state and not start_scan_requested and not resume_scan_now
            and not st.session_state.get("ma_discarded", False)
            and not (job and job["status"] in ("RUNNING", "PAUSED", "DONE"))):
        with _memory_connect() as conn:
            today_key = _today_text()
            latest_job = conn.execute(
                "SELECT job_id,status,updated_at FROM scan_jobs "
                "WHERE status='FINALIZED' AND substr(updated_at,1,10)=? "
                "ORDER BY updated_at DESC LIMIT 1", (today_key,)
            ).fetchone()
            # sqlite3.Row is not configured in _memory_connect(); fetchone() is a tuple.
            finalized = latest_job if latest_job else None
            if finalized:
                conn.execute("UPDATE scan_jobs SET status='DONE' WHERE job_id=?", (finalized[0],))
        if finalized:
            st.session_state["ma_scan_job_id"] = finalized[0]
            st.session_state["ma_restored_from_db"] = True
            st.session_state.pop("ma_scan_finalized_job", None)
            st.rerun()

    # Reconnect to the latest unfinished scan after a rerun, refresh or browser reopen.
    job_id = st.session_state.get("ma_scan_job_id")
    job = _scan_job_get(job_id) if job_id else None
    if not job or job["status"] in ("FINALIZED", "CANCELLED"):
        active_job_id = _scan_job_latest_active()
        if active_job_id:
            job_id = active_job_id
            st.session_state["ma_scan_job_id"] = job_id
            job = _scan_job_get(job_id)

    if start_scan_requested:
        st.session_state.pop("ma_report_enrichment_sig", None)
        st.session_state.pop("ma_csv_signature", None)
        st.session_state.pop("ma_universe_map_sig", None)
        if job and job["status"] in ("RUNNING", "PAUSED"):
            st.warning("ఒక scan ఇప్పటికే pending/running లో ఉంది. దాన్ని Resume చేయండి; duplicate scan ప్రారంభించలేదు.")
        else:
            st.session_state["ma_discarded"] = False
            st.session_state.pop("ma_restored_from_db", None)
            st.session_state.pop("ma_ai_export_signature", None)
            st.session_state.pop("ma_ai_apply_sig", None)
            config = {
                "universe": universe,
                "source_symbols": len(symbols),
                "symbols": [[original, ticker] for original, ticker in unique_items],
                "batch_size": int(batch_size),
                "period": period,
                "include_early": bool(early_scan_enabled),
                "news_enabled": bool(news_enabled),
                "news_limit": int(news_limit),
            }
            job_id = _scan_job_create(config)
            st.session_state["ma_scan_job_id"] = job_id
            st.session_state.pop("ma_scan_finalized_job", None)
            job = _scan_job_get(job_id)
            _scan_job_start_worker(job_id)

    if resume_scan_now and job_id:
        _scan_job_start_worker(job_id)
        job = _scan_job_get(job_id)

    # The worker continues independently of browser rendering. This lightweight
    # fragment only polls SQLite; a minimized browser may throttle display refresh,
    # but does not stop the local Python worker.
    if job_id and job and job["status"] in ("RUNNING", "PAUSED"):
        if job["status"] == "RUNNING":
            _scan_job_start_worker(job_id)
        if hasattr(st, "fragment"):
            @st.fragment(run_every="5s")
            def _scan_job_monitor():
                current = _scan_job_get(job_id)
                if not current:
                    st.warning("Scan job record not found.")
                    return
                total = max(current["total"], 1)
                done = min(current["completed"], total)
                st.progress(done / total, text=f"Background scan: {done:,}/{current['total']:,} stocks")
                st.caption(
                    f"Status: {current['status']} • Job: {job_id[:8]} • "
                    "F&O priority order preserved; finished batches saved to SQLite."
                )

                # Live AI shortlist: rank only completed, checkpointed scanner rows.
                # It refreshes while the remaining universe continues scanning.
                try:
                    _partial_rows = _scan_job_load_rows(job_id)
                    if _partial_rows:
                        _partial_df = pd.DataFrame(_partial_rows)
                        _partial_df = _apply_real_ai_brain(_partial_df)
                        _partial_top5 = _build_ai_total_top5(_partial_df, limit=5)
                        if not _partial_top5.empty:
                            st.markdown("#### 🏆 LIVE AI REPORT — PROVISIONAL BEST 5")
                            _live_cols = [
                                "AI Total Rank", "Symbol", "AI Total Score /100",
                                "AI Report Direction", "AI Report Status",
                                "AI Model Status", "Best Stock Score",
                                "Confirmation Strength %", "Final Signal",
                                "Action Signal", "Last Price", "Entry Price",
                                "Stop Loss", "Target 1",
                            ]
                            _live_cols = [c for c in _live_cols if c in _partial_top5.columns]
                            st.dataframe(
                                _partial_top5[_live_cols],
                                hide_index=True,
                                **_stretch(),
                            )
                            st.caption(
                                f"Provisional ranking from {len(_partial_df):,} completed stocks. "
                                "Best 5 may change as more F&O/NSE stocks finish scanning."
                            )
                except Exception as _live_rank_exc:
                    st.caption(f"Live AI shortlist will refresh after the next saved batch: {str(_live_rank_exc)[:120]}")

                if current["status"] == "PAUSED":
                    st.error(f"Scan paused: {current.get('error') or 'Unknown worker error'}. Press RESUME / CONTINUE SCAN.")
                elif current["status"] == "DONE":
                    st.success("Technical scan completed. Preparing the final AI Best 5 report…")
                    st.rerun(scope="app")
            _scan_job_monitor()
        else:
            st.info("Background scan is running. Install/upgrade Streamlit to enable live progress refresh.")
        job = _scan_job_get(job_id)

    job_done = bool(job and job["status"] == "DONE")
    already_finalized = st.session_state.get("ma_scan_finalized_job") == job_id
    run_scan_now = job_done and not already_finalized

    if job and job["status"] == "PAUSED":
        st.warning("Scan paused safely. Completed batches are saved; press RESUME / CONTINUE SCAN to continue.")
    elif job and job["status"] == "RUNNING":
        st.info("NSE/F&O scan is running in the background. You can minimize the browser; the local Python worker continues.")

    if run_scan_now:
        saved_job = _scan_job_get(job_id)
        universe = saved_job["config"].get("universe", universe)
        unique_items = [(str(x[0]), str(x[1])) for x in saved_job["config"].get("symbols", [])]
        symbols = [x[0] for x in unique_items]
        batch_size = int(saved_job["config"].get("batch_size", batch_size))
        period = str(saved_job["config"].get("period", period))
        early_scan_enabled = bool(saved_job["config"].get("include_early", early_scan_enabled))
        news_enabled = bool(saved_job["config"].get("news_enabled", news_enabled))
        news_limit = int(saved_job["config"].get("news_limit", news_limit))
        all_rows = _scan_job_load_rows(job_id)
        batches = [
            saved_job["config"]["symbols"][i:i + int(saved_job["config"]["batch_size"])]
            for i in range(0, len(saved_job["config"]["symbols"]), int(saved_job["config"]["batch_size"]))
        ]
        status = st.empty()
        result = _sort_results(pd.DataFrame(all_rows))
        if result.empty:
            st.error("No completed stock rows were saved for this scan job. The job has been paused for a safe retry; check Yahoo data and press RESUME.")
            try:
                with _memory_connect() as conn:
                    conn.execute(
                        "UPDATE scan_jobs SET status='PAUSED',updated_at=?,error=? WHERE job_id=? AND status='DONE'",
                        (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z"), "Restore returned zero rows; paused instead of repeating a DONE restore.", job_id),
                    )
            except Exception:
                pass
            st.session_state.pop("ma_restored_from_db", None)
            return
        restored_from_db = bool(st.session_state.pop("ma_restored_from_db", False))

        # A browser refresh restores technical rows from SQLite. News is optional;
        # all market prices, candles and technical features come from Yahoo Finance.
        if restored_from_db:
            result["News Agent"] = "NOT FETCHED ON RESTORE" if news_enabled else "DISABLED"
            result["News Score"] = 0
            result["News Reason"] = (
                "Restored from SQLite; external news call intentionally skipped"
                if news_enabled else "News disabled"
            )
        elif news_enabled:
            _news_signal = result.get("Final Signal", pd.Series("WAIT", index=result.index)).astype(str)
            _news_watch = result.get("Early Watch Signal", pd.Series("WAIT", index=result.index)).astype(str)
            candidates = result[
                _news_signal.isin(["BUY", "SELL"]) |
                _news_watch.isin(["PRE-BIG BUY", "PRE-BIG SELL"])
            ].head(news_limit)
            news_map = {}
            if len(candidates):
                news_bar = st.progress(0.0)
                for n, (_, item) in enumerate(candidates.iterrows(), 1):
                    status.write(f"News context {n}/{len(candidates)}: {item['Symbol']}")
                    news_map[item["Symbol"]] = _news_agent(item["Yahoo Symbol"])
                    news_bar.progress(n / len(candidates))
            default = {"direction": "NOT CHECKED", "score": 0, "reason": "Not in technical shortlist / news limit"}
            result["News Agent"] = result["Symbol"].map(lambda sym: news_map.get(sym, default)["direction"])
            result["News Score"] = result["Symbol"].map(lambda sym: news_map.get(sym, default)["score"])
            result["News Reason"] = result["Symbol"].map(lambda sym: news_map.get(sym, default)["reason"])
        else:
            result["News Agent"], result["News Score"], result["News Reason"] = "DISABLED", 0, "News disabled"

        # Direction Movement and the 18th ranking analyst use Yahoo OHLCV features only.
        result["Direction Movement"] = result.apply(_direction_movement, axis=1)
        analyst = result.apply(_best_stock_analyst, axis=1, result_type="expand")
        result = pd.concat([result, analyst], axis=1)

        stamp = (
            _as_ist_timestamp(saved_job.get("updated_at"))
            if restored_from_db else None
        ) or datetime.now(IST)
        try:
            if not restored_from_db:
                _save_scan_history(result, stamp.strftime("%Y-%m-%d %H:%M:%S %Z"))
        except Exception as memory_exc:
            st.warning(f"SQLite scan history save issue: {memory_exc}")
        csv_bytes = result.to_csv(index=False).encode("utf-8-sig")

        st.session_state["multi_agent_results"] = result
        st.session_state["multi_agent_csv"] = csv_bytes
        # The Excel workbook is built once, in the AI block below, after the AI
        # columns are applied. Clearing the signatures forces that single build.
        st.session_state["multi_agent_xlsx"] = None
        st.session_state["multi_agent_xlsx_error"] = ""
        st.session_state.pop("ma_ai_export_signature", None)
        st.session_state.pop("ma_ai_apply_sig", None)
        st.session_state["multi_agent_scan_info"] = {
            "universe": universe, "source_symbols": len(symbols),
            "unique_tickers": len(unique_items), "batches": len(batches),
            "completed_at": stamp.strftime("%Y-%m-%d %H:%M:%S IST"),
            "file_stamp": stamp.strftime("%Y%m%d_%H%M%S"),
        }
        if restored_from_db:
            status.success(f"Restored {len(result)} Yahoo Finance rows from SQLite.")
        else:
            status.success(f"Scan completed: {len(result)} Yahoo Finance rows. No external broker depth calls were made.")
        st.session_state["ma_scan_finalized_job"] = job_id
        with _memory_connect() as conn:
            conn.execute(
                "UPDATE scan_jobs SET status='FINALIZED',updated_at=? WHERE job_id=?",
                (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z"), job_id),
            )

    result = st.session_state.get("multi_agent_results")
    if not isinstance(result, pd.DataFrame) or result.empty:
        st.info("No results yet. Press RUN FULL BATCH SCAN.")
        return

    # Additive report fields are computed once per completed job/result size.
    _report_enrichment_sig = (
        str(st.session_state.get("ma_scan_job_id", "")), len(result)
    )
    if st.session_state.get("ma_report_enrichment_sig") != _report_enrichment_sig:
        if "Yahoo Symbol" in result.columns:
            result["Universe"] = result["Yahoo Symbol"].astype(str).map(_universe_by_ticker).fillna(universe)
        else:
            result["Universe"] = universe
        result["Primary Direction Confirmation"] = result.apply(
            _primary_direction_confirmation, axis=1
        )
        st.session_state["ma_report_enrichment_sig"] = _report_enrichment_sig
        st.session_state["multi_agent_results"] = result
    else:
        result = st.session_state.get("multi_agent_results", result)

    # Re-apply the hard quality gate to restored/session-cached rows as well.
    if "Data Quality" in result.columns:
        failed_quality = result["Data Quality"].astype(str).str.strip().str.upper() != "PASS"
        if failed_quality.any():
            for col, value in (
                ("Advanced Big Move", "NO DATA"),
                ("Action Signal", "NO DATA"),
                ("Early Signal", "WAIT — DATA QUALITY FAIL"),
                ("Early Direction", "WAIT"),
                ("Early Confirmation", "NOT CONFIRMED"),
            ):
                result.loc[failed_quality, col] = value
            if "Early Signal Reason" in result.columns and "Data Quality Reason" in result.columns:
                result.loc[failed_quality, "Early Signal Reason"] = result.loc[failed_quality, "Data Quality Reason"].astype(str)
            st.session_state["multi_agent_results"] = result

    if "Direction Movement" not in result.columns:
        result["Direction Movement"] = result.apply(_direction_movement, axis=1)
    # Backward compatibility for results retained in Streamlit session_state from an older version.
    early_defaults = {
        "20M Status": "NO DATA", "20M Direction": "WAIT", "20M Pre-Move Score": 0,
        "20M Range High": None, "20M Range Low": None, "20M Range %": None,
        "20M RVOL": None, "20M Pressure %": None, "20M Last Close": None,
        "20M Reason": "Run a fresh scan to calculate the 1M early-movement detector",
    }
    for col_name, default_value in early_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    impulse_defaults = {
        "Early Compression Status": "NOT CALCULATED", "Early Compression Direction": "WAIT",
        "Early Compression Score": 0, "Early Compression %": None,
        "Early Compression Volume Build": None, "Early Compression Signal Time (IST)": None,
        "Early Compression Reason": "Run a fresh scan to calculate the compression agent",
        "Impulse Status": "NOT CALCULATED", "Impulse Direction": "WAIT", "Impulse Score": 0,
        "Impulse ATR Move": None, "Impulse Efficiency": None, "Impulse RVOL": None,
        "Impulse Stage": "NONE", "Impulse Base Break": "NO", "Impulse Signal Time (IST)": None,
        "Impulse Reason": "Run a fresh scan to calculate the momentum impulse agent",
        "Extended Move Warning": "NOT CALCULATED", "Extended Move Reason": "Run a fresh scan",
    }
    for col_name, default_value in impulse_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    directional_pre_move_defaults = {
        "Directional Pre-Move": "NOT CALCULATED",
        "Pre-Move Direction": "WAIT",
        "UP Pre-Move Score": 0,
        "DOWN Pre-Move Score": 0,
        "Pre-Move Volume Build %": None,
        "Pre-Move Compression": "UNKNOWN",
        "Pre-Move 15M Alignment": "UNKNOWN",
        "Pre-Move Reason": "Run a fresh scan to calculate directional pre-move",
    }
    for col_name, default_value in directional_pre_move_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    early_decision_defaults = {
        "Early Signal": "NOT CALCULATED", "Early Direction": "WAIT",
        "Early Evidence Score": 0, "Early Confirmation": "NOT CONFIRMED",
        "Early Signal Reason": "Run a fresh scan to calculate the additive early-decision layer",
        "Early Signal Time (IST)": None,
    }
    for col_name, default_value in early_decision_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    # Recalculate only the new fields for restored/older session rows; legacy columns are preserved.
    if "Early Signal" in result.columns and (result["Early Signal"] == "NOT CALCULATED").any():
        new_early = result.apply(_early_signal_decision, axis=1, result_type="expand")
        for col_name in early_decision_defaults:
            result[col_name] = new_early[col_name]
    quality_regime_defaults = {
        "Data Quality": "NOT CALCULATED",
        "Data Quality Reason": "Run a fresh scan",
        "Market Regime": "UNKNOWN",
        "Regime Strength": 0,
        "Regime ADX": None,
        "Regime ATR %": None,
        "Regime BB Width %": None,
        "Regime Reason": "Run a fresh scan",
    }
    for col_name, default_value in quality_regime_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value

    prebig_defaults = {
        "PRE-BIG Status": "NO DATA", "PRE-BIG Direction": "WAIT", "PRE-BIG Score": 0,
        "PRE-BIG Candles": 0, "PRE-BIG Range High": None, "PRE-BIG Range Low": None,
        "PRE-BIG Range Width %": None, "PRE-BIG Volume Build %": None,
        "PRE-BIG RVOL": None, "PRE-BIG Trigger": None,
        "PRE-BIG Signal Time (IST)": None,
        "PRE-BIG Reason": "Run a fresh scan to calculate 5M PRE-BIG detector",
    }
    for col_name, default_value in prebig_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    slow_volume_defaults = {
        "Slow Volume Status": "NO DATA", "Slow Volume Direction": "WAIT",
        "Slow Volume Build %": None, "Slow Volume RVOL": None,
        "Slow Price Range %": None, "Slow Volume Signal Time (IST)": None,
        "Slow Volume Reason": "Run a fresh scan",
    }
    for col_name, default_value in slow_volume_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    liquidity_defaults = {
        "Buy-side Liquidity": None, "Sell-side Liquidity": None,
        "Buy-side Liquidity Time (IST)": None, "Sell-side Liquidity Time (IST)": None,
        "Upside Sweep": "NO DATA", "Downside Sweep": "NO DATA",
        "Upside Sweep Time (IST)": None, "Downside Sweep Time (IST)": None,
        "Equal High Liquidity": "NO DATA", "Equal Low Liquidity": "NO DATA",
        "Liquidity Sweep Detail": "Run a fresh scan for liquidity levels",
        "Candle Volume": None, "Average Volume 20": None, "RVOL": None,
        "Volume Signal": "NO DATA", "Candle Direction": "WAIT",
    }
    for tf in TIMEFRAMES:
        for key, default in liquidity_defaults.items():
            col_name = f"{tf} {key}"
            if col_name not in result.columns:
                result[col_name] = default
    for key, default in liquidity_defaults.items():
        if key not in result.columns:
            result[key] = default
    common_defaults = {
        "Common Signal": "WAIT", "Common Direction": "WAIT",
        "Common Gate Status": "INSUFFICIENT DATA", "Common Gate Reason": "Run a fresh scan",
        "1H Common Trend": "NO DATA", "15M Common Structure": "NO DATA",
        "15M Common Trend": "NO DATA", "5M EMA Alignment": "NO DATA",
        "5M Liquidity Sweep": "NO DATA", "5M RSI 14": None, "5M ATR 14": None,
        "5M Volume SMA20": None, "5M RVOL SMA20": None,
        "Common Failed Checks": "Run a fresh scan",
        "Common Buy Watch": "NO", "Common Sell Watch": "NO",
    }
    for col_name, default_value in common_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    new_signal_defaults = {
        "Breakout Signal": "WAIT", "Breakout Level": None,
        "Breakdown Level": None, "Breakout Reason": "Run a fresh scan",
        "Action Signal": "WAIT", "Multi-TF Breakout": "WAIT",
        "5M Breakout": "WAIT", "15M Breakout": "WAIT", "1H Breakout": "WAIT",
        "Breakout Retest": "WAIT — NO RETEST DATA",
    }
    for col_name, default_value in new_signal_defaults.items():
        if col_name not in result.columns:
            result[col_name] = default_value
    if "Confirmation Strength %" not in result.columns:
        result["Confirmation Strength %"] = 0
    if "Best Stock Score" not in result.columns:
        analyst = result.apply(_best_stock_analyst, axis=1, result_type="expand")
        result = pd.concat([result, analyst], axis=1)
    st.session_state["multi_agent_results"] = result

    info = st.session_state.get("multi_agent_scan_info", {})
    _scan_stamp = info.get("completed_at") or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    result["Scan Time (IST)"] = _scan_stamp
    # Keep the enriched result available to the existing report/export pipeline.
    st.session_state["multi_agent_results"] = result
    _csv_signature = (
        str(st.session_state.get("ma_scan_job_id", "")),
        len(result), tuple(result.columns),
        st.session_state.get("ma_ai_apply_sig"), _scan_stamp,
    )
    if st.session_state.get("ma_csv_signature") != _csv_signature:
        try:
            st.session_state["multi_agent_csv"] = result.to_csv(index=False).encode("utf-8-sig")
            st.session_state["ma_csv_signature"] = _csv_signature
        except Exception:
            pass

    focus_tab, all_tab = st.tabs(["⭐ ముఖ్యమైన reports", "📚 అన్ని reports (Advanced)"])
    with focus_tab:
        _render_focus_reports(result)
    with all_tab:
        # SIMPLE MAIN REPORT: compact screen view; the full result DataFrame remains untouched.
        st.subheader("📊 SIMPLE SCAN REPORT — QUICK VIEW")
        signal_counts = result.get("Final Signal", pd.Series("WAIT", index=result.index)).fillna("WAIT").value_counts()
        compression_status = result.get(
            "Early Compression Status", pd.Series("WAIT", index=result.index)
        ).fillna("WAIT").astype(str).str.upper()
        impulse_status = result.get(
            "Impulse Status", pd.Series("WAIT", index=result.index)
        ).fillna("WAIT").astype(str).str.upper()
        quick_metrics = st.columns(5)
        quick_metrics[0].metric("BUY", int(signal_counts.get("BUY", 0)))
        quick_metrics[1].metric("SELL", int(signal_counts.get("SELL", 0)))
        quick_metrics[2].metric(
            "EARLY COMPRESSION",
            int(compression_status.isin(("PRE-BIG BUY WATCH", "PRE-BIG SELL WATCH")).sum()),
        )
        quick_metrics[3].metric(
            "IMPULSE", int(impulse_status.str.contains("IMPULSE", regex=False).sum())
        )
        quick_metrics[4].metric("WAIT", int(signal_counts.get("WAIT", 0)))
        quick_filter = st.selectbox(
            "Quick filter", ["ALL", "BUY", "SELL", "PRE-BIG BUY", "PRE-BIG SELL", "WAIT", "NO DATA"],
            key="ma_simple_report_filter_v1",
        )
        quick_view = result.copy()
        if quick_filter in ("PRE-BIG BUY", "PRE-BIG SELL"):
            quick_view = quick_view[quick_view.get("Early Watch Signal", pd.Series("WAIT", index=quick_view.index)).astype(str) == quick_filter]
        elif quick_filter != "ALL":
            quick_view = quick_view[quick_view["Final Signal"].astype(str) == quick_filter]
        quick_sort_cols = [c for c in ("Best Stock Score", "Confirmation Strength %") if c in quick_view.columns]
        if quick_sort_cols:
            quick_view = quick_view.sort_values(quick_sort_cols, ascending=[False] * len(quick_sort_cols))
        quick_cols = [c for c in [
            "Symbol", "Universe", "Final Signal", "Early Watch Signal", "Early Watch Only", "Direction Movement",
            "Price Direction", "Direction Score", "Prediction Status", "Prediction Reason",
            "5M Bullish OB Zone", "5M Bearish OB Zone", "5M OB Status", "5M Top Rejection", "5M Bottom Rejection",
            "15M Bullish OB Zone", "15M Bearish OB Zone", "15M OB Status", "15M Top Rejection", "15M Bottom Rejection",
            "1H Bullish OB Zone", "1H Bearish OB Zone", "1H OB Status", "1H Top Rejection", "1H Bottom Rejection",
            "Primary Direction Confirmation", "Best Stock Score", "Last Price", "Entry Price",
            "Stop Loss", "Big Move V2 Direction", "Big Move V2 Score",
            "Liquidity State", "Upside Sweep", "Downside Sweep",
            "Buy-side Liquidity", "Sell-side Liquidity", "Big Volume Class", "Big Volume Side",
            "5M RVOL", "15M RVOL", "5M", "15M", "1H",
            "Common Signal", "Common Gate Status", "1H Common Trend", "15M Common Structure",
            "15M Common Trend", "5M EMA Alignment", "5M Liquidity Sweep", "5M RSI 14",
            "5M RVOL SMA20", "Common Gate Reason", "Entry Price", "Stop Loss",
            "Target 1", "Target 2", "Target 3",
            "Early Compression Status", "Early Compression Direction", "Early Compression Score",
            "Early Compression Volume Build", "Impulse Status", "Impulse Direction", "Impulse Score",
            "Impulse ATR Move", "Impulse RVOL", "Impulse Stage", "Extended Move Warning",
            "Signal Time (IST)", "Scan Time (IST)", "Best Stock Reason",
            "Chart Observation", "Obs Bias", "Obs Nearest Gann", "Obs Bull OB", "Obs Bear OB",
        ] if c in quick_view.columns]
        st.caption("5M = primary trigger • 15M = direction confirmation • 1H = context. PRE-BIG = early watch, not confirmed. Order-book depth is not included; Yahoo Finance OHLCV is the only market-data source.")
        _show_blink_score_table(quick_view[quick_cols].head(300), score_col="Best Stock Score", threshold=80)

        # CHART OBSERVATION — dedicated visible panel, independent of Quick filter.
        st.subheader("📐 CHART OBSERVATION — 15M ORDER BLOCK / LIQUIDITY / GANN")
        obs_cols = [c for c in [
            "Symbol", "Last Price", "Chart Observation", "Obs Bias",
            "Obs Gann Base", "Obs Nearest Gann", "Obs Bull OB", "Obs Bear OB",
            "15M Buy-side Liquidity", "15M Sell-side Liquidity",
            "1H Buy-side Liquidity", "1H Sell-side Liquidity",
        ] if c in result.columns]
        if obs_cols and not result.empty:
            obs_view = result[obs_cols].copy()
            if "Chart Observation" in obs_view.columns:
                obs_view["Chart Observation"] = obs_view["Chart Observation"].fillna("NO DATA")
            ready_count = int(
                result.get("Chart Observation", pd.Series(index=result.index, dtype=object))
                .fillna("NO DATA").astype(str).ne("NO DATA").sum()
            )
            st.caption(
                f"Observation ready: {ready_count}/{len(result)} symbols • Uses completed 15M candles • "
                "Informational only; does not modify Final Signal or Action Signal."
            )
            _show_blink_score_table(obs_view.head(300), score_col="Obs Bias", threshold=999)
        else:
            st.info("Chart Observation columns are not present in scan results. Confirm this updated scanner module is the one imported by app.py, then run a fresh scan.")

        _render_strategy_shortlist(result)

        # New additive gallery: all stocks with a current Gann 90°/180° rejection.
        _render_gann_rejection_gallery(result)

        with st.expander("🔎 ADVANCED REPORTS — LIQUIDITY, SWEEPS, AI, BIG MOVE & AGENT DETAILS", expanded=False):
            candle_count, scan_count, memory_symbols = _memory_stats()
            mem_cols = st.columns(3)
            mem_cols[0].metric("SQLite Candles", f"{candle_count:,}")
            mem_cols[1].metric("Saved Scan Rows", f"{scan_count:,}")
            mem_cols[2].metric("Memory Symbols", f"{memory_symbols:,}")
            st.caption(f"Local SQLite candle database: {MEMORY_DB_PATH.name} • Host persistence depends on the deployment disk • Auto Scan: {'ON' if st.session_state.get('ma_auto_scan', False) else 'OFF'} (weekdays 09:15–15:30 IST)")
            st.caption(
                f"Last scan: {info.get('universe', '')} • scanner.py symbols {info.get('source_symbols', '')} "
                f"• unique Yahoo tickers {info.get('unique_tickers', len(result))} "
                f"• batches {info.get('batches', '')} • {info.get('completed_at', '')}"
            )

            st.subheader("🧭 STAGE-2 — COMMON INDICATOR STRICT GATE")
            common_cols = [
                "Symbol", "Final Signal", "Common Signal", "Common Gate Status",
                "1H Common Trend", "15M Common Structure", "15M Common Trend",
                "5M EMA Alignment", "5M Liquidity Sweep", "5M RSI 14",
                "5M ATR 14", "5M Volume SMA20", "5M RVOL SMA20",
                "Entry Price", "Stop Loss", "Target 1", "Target 2", "Target 3",
                "Common Buy Watch", "Common Sell Watch", "Common Failed Checks",
                "1H→5M Signal", "1H→5M Confirmation", "1H→5M Reason",
            ]
            common_cols = [c for c in common_cols if c in result.columns]
            common_report = result[common_cols].copy()
            common_report = common_report.sort_values(
                [c for c in ("Common Gate Status", "Common Signal", "Best Stock Score") if c in common_report.columns],
                ascending=[False, True, False][:len([c for c in ("Common Gate Status", "Common Signal", "Best Stock Score") if c in common_report.columns])] if common_report.columns.size else True,
            ) if not common_report.empty else common_report
            common_counts = result.get("Common Signal", pd.Series("WAIT", index=result.index)).fillna("WAIT").value_counts()
            common_metrics = st.columns(4)
            common_metrics[0].metric("Common BUY", int(common_counts.get("BUY", 0)))
            common_metrics[1].metric("Common SELL", int(common_counts.get("SELL", 0)))
            common_metrics[2].metric("BUY WATCH", int((result.get("Common Buy Watch", pd.Series(index=result.index, dtype=str)) != "NO").sum()))
            common_metrics[3].metric("SELL WATCH", int((result.get("Common Sell Watch", pd.Series(index=result.index, dtype=str)) != "NO").sum()))
            st.caption("Common Engine is an additional strict gate. A confirmed Final BUY/SELL still needs both this gate and the existing 1H liquidity + next completed 5M confirmation. WATCH is provisional, not an entry.")
            st.dataframe(common_report.head(300), hide_index=True, **_stretch())

            st.subheader("⚡ EARLY DIRECTIONAL PRE-MOVE — UP / DOWN")
            pre_watch = result[
                result["Directional Pre-Move"].isin(["UP PRE-MOVE WATCH", "DOWN PRE-MOVE WATCH"])
                & result["Pre-Move Direction"].isin(["UP", "DOWN"])
                & (result["Pre-Move 15M Alignment"] != "NOT ALIGNED")
            ].copy()
            pre_watch_cols = [
                "Symbol", "Directional Pre-Move", "Pre-Move Direction",
                "UP Pre-Move Score", "DOWN Pre-Move Score",
                "Pre-Move Volume Build %", "Pre-Move Compression",
                "Pre-Move 15M Alignment", "Market Regime", "Signal Time (IST)",
                "Last Price", "Pre-Move Reason",
            ]
            if not pre_watch.empty:
                pre_watch = pre_watch.sort_values(
                    ["Pre-Move 15M Alignment", "UP Pre-Move Score", "DOWN Pre-Move Score"],
                    ascending=[True, False, False],
                )
                st.dataframe(pre_watch[pre_watch_cols], hide_index=True, **_stretch())
            else:
                st.caption("No directional pre-move watch currently meets the setup threshold.")

            with st.container():
                st.subheader("Data Quality + Market Regime checks")
                st.write(
                    "Data Quality checks the 5M/15M/1H OHLCV frames, minimum candle count, "
                    "invalid prices/volume, duplicate timestamps and intraday staleness. "
                    "Market Regime is descriptive context only; it does not force BUY/SELL."
                )
                quality_cols = ["Symbol", "Data Quality", "Data Quality Reason", "Market Regime", "Regime Strength", "Regime ADX", "Regime ATR %", "Regime BB Width %"]
                st.dataframe(result[quality_cols].head(100), hide_index=True, **_stretch())

            # Restore the previously trained model once per Streamlit session.
            if not st.session_state.get("ma_real_ai_model"):
                _persisted = _load_persisted_ai_brain()
                if _persisted:
                    st.session_state["ma_real_ai_model"] = _persisted

            # Real AI Brain training uses saved, completed 5M candles and chronological holdout.
            st.subheader("🧠 REAL AI BRAIN — Hybrid ML")
            ai_col1, ai_col2 = st.columns(2)
            with ai_col1:
                train_ai_now = st.button("🧠 TRAIN / REFRESH REAL AI BRAIN", key="ma_train_real_ai")
            with ai_col2:
                ai_bundle = st.session_state.get("ma_real_ai_model")
                if ai_bundle:
                    wf_score = ai_bundle["metrics"].get("walk_forward_balanced_accuracy")
                    st.metric("AI Walk-Forward Balanced Accuracy", f"{wf_score*100:.1f}%" if wf_score is not None else "NOT AVAILABLE")
                else:
                    st.metric("AI Model", "NOT TRAINED")
            if train_ai_now:
                with st.spinner("Training ML Brain from saved completed 5M candles..."):
                    trained_bundle, train_error = _train_real_ai_brain(force=True)
                if trained_bundle:
                    st.session_state["ma_real_ai_model"] = trained_bundle
                    st.session_state["ma_real_ai_train_error"] = None
                    st.success(
                        f"AI Brain trained: {trained_bundle['metrics']['samples']:,} samples • "
                        f"walk-forward balanced accuracy "
                        f"{trained_bundle['metrics']['walk_forward_balanced_accuracy']*100:.1f}% "
                        f"({trained_bundle['metrics']['walk_forward_folds']} folds) • trained {trained_bundle['metrics']['trained_at']}"
                        if trained_bundle['metrics']['walk_forward_balanced_accuracy'] is not None else
                        f"walk-forward validation unavailable; holdout balanced accuracy {trained_bundle['metrics']['balanced_accuracy']*100:.1f}% • trained {trained_bundle['metrics']['trained_at']}"
                    )
                else:
                    st.session_state["ma_real_ai_train_error"] = train_error
                    st.error(f"AI retraining failed; the previous model is kept. Reason: {train_error}")
            ai_bundle = st.session_state.get("ma_real_ai_model")
            if ai_bundle:
                wf_value = ai_bundle["metrics"].get("walk_forward_balanced_accuracy")
                wf_text = f"walk-forward balanced accuracy {wf_value*100:.1f}%" if wf_value is not None else "walk-forward balanced accuracy NOT AVAILABLE"
                st.caption(
                    f"Chronological 80/20 holdout + {ai_bundle['metrics'].get('walk_forward_folds', 0)} expanding walk-forward folds • "
                    f"{ai_bundle['metrics']['train_samples']:,} train / {ai_bundle['metrics']['test_samples']:,} holdout • "
                    f"holdout balanced accuracy {ai_bundle['metrics']['balanced_accuracy']*100:.1f}% • {wf_text}. "
                    "Targets: next 3 completed 5M candles within the same session; deadband is max(0.10%, 0.8× ATR% × √3). RF vote fractions are uncalibrated model estimates, not probabilities, true odds or a guaranteed win rate."
                )
                ai_apply_sig = (st.session_state.get("ma_scan_job_id"), ai_bundle.get("metrics", {}).get("trained_at"), len(result))
                if st.session_state.get("ma_ai_apply_sig") != ai_apply_sig:
                    result = _apply_real_ai_brain(result)
                    st.session_state["multi_agent_results"] = result
                    st.session_state["multi_agent_csv"] = result.to_csv(index=False).encode("utf-8-sig")
                    st.session_state["ma_ai_apply_sig"] = ai_apply_sig
                else:
                    result = st.session_state.get("multi_agent_results", result)
                ai_cols = ["Symbol", "AI Direction", "AI Up Model Estimate %", "AI Down Model Estimate %",
                           "AI Sideways Model Estimate %", "AI Brain Signal", "Final Signal"]
                st.dataframe(result[ai_cols].head(30), hide_index=True, **_stretch())
            else:
                # Ensure the report schema is stable even before 500 labelled samples exist.
                ai_apply_sig = (st.session_state.get("ma_scan_job_id"), "none", len(result))
                if st.session_state.get("ma_ai_apply_sig") != ai_apply_sig:
                    result = _apply_real_ai_brain(result)
                    st.session_state["multi_agent_results"] = result
                    st.session_state["multi_agent_csv"] = result.to_csv(index=False).encode("utf-8-sig")
                    st.session_state["ma_ai_apply_sig"] = ai_apply_sig
                else:
                    result = st.session_state.get("multi_agent_results", result)
                st.warning(
                    "Real AI Brain is not active: " +
                    str(st.session_state.get("ma_real_ai_train_error") or "training data not available") +
                    " Collect more completed 5M candle history and press TRAIN / REFRESH."
                )

            # NIFTY market direction filter: display only confirmed stock signals that
            # agree with the fully aligned NIFTY 5M + 15M + 1H trend. The unfiltered
            # scanner result remains in session_state for audit/history/model training.
            _nifty_sig = str(st.session_state.get("ma_scan_job_id", ""))
            if st.session_state.get("ma_nifty_context_sig") != _nifty_sig:
                with st.spinner("Checking NIFTY 5M / 15M / 1H market direction..."):
                    _nifty_ctx = _nifty_market_context()
                st.session_state["ma_nifty_market_context"] = _nifty_ctx
                st.session_state["ma_nifty_context_sig"] = _nifty_sig
            else:
                _nifty_ctx = st.session_state.get("ma_nifty_market_context", {"5M":"NO DATA", "15M":"NO DATA", "1H":"NO DATA", "Final":"NO DATA", "Reason":"NIFTY context unavailable"})
            _nifty_metrics = st.columns(4)
            _nifty_metrics[0].metric("NIFTY 5M", _nifty_ctx.get("5M", "NO DATA"))
            _nifty_metrics[1].metric("NIFTY 15M", _nifty_ctx.get("15M", "NO DATA"))
            _nifty_metrics[2].metric("NIFTY 1H", _nifty_ctx.get("1H", "NO DATA"))
            _nifty_metrics[3].metric("NIFTY FINAL", _nifty_ctx.get("Final", "NO DATA"))
            st.caption("NIFTY filter: " + str(_nifty_ctx.get("Reason", "")))
            _all_scanner_rows = result.copy()
            result = _apply_nifty_market_filter(_all_scanner_rows, _nifty_ctx)
            st.session_state["ma_nifty_filtered_count"] = len(result)
            st.session_state["ma_nifty_source_count"] = len(_all_scanner_rows)
            # Keep downloadable CSV aligned with the visible BUY/SELL-only report.
            st.session_state["multi_agent_csv"] = result.to_csv(index=False).encode("utf-8-sig")
            if result.empty:
                st.warning("NIFTY filter ప్రకారం ప్రస్తుతం matching confirmed BUY/SELL stocks లేవు. Counter-trend stocks (ఉదా: NIFTY DOWN + TCS UP) report నుంచి hide చేయబడ్డాయి.")

            # AI TOTAL REPORT — top five across all current scanner report layers.
            st.subheader("🏆 AI TOTAL REPORT — BEST 5 STOCKS")
            ai_top5_view = _build_ai_total_top5(result, limit=5)
            if not ai_top5_view.empty:
                display_cols = [
                    "AI Total Rank", "Symbol", "AI Total Score /100", "AI Report Direction",
                    "AI Report Status", "AI Model Status", "AI Direction",
                    "Best Stock Score", "Confirmation Strength %", "20M Pre-Move Score",
                    "Direction Score", "Final Signal", "Action Signal", "Common Gate Status",
                    "1H→5M Confirmation", "Last Price", "Entry Price", "Stop Loss",
                    "Target 1", "Signal Time (IST)",
                ]
                display_cols = [c for c in display_cols if c in ai_top5_view.columns]
                st.dataframe(ai_top5_view[display_cols], hide_index=True, **_stretch())
                if not ai_top5_view["AI Model Status"].astype(str).str.upper().eq("TRAINED").all():
                    st.info(
                        "REAL AI BRAIN is NOT TRAINED for every row. This Top 5 is a transparent "
                        "technical multi-agent composite ranking; AI model estimates are not invented. "
                        "Train the model after enough completed 5M candle history is saved."
                    )
                st.caption(
                    "AI Total Score /100 is a ranking score, not a probability or guaranteed return. "
                    "This report is read-only and does not modify Final Signal, Action Signal, entry or stop."
                )
            else:
                st.info("Valid scanner rows లేవు. Scan complete అయ్యాక AI Total Best 5 report కనిపిస్తుంది.")

            # The worker captures each healthy batch. Only run a final capture on the
            # scan-completion turn; widget reruns must not rebuild event ledgers.
            try:
                if run_scan_now and not restored_from_db:
                    _capture_job = _scan_job_get(st.session_state.get("ma_scan_job_id"))
                    _capture_reference = (
                        _as_ist_timestamp(_capture_job.get("updated_at"))
                        if _capture_job else pd.Timestamp.now(tz=IST)
                    )
                    _cap = _capture_all_dashboard_events(result, reference_time=_capture_reference)
                    _n = lambda k: _cap.get(k) if isinstance(_cap.get(k), int) else 0
                    new_events, new_liquidity_events, new_volume_events = _n('signals'), _n('liquidity_sweeps'), _n('big_volume')
                    if new_events:
                        st.caption(f"Live Dashboard: {new_events} new signal event(s) saved to SQLite.")
                    if new_liquidity_events:
                        st.caption(f"Live Dashboard: {new_liquidity_events} new liquidity/sweep event(s) saved to SQLite.")
                    if new_volume_events:
                        st.caption(f"Live Dashboard: {new_volume_events} new high-volume event(s) saved to SQLite.")
            except Exception as event_exc:
                st.warning(f"Live signal event save issue: {event_exc}")

            # Additive early signal report; does not alter existing BUY/SELL or Action Signal fields.
            st.subheader("⚡ EARLY SIGNAL DECISION — BEFORE MOVE + FALSE-SIGNAL FILTER")
            early_decision_cols = [c for c in [
                "Symbol", "Last Price", "Early Signal", "Early Direction", "Early Evidence Score",
                "Early Confirmation", "Early Signal Time (IST)", "20M Status", "20M Direction",
                "20M Pre-Move Score", "Directional Pre-Move", "Pre-Move Direction",
                "Pre-Move 15M Alignment", "5M", "15M", "1H", "Market Regime", "Early Signal Reason",
            ] if c in result.columns]
            early_decision_view = result[result["Early Signal"].astype(str).str.startswith((
                "EARLY WATCH", "BREAKOUT CONFIRMED", "WAIT — 1M/5M CONFLICT",
                "WAIT — 15M NOT ALIGNED", "WAIT — 1H CONFLICT"
            ))].copy()
            if not early_decision_view.empty:
                early_decision_view = early_decision_view.sort_values(
                    ["Early Evidence Score", "20M Pre-Move Score"], ascending=[False, False]
                )
                st.dataframe(early_decision_view[early_decision_cols].head(200), hide_index=True, height=360, **_stretch())
            else:
                st.info("ప్రస్తుతం 1M/5M ముందస్తు setup + 15M దిశ సరిపోలిన signal లేదు. WAIT అనేది కూడా valid result.")
            st.caption("Early Evidence Score is a screening score, not a probability. 1M/5M signals are WATCH only until confirmation; breakout needs retest/continuation checks. Legacy Final Signal and Action Signal remain unchanged.")

            big_move_tab, liquidity_tab = st.tabs(["🚀 BIG MOVE STOCKS", "💧 LIQUIDITY SIGNALS"])

            with big_move_tab:
                st.subheader("🚀 BIG MOVE STOCKS — PRE-BIG / BREAKOUT / FALSE BREAKOUT")
                advanced_cols = [c for c in [
                    "Symbol", "Last Price", "Advanced Big Move", "Big Move Direction", "Big Move Score",
                    "False Breakout Risk", "Breakout Retest Status", "5M Retest Check", "15M Trend Check",
                    "Momentum Continuation", "Big Move Range High", "Big Move Range Low",
                    "Big Move RVOL", "Big Move Reason", "Entry Price", "Stop Loss", "Target Price",
                    "AMD Stage", "AMD Signal", "AMD Base High", "AMD Base Low", "AMD RVOL", "AMD Reason",
                ] if c in result.columns]
                big_move_statuses = [
                    "PRE-BIG WATCH", "BREAKOUT DETECTED", "BREAKDOWN DETECTED", "RETEST WAITING",
                    "BUY CONFIRMED", "SELL CONFIRMED", "RETEST HELD — 15M WAIT",
                    "RETEST REJECTED — 15M WAIT", "FALSE BREAKOUT RISK", "WAIT — SESSION WARM-UP",
                ]
                big_move_mask = result.get("Advanced Big Move", pd.Series(index=result.index, dtype=str)).isin(big_move_statuses)
                amd_mask = result.get("AMD Stage", pd.Series("NO AMD SETUP", index=result.index)).astype(str).ne("NO AMD SETUP")
                advanced_view = result.loc[big_move_mask | amd_mask].copy()
                if not advanced_view.empty:
                    advanced_view = advanced_view.sort_values("Big Move Score", ascending=False)
                    st.dataframe(advanced_view[advanced_cols], hide_index=True, height=440, **_stretch())
                else:
                    st.info("No advanced Big Move setup currently meets the screening conditions. WAIT is valid; no signal is forced.")
                st.caption("Big Move Score is a rule-based screening score, not a probability or guaranteed return. AMD Stage is a rule-based OHLCV approximation, not proof of institutional orders. Validate entries with historical trade backtesting.")

            with liquidity_tab:
                st.subheader("💧 BUY / SELL LIQUIDITY + SWEEP SIGNALS")
                liquidity_time_cols = [
                    "Symbol", "Last Price", "Buy-side Liquidity", "Buy-side Liquidity Time (IST)",
                    "Sell-side Liquidity", "Sell-side Liquidity Time (IST)",
                    "Upside Sweep", "Upside Sweep Time (IST)",
                    "Downside Sweep", "Downside Sweep Time (IST)", "Liquidity Sweep Detail",
                    "5M Buy-side Liquidity", "5M Buy-side Liquidity Time (IST)",
                    "5M Sell-side Liquidity", "5M Sell-side Liquidity Time (IST)",
                    "5M Upside Sweep", "5M Upside Sweep Time (IST)",
                    "5M Downside Sweep", "5M Downside Sweep Time (IST)",
                    "15M Buy-side Liquidity", "15M Buy-side Liquidity Time (IST)",
                    "15M Sell-side Liquidity", "15M Sell-side Liquidity Time (IST)",
                    "15M Upside Sweep", "15M Upside Sweep Time (IST)",
                    "15M Downside Sweep", "15M Downside Sweep Time (IST)",
                    "1H Buy-side Liquidity", "1H Buy-side Liquidity Time (IST)",
                    "1H Sell-side Liquidity", "1H Sell-side Liquidity Time (IST)",
                    "1H Upside Sweep", "1H Upside Sweep Time (IST)",
                    "1H Downside Sweep", "1H Downside Sweep Time (IST)",
                    "1H→5M Liquidity Setup", "1H→5M Early Signal", "1H→5M Early Signal Time (IST)",
                    "1H→5M Early Sweep Side", "1H→5M Signal", "1H→5M Confirmation",
                    "1H→5M Buy-side Level", "1H→5M Sell-side Level",
                    "1H→5M Buy-side Level Time (IST)", "1H→5M Sell-side Level Time (IST)",
                    "1H→5M Liquidity Level Time (IST)",
                    "1H→5M Sweep Candle Time (IST)", "1H→5M Confirm Candle Time (IST)",
                    "1H→5M Liquidity Strength Score", "1H→5M Liquidity Strength Grade",
                    "1H→5M Near Touch Count", "1H→5M Small Near Count", "1H→5M Large Near Count",
                    "1H→5M Reversal ATR Distance", "1H→5M Reversal Speed Grade",
                    "1H→5M Confirm RVOL", "1H→5M Confirm Open", "1H→5M Confirm High",
                    "1H→5M Confirm Low", "1H→5M Confirm Close", "1H→5M Reason",
                ]
                liquidity_time_cols = [c for c in liquidity_time_cols if c in result.columns]
                has_level = pd.Series(False, index=result.index)
                for col in ("Buy-side Liquidity", "Sell-side Liquidity", "5M Buy-side Liquidity",
                            "5M Sell-side Liquidity", "15M Buy-side Liquidity", "15M Sell-side Liquidity",
                            "1H Buy-side Liquidity", "1H Sell-side Liquidity"):
                    if col in result.columns:
                        has_level |= pd.to_numeric(result[col], errors="coerce").notna()
                has_sweep = (
                    result.get("Upside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("Downside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("15M Upside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("15M Downside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("5M Upside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("5M Downside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("1H Upside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                    | result.get("1H Downside Sweep", pd.Series("NO", index=result.index)).eq("YES")
                )
                liquidity_panel = result.loc[has_level | has_sweep, liquidity_time_cols].copy()
                if not liquidity_panel.empty:
                    st.dataframe(liquidity_panel, hide_index=True, height=440, **_stretch())
                else:
                    st.info("ప్రస్తుతం completed candles ఆధారంగా confirmed liquidity levels / sweep signals లేవు. Signal లేనప్పుడు కల్పిత data చూపించము.")
                st.caption("1H swing highs/lows define liquidity. EARLY signal time = exact completed 5M sweep candle close (IST); next 5M candle confirmation time is shown separately. Early sweep is a watch alert, not a guaranteed entry.")

            # 18th Agent report: rank only qualified, actionable stocks.
            st.subheader("🏆 BEST PERFORMANCE STOCKS — 18th Ranking Analyst")
            min_best_score = st.selectbox(
                "Minimum Best Stock Score", [75, 80, 85, 90], index=0, key="ma_best_min_score"
            )
            best_cols = [
                "Symbol", "NIFTY Final Trend", "NIFTY Match Status", "NIFTY Filter Signal", "Best Stock Side", "Final Signal", "Action Signal", "Breakout Signal", "Best Stock Score",
                "Best Stock Grade", "Entry Price", "Stop Loss", "Last Price",
                "Signal Time (IST)", "5M", "15M", "1H",
                "Best Stock Reason",
            ]
            best = result[
                (result["Best Stock Filter"] == "PASS")
                & (result["Best Stock Score"] >= int(min_best_score))
            ].copy()
            if not best.empty:
                best = best.sort_values(
                    ["Best Stock Score", "Confirmation Strength %"], ascending=[False, False]
                ).head(10)
                _show_blink_score_table(best[best_cols], score_col="Best Stock Score", threshold=80)
                st.caption(f"Showing top {len(best)} qualified stocks. Score threshold: {min_best_score}/100.")
            else:
                st.info(
                    f"No stock passed {min_best_score}/100 with aligned 5M, 15M and 1H signals. "
                    "The analyst will not force a BUY/SELL recommendation."
                )

            # Data coverage is shown separately from the final signal count.
            coverage_cols = st.columns(5)
            coverage_cols[0].metric("Rows attempted", len(result))
            for col, tf in zip(coverage_cols[1:4], ("5M", "15M", "1H")):
                col.metric(f"{tf} valid data", int((result[f"{tf} Candles"] >= 30).sum()))
            coverage_cols[4].metric("20M data", int((result["20M Status"] != "NO DATA").sum()))

            counts = result["Final Signal"].value_counts()
            watch_counts = result.get("Early Watch Signal", pd.Series("WAIT", index=result.index)).value_counts()
            metric_cols = st.columns(6)
            metric_cols[0].metric("CONFIRMED BUY", int(counts.get("BUY", 0)))
            metric_cols[1].metric("CONFIRMED SELL", int(counts.get("SELL", 0)))
            metric_cols[2].metric("PRE-BIG BUY WATCH", int(watch_counts.get("PRE-BIG BUY", 0)))
            metric_cols[3].metric("PRE-BIG SELL WATCH", int(watch_counts.get("PRE-BIG SELL", 0)))
            metric_cols[4].metric("WAIT", int(counts.get("WAIT", 0)))
            metric_cols[5].metric("NO DATA", int(counts.get("NO DATA", 0)))

            filter_col1, filter_col2 = st.columns(2)
            with filter_col1:
                signal_filter = st.selectbox(
                    "Show technical signals", ["ALL", "BUY", "SELL", "PRE-BIG BUY", "PRE-BIG SELL", "WAIT", "NO DATA"],
                    key="ma_filter",
                )
            with filter_col2:
                early_filter = st.selectbox(
                    "20M Early Movement / Liquidity",
                    [
                        "ALL", "WATCH", "CONFIRMED BREAKOUT", "WAIT", "NO DATA",
                        "BUY LIQUIDITY", "SELL LIQUIDITY", "SWEEP UP", "SWEEP DOWN",
                        "BREAKOUT", "BREAKDOWN", "ACTION BUY", "ACTION SELL",
                    ],
                    key="ma_early_filter",
                )
            if signal_filter in ("PRE-BIG BUY", "PRE-BIG SELL"):
                view = result[result.get("Early Watch Signal", pd.Series("WAIT", index=result.index)) == signal_filter]
            else:
                view = result if signal_filter == "ALL" else result[result["Final Signal"] == signal_filter]

            # Liquidity filters use the completed 15M candle as the common reference.
            # Buy-side liquidity is above prior highs; sell-side liquidity is below prior lows.
            # Sweep UP means buy-side liquidity was taken and price closed back below.
            # Sweep DOWN means sell-side liquidity was taken and price closed back above.
            if early_filter in ("WATCH", "CONFIRMED BREAKOUT", "WAIT", "NO DATA"):
                view = view[view["20M Status"] == early_filter]
            elif early_filter == "BUY LIQUIDITY":
                view = view[view["15M Buy-side Liquidity"].notna()]
            elif early_filter == "SELL LIQUIDITY":
                view = view[view["15M Sell-side Liquidity"].notna()]
            elif early_filter == "SWEEP UP":
                view = view[view["15M Upside Sweep"] == "YES"]
            elif early_filter == "SWEEP DOWN":
                view = view[view["15M Downside Sweep"] == "YES"]
            elif early_filter in ("BREAKOUT", "BREAKDOWN"):
                view = view[view["Breakout Signal"] == early_filter]
            elif early_filter == "ACTION BUY":
                view = view[view["Action Signal"].astype(str).str.upper().str.startswith("BUY")]
            elif early_filter == "ACTION SELL":
                view = view[view["Action Signal"].astype(str).str.upper().str.startswith("SELL")]

            view = view.sort_values(["20M Pre-Move Score", "Confirmation Strength %"], ascending=[False, False])
            summary_cols = [
                "Symbol", "NIFTY Final Trend", "NIFTY 5M Direction", "NIFTY 15M Direction", "NIFTY 1H Direction", "NIFTY Match Status", "NIFTY Filter Signal", "Final Signal", "Early Watch Signal", "Early Watch Only", "Action Signal", "Breakout Signal", "Multi-TF Breakout", "5M Breakout", "15M Breakout", "1H Breakout", "Breakout Retest", "Breakout Level", "Breakdown Level", "Breakout Reason", "Equal High Liquidity", "Equal Low Liquidity", "Direction Movement", "Signal Time (IST)",
                "5M Candle Close (IST)", "15M Candle Close (IST)", "1H Candle Close (IST)",
                "Entry Price", "Stop Loss", "15M ATR", "5M ATR 14",
                "5M ATR Stop Alternative (Research)", "5M ATR Stop Distance % (Research)",
                "15M ATR Stop Distance % (Active)",
                "Confirmation Strength %", "Consensus Score",
                "Buy-side Liquidity", "Buy-side Liquidity Time (IST)", "Sell-side Liquidity", "Sell-side Liquidity Time (IST)", "Upside Sweep", "Upside Sweep Time (IST)", "Downside Sweep", "Downside Sweep Time (IST)", "Liquidity Sweep Detail",
                "5M Buy-side Liquidity", "5M Buy-side Liquidity Time (IST)", "5M Sell-side Liquidity", "5M Sell-side Liquidity Time (IST)", "5M Upside Sweep", "5M Upside Sweep Time (IST)", "5M Downside Sweep", "5M Downside Sweep Time (IST)",
                "15M Buy-side Liquidity", "15M Buy-side Liquidity Time (IST)", "15M Sell-side Liquidity", "15M Sell-side Liquidity Time (IST)", "15M Upside Sweep", "15M Upside Sweep Time (IST)", "15M Downside Sweep", "15M Downside Sweep Time (IST)",
                "1H Buy-side Liquidity", "1H Buy-side Liquidity Time (IST)", "1H Sell-side Liquidity", "1H Sell-side Liquidity Time (IST)", "1H Upside Sweep", "1H Upside Sweep Time (IST)", "1H Downside Sweep", "1H Downside Sweep Time (IST)",
                "1H→5M Liquidity Setup", "1H→5M Early Signal", "1H→5M Early Signal Time (IST)",
                "1H→5M Early Sweep Side", "1H→5M Signal", "1H→5M Confirmation",
                "1H→5M Liquidity Strength Grade", "1H→5M Reversal Speed Grade",
                "1H→5M Buy-side Level", "1H→5M Sell-side Level",
                "1H→5M Buy-side Level Time (IST)", "1H→5M Sell-side Level Time (IST)",
                "1H→5M Liquidity Level Time (IST)",
                "1H→5M Sweep Candle Time (IST)", "1H→5M Confirm Candle Time (IST)",
                "1H→5M Confirm RVOL", "1H→5M Confirm Open", "1H→5M Confirm High",
                "1H→5M Confirm Low", "1H→5M Confirm Close", "1H→5M Reason",
                "AI Direction", "AI Up Model Estimate %", "AI Down Model Estimate %",
                "AI Sideways Model Estimate %", "AI Brain Signal", "AI Model Status",
                "Advanced Big Move", "Big Move Direction", "Big Move Score", "False Breakout Risk",
                "Early Compression Status", "Early Compression Direction", "Early Compression Score",
                "Early Compression %", "Early Compression Volume Build", "Early Compression Signal Time (IST)",
                "Early Compression Reason", "Impulse Status", "Impulse Direction", "Impulse Score",
                "Impulse ATR Move", "Impulse Efficiency", "Impulse RVOL", "Impulse Stage", "Impulse Base Break",
                "Impulse Signal Time (IST)", "Impulse Reason", "Extended Move Warning", "Extended Move Reason",
                "Breakout Retest Status", "5M Retest Check", "15M Trend Check", "Momentum Continuation", "Big Move Range High",
                "Big Move Range Low", "Big Move RVOL", "Big Move Reason",
                "AMD Stage", "AMD Signal", "AMD Base High", "AMD Base Low", "AMD RVOL", "AMD Reason", "Target Price",
                "18th Agent", "Best Stock Score", "Best Stock Side", "Best Stock Grade",
                "Best Stock Filter", "Best Stock Reason",
                "Early Signal", "Early Direction", "Early Evidence Score", "Early Confirmation",
                "Early Signal Time (IST)", "1M Candle Close (IST)", "Early Signal Reason",
                "20M Status", "20M Direction", "20M Pre-Move Score", "20M Range High", "20M Range Low",
                "20M Range %", "20M RVOL", "20M Pressure %", "20M Last Close", "20M Reason",
                "5M", "15M", "1H", "5M Score", "15M Score", "1H Score",
                "5M Candles", "15M Candles", "1H Candles", "Last Price", "15M RSI",
                "News Agent", "News Score", "News Reason", "Errors",
            ]
            st.subheader("🚀 EARLY BIG MOVE CATCHER — 5M Compression + Volume Build-up")
            st.caption(f"{int(result.get('Symbol', pd.Series(dtype=str)).nunique()):,} unique scanned symbols: 13 completed 5M candles today (12-bar base + 1 completed trigger candle), rising volume and directional bias; breakout is confirmed only after a completed candle closes beyond the range with strong body and RVOL.")
            prebig_view = result[result["PRE-BIG Status"].isin([
                "PRE-BIG BULLISH WATCH", "PRE-BIG BEARISH WATCH",
                "BULLISH BREAKOUT CONFIRMED", "BEARISH BREAKDOWN CONFIRMED",
            ])].copy()
            if not prebig_view.empty:
                prebig_view = prebig_view.sort_values(["PRE-BIG Score", "PRE-BIG RVOL"], ascending=[False, False])
                prebig_cols = ["Symbol", "PRE-BIG Status", "PRE-BIG Direction", "PRE-BIG Score",
                               "PRE-BIG Candles", "PRE-BIG Range High", "PRE-BIG Range Low",
                               "PRE-BIG Range Width %", "PRE-BIG Volume Build %", "PRE-BIG RVOL",
                               "PRE-BIG Trigger", "Last Price", "5M", "15M", "1H", "PRE-BIG Reason"]
                _show_blink_score_table(prebig_view[prebig_cols], score_col="PRE-BIG Score", threshold=80)
            else:
                st.info("No 5M PRE-BIG setup currently meets the compression + volume + direction rules. This is preferable to forcing a signal.")

            st.subheader("🐢 SLOW PRICE + INCREASING VOLUME STOCKS")
            slow_view = result[result["Slow Volume Status"].isin([
                "SLOW PRICE + VOLUME WATCH", "UP CONFIRMED", "DOWN CONFIRMED"
            ])].copy()
            if not slow_view.empty:
                slow_view = slow_view.sort_values(["Slow Volume Status", "Slow Volume Build %"], ascending=[True, False])
                slow_cols = ["Symbol", "Slow Volume Status", "Slow Volume Direction",
                             "Slow Volume Build %", "Slow Volume RVOL", "Slow Price Range %",
                             "Slow Volume Signal Time (IST)", "Last Price", "15M", "Slow Volume Reason"]
                slow_cols = [c for c in slow_cols if c in slow_view.columns]
                st.dataframe(slow_view[slow_cols].head(200), hide_index=True, **_stretch())
            else:
                st.info("ప్రస్తుతం price compression + increasing volume ఉన్న qualifying stocks లేవు.")
            st.caption("WATCH అంటే direction నిర్ధారణ కాలేదు. UP/DOWN CONFIRMED కోసం completed 5M breakout, strong candle/RVOL మరియు 15M trend alignment అవసరం.")

            summary_cols = [c for c in summary_cols if c in view.columns]
            st.caption(f"Showing top 300 of {len(view):,} rows in the main table. Full results remain available in CSV/Excel.")
            _show_blink_score_table(view[summary_cols].head(300), score_col="Best Stock Score", threshold=80)

            st.caption("CSV/Excel include all 51 timeframe-agent outputs, the Real AI Brain fields and the 18th Best Stock Analyst report and each agent reason. 5M PRE-BIG fields are calculated in the core scan; 20M early-movement fields need the optional 1M scan.")
            st.caption("Signal Time = latest completed 15M candle close (IST). Entry = 5M confirmation close. Active Stop Loss remains 1.5 × 15M ATR. The 5M ATR stop is displayed as a research-only alternative; it does not change live stop/target or event-ledger calculations.")

    file_stamp = info.get("file_stamp", datetime.now(IST).strftime("%Y%m%d_%H%M%S"))
    if st.session_state.get("multi_agent_csv"):
        st.download_button(
            "⬇️ Download Full CSV", st.session_state["multi_agent_csv"],
            file_name=f"multi_agent_full_scan_{file_stamp}.csv",
            mime="text/csv", key="ma_csv",
        )
    if st.button("📊 Prepare Excel (takes time)", key="ma_prep_xlsx"):
        with st.spinner("Building full Excel workbook..."):
            xlsx_bytes, xlsx_error = _build_excel(result, datetime.now(IST))
        st.session_state["multi_agent_xlsx"] = xlsx_bytes
        st.session_state["multi_agent_xlsx_error"] = xlsx_error
        if xlsx_bytes:
            st.success("Excel workbook is ready. Use the Download Full Excel button below.")

    if st.session_state.get("multi_agent_xlsx"):
        st.download_button(
            "⬇️ Download Full Excel", st.session_state["multi_agent_xlsx"],
            file_name=f"multi_agent_full_scan_{file_stamp}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="ma_xlsx",
        )
    elif st.session_state.get("multi_agent_xlsx_error"):
        st.info(f"Excel export unavailable: {st.session_state['multi_agent_xlsx_error']}")

    incomplete = result[
        (result["5M Candles"] < 30) | (result["15M Candles"] < 30) | (result["1H Candles"] < 30)
    ]
    if not incomplete.empty:
        with st.expander(f"Missing / insufficient timeframe data ({len(incomplete)} stocks)"):
            st.dataframe(
                incomplete[["Symbol", "Yahoo Symbol", "5M Candles", "15M Candles", "1H Candles", "Errors"]],
                hide_index=True, **_stretch(),
            )

    with st.expander("17 Agents + Real AI Brain — logic and limitations"):
        st.write(
            "The first 17 agents are deterministic OHLCV rule engines on 5M, 15M and 1H candles; the partial final 15-minute 60M bar is excluded. "
            "The Real AI Brain is a separate supervised RandomForest model trained from saved 5M candles; "
            "it predicts the next 3-candle direction using a purged chronological holdout. "
            "Its class vote fractions are uncalibrated model estimates, not calibrated probabilities. "
            "The 18th Best Stock Analyst ranks actionable signals using timeframe alignment, "
            "agent agreement, volume, structure and OHLCV volume/structure context. It is a transparent "
            "screening score, not a probability or an independent AI language model. News is a separate keyword-based "
            "headline context check, not a standalone trade signal. Chart Pattern uses OHLCV, "
            "not chart screenshots. Signals are screening outputs, not guaranteed entries."
        )
        st.dataframe(pd.DataFrame({"Agent": AGENT_NAMES}), hide_index=True, **_stretch())
