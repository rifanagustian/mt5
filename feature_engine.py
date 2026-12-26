"""Mesin ekstraksi fitur teknikal Multi-Timeframe (S&R + S&D) untuk MT5 / yfinance.

Menghitung indikator inti secara murni menggunakan `pandas` dan `numpy`:
- EMA 20, EMA 50, dan EMA 200
- RSI 14 (metode smoothing Wilder)
- ATR 14 (metode smoothing Wilder)
- Deteksi swing high dan swing low terbaru (fraktal pivot)
- Clustering zona Support & Resistance (S&R)
- Deteksi zona Supply & Demand (S&D: DBR/RBR & RBD/DBD, status FRESH/TESTED)
- Paket Multi-Timeframe (`MultiTimeframeSummary`): H4 & H1 untuk tren mayor,
  M5 untuk presisi eksekusi entry (target area zero-floating / minim drawdown)
- Evaluasi status spread terhadap batas toleransi per pair
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from mt5_fetcher import SymbolMarketData


def infer_pip_size(pair: str, point: float, digits: int) -> float:
    """Menentukan ukuran 1 pip untuk konversi pips <-> harga instrumen.

    Konvensi standar:
    - BTCUSD / ETHUSD: 1 pip = $1.00 (100 pips = $100.00)
    - XAUUSD / XAGUSD (digits=2, point=0.01): 1 pip = 0.10 (10 points -> 100 pips = $10.00)
    - Pasangan JPY (digits=3, point=0.001): 1 pip = 0.01
    - Forex mayor 5 digit (point=0.00001): 1 pip = 0.0001
    """
    normalized = pair.upper()
    if "BTC" in normalized or "ETH" in normalized:
        return 1.0
    if "XAU" in normalized or "XAG" in normalized:
        return 0.10
    if "JPY" in normalized:
        return 0.01
    if digits in (3, 5) and point > 0:
        return round(point * 10.0, max(1, digits - 1))
    return point if point > 0 else 0.0001


@dataclass
class MarketFeatureSummary:
    """Ringkasan fitur teknikal (indikator + S&R + S&D) untuk satu timeframe."""

    # Identifikasi & metadata pasar
    pair: str
    timeframe: str
    source: str
    candle_count: int
    last_candle_time: str
    current_price: float
    bid: float
    ask: float
    digits: int
    point: float
    pip_size: float

    # Indikator tren (EMA)
    ema_20: float
    ema_50: float
    ema_200: float
    ema_200_reliable: bool
    trend_structure: str
    price_vs_ema200_pct: float

    # Indikator momentum (RSI)
    rsi_14: float
    rsi_zone: str

    # Indikator volatilitas (ATR)
    atr_14: float
    atr_pct: float
    volatility_regime: str

    # Struktur harga (swing high/low terbaru)
    recent_swing_highs: list[float]
    recent_swing_lows: list[float]
    latest_swing_high: float
    latest_swing_low: float

    # Zona Support & Resistance (S&R) serta Supply & Demand (S&D)
    support_zones: list[dict[str, Any]] = field(default_factory=list)
    resistance_zones: list[dict[str, Any]] = field(default_factory=list)
    demand_zones: list[dict[str, Any]] = field(default_factory=list)
    supply_zones: list[dict[str, Any]] = field(default_factory=list)

    # Status spread aktual
    current_spread_points: float = 0.0
    max_spread_points: float = 50.0
    spread_status: str = "NORMAL"  # "NORMAL", "ELEVATED", "EXCESSIVE"
    is_spread_acceptable: bool = True

    # Konteks 5 candle terakhir
    recent_candles: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Mengonversi ringkasan fitur ke dictionary JSON-serializable."""
        return {
            "pair": self.pair,
            "timeframe": self.timeframe,
            "source": self.source,
            "candle_count": self.candle_count,
            "last_candle_time": self.last_candle_time,
            "current_price": self.current_price,
            "bid": self.bid,
            "ask": self.ask,
            "digits": self.digits,
            "point": self.point,
            "pip_size": self.pip_size,
            "trend_indicators": {
                "ema_20": self.ema_20,
                "ema_50": self.ema_50,
                "ema_200": self.ema_200,
                "ema_200_reliable": self.ema_200_reliable,
                "trend_structure": self.trend_structure,
                "price_vs_ema200_pct": self.price_vs_ema200_pct,
            },
            "momentum_indicators": {
                "rsi_14": self.rsi_14,
                "rsi_zone": self.rsi_zone,
            },
            "volatility_indicators": {
                "atr_14": self.atr_14,
                "atr_pct": self.atr_pct,
                "volatility_regime": self.volatility_regime,
            },
            "market_structure": {
                "recent_swing_highs": self.recent_swing_highs,
                "recent_swing_lows": self.recent_swing_lows,
                "latest_swing_high": self.latest_swing_high,
                "latest_swing_low": self.latest_swing_low,
            },
            "sr_zones": {
                "support": self.support_zones,
                "resistance": self.resistance_zones,
            },
            "sd_zones": {
                "demand": self.demand_zones,
                "supply": self.supply_zones,
            },
            "spread_analysis": {
                "current_spread_points": self.current_spread_points,
                "max_spread_points": self.max_spread_points,
                "spread_status": self.spread_status,
                "is_spread_acceptable": self.is_spread_acceptable,
            },
            "recent_candles": self.recent_candles,
        }


@dataclass
class MultiTimeframeSummary:
    """Paket analisis top-down: H4 & H1 (tren + S&R/S&D mayor) -> M5 (eksekusi)."""

    pair: str
    timeframe_label: str  # contoh: "H4/H1 -> M5"
    h4: MarketFeatureSummary
    h1: MarketFeatureSummary
    m5: MarketFeatureSummary
    htf_alignment: str
    pip_size: float
    min_tp1_pips: float
    max_safe_tp_pips: float
    max_sl_pips: float

    @property
    def last_candle_time(self) -> str:
        """Timestamp candle eksekusi M5 terbaru (dipakai untuk anti-spam)."""
        return self.m5.last_candle_time

    @property
    def is_spread_acceptable(self) -> bool:
        return self.m5.is_spread_acceptable

    @property
    def current_price(self) -> float:
        return self.m5.current_price

    @property
    def digits(self) -> int:
        return self.m5.digits

    def to_dict(self) -> dict[str, Any]:
        """Menghasilkan ringkasan JSON kompak dan terstruktur untuk prompt Gemini."""
        return {
            "pair": self.pair,
            "timeframe_label": self.timeframe_label,
            "pip_size": self.pip_size,
            "pip_conversion_note": (
                f"1 pip = {self.pip_size} harga "
                f"(100 pips = {100 * self.pip_size:.{self.digits}f})"
            ),
            "htf_alignment": self.htf_alignment,
            "risk_and_target_rules": {
                "min_tp1_pips": self.min_tp1_pips,
                "min_tp1_price_distance": round(self.min_tp1_pips * self.pip_size, self.digits),
                "max_safe_tp_pips": self.max_safe_tp_pips,
                "max_safe_tp_price_distance": round(
                    self.max_safe_tp_pips * self.pip_size, self.digits
                ),
                "max_sl_pips": self.max_sl_pips,
                "max_sl_price_distance": round(self.max_sl_pips * self.pip_size, self.digits),
            },
            "higher_timeframes_trend": {
                "H4": self.h4.to_dict(),
                "H1": self.h1.to_dict(),
            },
            "execution_timeframe_entry": {
                "M5": self.m5.to_dict(),
            },
        }


class FeatureEngine:
    """Kalkulator indikator teknikal, S&R, S&D, dan paket Multi-Timeframe."""

    def __init__(self, pivot_window: int = 3, max_swings: int = 3) -> None:
        if pivot_window < 1:
            raise ValueError("pivot_window minimal bernilai 1.")
        self.pivot_window = pivot_window
        self.max_swings = max_swings

    @staticmethod
    def _calculate_ema(series: pd.Series, period: int) -> pd.Series:
        """Menghitung Exponential Moving Average (EMA)."""
        return series.ewm(span=period, adjust=False).mean()

    @staticmethod
    def _calculate_rsi(close: pd.Series, period: int = 14) -> pd.Series:
        """Menghitung Relative Strength Index (RSI) dengan smoothing Wilder."""
        delta = close.diff()
        gain = delta.clip(lower=0.0)
        loss = (-delta).clip(lower=0.0)

        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        rsi = pd.Series(np.nan, index=close.index, dtype=float)
        both_zero = (avg_gain == 0.0) & (avg_loss == 0.0)
        only_gain = (avg_loss == 0.0) & (avg_gain > 0.0)
        normal = avg_loss > 0.0

        rsi.loc[both_zero] = 50.0
        rsi.loc[only_gain] = 100.0
        rs = avg_gain.loc[normal] / avg_loss.loc[normal]
        rsi.loc[normal] = 100.0 - (100.0 / (1.0 + rs))
        return rsi.fillna(50.0)

    @staticmethod
    def _calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
        """Menghitung Average True Range (ATR) dengan smoothing Wilder."""
        prev_close = df["close"].shift(1)
        high_low = df["high"] - df["low"]
        high_prev_close = (df["high"] - prev_close).abs()
        low_prev_close = (df["low"] - prev_close).abs()

        true_range = pd.concat([high_low, high_prev_close, low_prev_close], axis=1).max(axis=1)
        atr = true_range.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        return atr.bfill().fillna(0.0)

    def _detect_all_pivots(
        self,
        df: pd.DataFrame,
        digits: int,
    ) -> tuple[list[float], list[float]]:
        """Mendeteksi seluruh swing high & swing low fraktal pada data historis."""
        window = self.pivot_window
        highs = df["high"].to_numpy(dtype=float)
        lows = df["low"].to_numpy(dtype=float)
        length = len(df)

        swing_highs: list[float] = []
        swing_lows: list[float] = []

        for idx in range(window, length - window):
            current_high = highs[idx]
            left_highs = highs[idx - window : idx]
            right_highs = highs[idx + 1 : idx + window + 1]
            if current_high >= np.max(left_highs) and current_high > np.max(right_highs):
                swing_highs.append(round(float(current_high), digits))

            current_low = lows[idx]
            left_lows = lows[idx - window : idx]
            right_lows = lows[idx + 1 : idx + window + 1]
            if current_low <= np.min(left_lows) and current_low < np.min(right_lows):
                swing_lows.append(round(float(current_low), digits))

        lookback = min(length, 30)
        if not swing_highs:
            swing_highs = [round(float(df["high"].tail(lookback).max()), digits)]
        if not swing_lows:
            swing_lows = [round(float(df["low"].tail(lookback).min()), digits)]

        return swing_highs, swing_lows

    @staticmethod
    def _cluster_levels(
        levels: list[float],
        tolerance: float,
        digits: int,
    ) -> list[dict[str, Any]]:
        """Mengelompokkan pivot yang berdekatan menjadi zona S&R berbasis sentuhan."""
        if not levels:
            return []
        sorted_levels = sorted(levels)
        clusters: list[list[float]] = [[sorted_levels[0]]]

        for price in sorted_levels[1:]:
            if abs(price - clusters[-1][-1]) <= tolerance:
                clusters[-1].append(price)
            else:
                clusters.append([price])

        zones: list[dict[str, Any]] = []
        for group in clusters:
            low_val = round(float(min(group)), digits)
            high_val = round(float(max(group)), digits)
            mid_val = round(float(np.mean(group)), digits)
            zones.append(
                {
                    "zone_low": low_val,
                    "zone_high": high_val,
                    "mid_price": mid_val,
                    "touches": len(group),
                }
            )
        return zones

    def _detect_sr_zones(
        self,
        all_swing_highs: list[float],
        all_swing_lows: list[float],
        current_price: float,
        atr_14: float,
        digits: int,
        max_zones: int = 3,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Menghasilkan zona Support (bawah harga) & Resistance (atas harga)."""
        tolerance = max(atr_14 * 0.6, 10 ** (-digits) * 5)
        all_pivots = all_swing_highs + all_swing_lows
        clustered = self._cluster_levels(all_pivots, tolerance=tolerance, digits=digits)

        supports = [z for z in clustered if z["mid_price"] <= current_price]
        resistances = [z for z in clustered if z["mid_price"] > current_price]

        # Urutkan dari yang paling dekat dengan harga saat ini
        supports.sort(key=lambda z: current_price - z["mid_price"])
        resistances.sort(key=lambda z: z["mid_price"] - current_price)

        return supports[:max_zones], resistances[:max_zones]

    @staticmethod
    def _detect_sd_zones(
        df: pd.DataFrame,
        atr_series: pd.Series,
        current_price: float,
        digits: int,
        max_zones: int = 3,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Mendeteksi zona Supply & Demand (S&D) berbasis Base + Impulsive Move.

        - Demand Zone (DBR / RBR): candle base diikuti lonjakan bullish kuat >= 1.25 ATR
        - Supply Zone (RBD / DBD): candle base diikuti penurunan bearish kuat >= 1.25 ATR
        Hanya mempertahankan zona yang belum ditembus penuh (status FRESH atau TESTED).
        """
        opens = df["open"].to_numpy(dtype=float)
        highs = df["high"].to_numpy(dtype=float)
        lows = df["low"].to_numpy(dtype=float)
        closes = df["close"].to_numpy(dtype=float)
        atrs = atr_series.to_numpy(dtype=float)
        n = len(df)

        demand_candidates: list[dict[str, Any]] = []
        supply_candidates: list[dict[str, Any]] = []

        # Evaluasi dari bar ke-2 hingga 2 bar sebelum terakhir agar impuls bisa diukur
        for i in range(1, n - 2):
            atr_val = float(atrs[i])
            if atr_val <= 0.0:
                continue

            base_body = abs(closes[i] - opens[i])
            base_range = highs[i] - lows[i]
            # Kriteria base candle: tubuh relatif kecil/konsolidasi
            if base_body > atr_val * 0.85 or base_range > atr_val * 1.6:
                continue

            # Ukur impuls 1 candle dan 2 candle sesudah base
            move_1 = closes[i + 1] - opens[i + 1]
            move_2 = closes[i + 2] - opens[i + 1]
            prev_move = closes[i - 1] - opens[i - 1]

            # Cek Demand Zone (impuls naik kuat)
            bull_impulse = max(move_1, move_2)
            if bull_impulse >= atr_val * 1.25 and closes[i + 1] > highs[i]:
                zone_low = round(float(lows[i]), digits)
                zone_high = round(float(max(opens[i], closes[i])), digits)
                if zone_high <= zone_low:
                    zone_high = round(float(highs[i]), digits)

                # Cek apakah zona masih utuh setelah terbentuk
                future_closes = closes[i + 2 :]
                future_lows = lows[i + 2 :]
                if np.any(future_closes < zone_low):
                    continue  # Zona sudah tembus (broken)

                status = "TESTED" if np.any(future_lows <= zone_high) else "FRESH"
                pattern = "RBR" if prev_move > 0 else "DBR"
                if zone_low <= current_price:
                    demand_candidates.append(
                        {
                            "pattern": pattern,
                            "zone_low": zone_low,
                            "zone_high": zone_high,
                            "strength_atr": round(bull_impulse / atr_val, 2),
                            "status": status,
                        }
                    )

            # Cek Supply Zone (impuls turun kuat)
            bear_impulse = max(-move_1, -move_2)
            if bear_impulse >= atr_val * 1.25 and closes[i + 1] < lows[i]:
                zone_high = round(float(highs[i]), digits)
                zone_low = round(float(min(opens[i], closes[i])), digits)
                if zone_low >= zone_high:
                    zone_low = round(float(lows[i]), digits)

                future_closes = closes[i + 2 :]
                future_highs = highs[i + 2 :]
                if np.any(future_closes > zone_high):
                    continue  # Zona sudah tembus (broken)

                status = "TESTED" if np.any(future_highs >= zone_low) else "FRESH"
                pattern = "DBD" if prev_move < 0 else "RBD"
                if zone_high >= current_price:
                    supply_candidates.append(
                        {
                            "pattern": pattern,
                            "zone_low": zone_low,
                            "zone_high": zone_high,
                            "strength_atr": round(bear_impulse / atr_val, 2),
                            "status": status,
                        }
                    )

        # Prioritaskan zona FRESH dan terdekat dari harga saat ini
        demand_candidates.sort(
            key=lambda z: (0 if z["status"] == "FRESH" else 1, abs(current_price - z["zone_high"]))
        )
        supply_candidates.sort(
            key=lambda z: (0 if z["status"] == "FRESH" else 1, abs(z["zone_low"] - current_price))
        )

        return demand_candidates[:max_zones], supply_candidates[:max_zones]

    @staticmethod
    def _classify_trend(price: float, ema20: float, ema50: float, ema200: float) -> str:
        """Mengklasifikasikan struktur tren berdasarkan susunan harga dan EMA."""
        if price > ema20 > ema50 > ema200:
            return "STRONG_UPTREND"
        if price > ema50 and ema20 > ema50:
            return "UPTREND"
        if price < ema20 < ema50 < ema200:
            return "STRONG_DOWNTREND"
        if price < ema50 and ema20 < ema50:
            return "DOWNTREND"
        return "SIDEWAYS_MIXED"

    @staticmethod
    def _classify_rsi(rsi_value: float) -> str:
        """Mengelompokkan nilai RSI 14 ke zona momentum."""
        if rsi_value >= 70.0:
            return "OVERBOUGHT"
        if rsi_value >= 55.0:
            return "BULLISH_MOMENTUM"
        if rsi_value <= 30.0:
            return "OVERSOLD"
        if rsi_value <= 45.0:
            return "BEARISH_MOMENTUM"
        return "NEUTRAL"

    @staticmethod
    def _classify_volatility(atr_series: pd.Series) -> str:
        """Membandingkan ATR terbaru terhadap rata-rata ATR 50 candle terakhir."""
        latest_atr = float(atr_series.iloc[-1])
        baseline = float(atr_series.tail(50).mean())
        if baseline <= 0.0:
            return "NORMAL"
        ratio = latest_atr / baseline
        if ratio >= 1.25:
            return "HIGH"
        if ratio <= 0.75:
            return "LOW"
        return "NORMAL"

    @staticmethod
    def _classify_spread(
        current_spread: float,
        max_spread: float,
    ) -> tuple[str, bool]:
        """Menilai apakah spread saat ini masih dalam batas wajar."""
        if current_spread > max_spread:
            return "EXCESSIVE", False
        if current_spread > (0.8 * max_spread):
            return "ELEVATED", True
        return "NORMAL", True

    @staticmethod
    def _evaluate_htf_alignment(h4_trend: str, h1_trend: str) -> str:
        """Menilai keselarasan tren mayor antara timeframe H4 dan H1."""
        bull_set = {"STRONG_UPTREND", "UPTREND"}
        bear_set = {"STRONG_DOWNTREND", "DOWNTREND"}

        if h4_trend in bull_set and h1_trend in bull_set:
            return "BULLISH_ALIGNED"
        if h4_trend in bear_set and h1_trend in bear_set:
            return "BEARISH_ALIGNED"
        if (h4_trend in bull_set and h1_trend in bear_set) or (
            h4_trend in bear_set and h1_trend in bull_set
        ):
            return "MIXED_CONFLICT"
        if h4_trend in bull_set or h1_trend in bull_set:
            return "BULLISH_BIAS"
        if h4_trend in bear_set or h1_trend in bear_set:
            return "BEARISH_BIAS"
        return "SIDEWAYS_NEUTRAL"

    def compute(
        self,
        market_data: SymbolMarketData,
        max_spread_points: float,
    ) -> MarketFeatureSummary:
        """Menghitung seluruh fitur teknikal, S&R, dan S&D dari `SymbolMarketData`."""
        df = market_data.ohlcv.copy()
        if len(df) < 50:
            raise ValueError(
                f"Jumlah candle untuk {market_data.pair} {market_data.timeframe} "
                f"terlalu sedikit ({len(df)}). Minimal dibutuhkan 50 candle."
            )

        digits = market_data.digits
        pip_size = infer_pip_size(market_data.pair, market_data.point, digits)
        close = df["close"].astype(float)

        ema20_series = self._calculate_ema(close, 20)
        ema50_series = self._calculate_ema(close, 50)
        ema200_series = self._calculate_ema(close, 200)
        rsi14_series = self._calculate_rsi(close, 14)
        atr14_series = self._calculate_atr(df, 14)

        current_price = round(float(close.iloc[-1]), digits)
        ema_20 = round(float(ema20_series.iloc[-1]), digits)
        ema_50 = round(float(ema50_series.iloc[-1]), digits)
        ema_200 = round(float(ema200_series.iloc[-1]), digits)
        rsi_14 = round(float(rsi14_series.iloc[-1]), 2)
        atr_14 = round(float(atr14_series.iloc[-1]), digits + 1)
        atr_pct = (
            round((float(atr14_series.iloc[-1]) / current_price) * 100.0, 4)
            if current_price
            else 0.0
        )

        price_vs_ema200_pct = (
            round(((current_price - ema_200) / ema_200) * 100.0, 4) if ema_200 else 0.0
        )

        all_swing_highs, all_swing_lows = self._detect_all_pivots(df, digits)
        recent_swing_highs = all_swing_highs[-self.max_swings :]
        recent_swing_lows = all_swing_lows[-self.max_swings :]

        support_zones, resistance_zones = self._detect_sr_zones(
            all_swing_highs=all_swing_highs,
            all_swing_lows=all_swing_lows,
            current_price=current_price,
            atr_14=float(atr14_series.iloc[-1]),
            digits=digits,
        )
        demand_zones, supply_zones = self._detect_sd_zones(
            df=df,
            atr_series=atr14_series,
            current_price=current_price,
            digits=digits,
        )

        spread_status, is_spread_acceptable = self._classify_spread(
            market_data.current_spread_points, max_spread_points
        )

        last_ts = pd.to_datetime(df["time"].iloc[-1], utc=True)
        last_candle_time = last_ts.strftime("%Y-%m-%dT%H:%M:%SZ")

        recent_candles: list[dict[str, Any]] = []
        for _, row in df.tail(5).iterrows():
            ts = pd.to_datetime(row["time"], utc=True)
            recent_candles.append(
                {
                    "time": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "open": round(float(row["open"]), digits),
                    "high": round(float(row["high"]), digits),
                    "low": round(float(row["low"]), digits),
                    "close": round(float(row["close"]), digits),
                    "tick_volume": int(row.get("tick_volume", 0)),
                }
            )

        return MarketFeatureSummary(
            pair=market_data.pair,
            timeframe=market_data.timeframe,
            source=market_data.source,
            candle_count=len(df),
            last_candle_time=last_candle_time,
            current_price=current_price,
            bid=round(market_data.bid, digits),
            ask=round(market_data.ask, digits),
            digits=digits,
            point=market_data.point,
            pip_size=pip_size,
            ema_20=ema_20,
            ema_50=ema_50,
            ema_200=ema_200,
            ema_200_reliable=len(df) >= 200,
            trend_structure=self._classify_trend(current_price, ema_20, ema_50, ema_200),
            price_vs_ema200_pct=price_vs_ema200_pct,
            rsi_14=rsi_14,
            rsi_zone=self._classify_rsi(rsi_14),
            atr_14=atr_14,
            atr_pct=atr_pct,
            volatility_regime=self._classify_volatility(atr14_series),
            recent_swing_highs=recent_swing_highs,
            recent_swing_lows=recent_swing_lows,
            latest_swing_high=recent_swing_highs[-1],
            latest_swing_low=recent_swing_lows[-1],
            support_zones=support_zones,
            resistance_zones=resistance_zones,
            demand_zones=demand_zones,
            supply_zones=supply_zones,
            current_spread_points=round(market_data.current_spread_points, 2),
            max_spread_points=round(max_spread_points, 2),
            spread_status=spread_status,
            is_spread_acceptable=is_spread_acceptable,
            recent_candles=recent_candles,
        )

    def build_mtf_summary(
        self,
        h4: MarketFeatureSummary,
        h1: MarketFeatureSummary,
        m5: MarketFeatureSummary,
        min_tp1_pips: float = 100.0,
        max_safe_tp_pips: float = 250.0,
        max_sl_pips: float = 80.0,
    ) -> MultiTimeframeSummary:
        """Menggabungkan ringkasan H4, H1, dan M5 menjadi satu paket top-down."""
        htf_alignment = self._evaluate_htf_alignment(
            h4.trend_structure, h1.trend_structure
        )
        return MultiTimeframeSummary(
            pair=m5.pair,
            timeframe_label="H4/H1 -> M5",
            h4=h4,
            h1=h1,
            m5=m5,
            htf_alignment=htf_alignment,
            pip_size=m5.pip_size,
            min_tp1_pips=min_tp1_pips,
            max_safe_tp_pips=max_safe_tp_pips,
            max_sl_pips=max_sl_pips,
        )
