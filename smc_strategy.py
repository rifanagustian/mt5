"""Mesin analisis algoritmik Multi-Timeframe SMC / Zero-Floating (H4 -> H1 -> M5).

Seluruh deteksi bersifat deterministik, terukur, tanpa data masa depan
(menggunakan candle tertutup untuk konfirmasi final), dan mendukung pair
XAUUSD serta BTCUSD:

1. H4 (Arah Tren Utama):
   - Deteksi struktur swing HH/HL (NAIK) atau LL/LH (TURUN) + keselarasan EMA 20/50.
   - Jika H4 mendatar/tidak jelas -> tidak mengeluarkan sinyal terkonfirmasi.
2. H1 (Area Potensial & Target Struktural):
   - Identifikasi zona Fresh/Valid Demand/Order Block/Support (untuk BELI) atau
     Supply/Order Block/Resistance (untuk JUAL) yang belum ditembus close H1.
   - Menentukan TP1 (puncak/lembah H1 terdekat), TP2 (resistance/support H1 berikutnya),
     dan target lanjutan H4 bila tersedia.
3. M5 (Konfirmasi Fleksibel Fokus Zero-Floating):
   - Tahap 1 (PERINGATAN POTENSI ENTRY): harga mendekati zona H1 (jarak <= ambang ATR M5),
     area masih valid, namun konfirmasi M5 belum final.
   - Tahap 2 (SINYAL TERKONFIRMASI): harga memasuki/menyapu zona H1 dan candle M5
     tertutup memenuhi salah satu dari dua pola valid:
       a) Pola 1 — Sweep & Rejection Sniper (penolakan wick panjang / engulfing reversal
          di zona H1 + penempatan entry di area retest tipis / FVG / OB M5).
       b) Pola 2 — CHOCH / BOS + Retest Origin (perubahan struktur M5 + retest ke
          zona penembusan/origin + candle konfirmasi tertutup searah tren H4).
4. Manajemen Risiko:
   - SL di bawah swing low M5 (BELI) / atas swing high M5 (JUAL) + buffer ATR M5.
   - Validasi rasio risiko:keuntungan bersih minimal 1:2 setelah memperhitungkan spread.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from feature_engine import FeatureEngine, infer_pip_size
from mt5_fetcher import SymbolMarketData

WIB_TZ = timezone(timedelta(hours=7))


@dataclass
class SwingPoint:
    """Satu titik swing high atau swing low historis."""

    index: int
    time: str
    price: float
    kind: str  # "HIGH" atau "LOW"


@dataclass
class H4TrendAnalysis:
    """Hasil analisis arah tren utama pada timeframe H4 (candle tertutup)."""

    direction: str  # "NAIK", "TURUN", "MENDATAR"
    structure_label: str  # mis. "HH/HL (Naik)", "LL/LH (Turun)", "Mendatar"
    swing_highs: list[SwingPoint] = field(default_factory=list)
    swing_lows: list[SwingPoint] = field(default_factory=list)
    next_h4_target: float | None = None
    ema_20: float = 0.0
    ema_50: float = 0.0
    reason: str = ""


@dataclass
class H1ZoneCandidate:
    """Zona potensial H1 (Demand/Support atau Supply/Resistance) + target struktural."""

    zone_id: str
    direction: str  # "BELI" atau "JUAL"
    zone_type: str  # "Area Permintaan (Demand)" / "Area Penawaran (Supply)" / "Support" / "Resistance"
    zone_low: float
    zone_high: float
    is_fresh: bool
    is_valid: bool
    tp1: float
    tp2: float
    extended_h4_target: float | None = None
    created_time: str = ""

    @property
    def mid_price(self) -> float:
        return (self.zone_low + self.zone_high) / 2.0


@dataclass
class M5ConfirmationResult:
    """Hasil pemeriksaan konfirmasi eksekusi pada timeframe M5 (candle tertutup)."""

    confirmed: bool
    pattern_name: str  # "SWEEP_REJECTION", "CHOCH_BOS_RETEST", "MENUNGGU"
    in_h1_zone: bool
    has_rejection: bool
    has_choch: bool
    has_bos: bool
    has_retest: bool
    entry_low: float = 0.0
    entry_high: float = 0.0
    optimal_entry: float = 0.0
    swing_sl_base: float = 0.0
    confirmation_label: str = ""
    m5_structure_label: str = "Menunggu konfirmasi"
    detail_reason: str = ""


@dataclass
class StrategyEvaluation:
    """Keluaran lengkap evaluasi satu siklus H4 -> H1 -> M5 untuk satu pair."""

    pair: str
    digits: int
    point: float
    pip_size: float
    source: str
    current_price: float
    bid: float
    ask: float
    spread_points: float
    max_spread_points: float
    candle_time_utc: str
    candle_time_wib: str
    atr_m5: float
    atr_h1: float

    # Tahap sinyal: "NONE", "PERINGATAN_POTENSI", "TERKONFIRMASI"
    stage: str
    direction: str  # "BELI", "JUAL", "NETRAL"

    # Detail struktur & zona
    h4: H4TrendAnalysis
    h1_zone: H1ZoneCandidate | None = None
    m5: M5ConfirmationResult | None = None

    # Rencana entry & risiko (terisi penuh saat TERKONFIRMASI, estimasi saat PERINGATAN)
    entry_low: float | None = None
    entry_high: float | None = None
    optimal_entry: float | None = None
    stop_loss: float | None = None
    tp1: float | None = None
    tp2: float | None = None
    extended_target: float | None = None
    sl_pips: float | None = None
    tp1_pips: float | None = None
    tp2_pips: float | None = None
    rr_tp1: float | None = None
    rr_tp2: float | None = None
    distance_to_zone_price: float | None = None
    distance_to_zone_pips: float | None = None
    lot_size: float = 0.10

    # Filter & alasan
    filter_failures: list[str] = field(default_factory=list)
    summary_reason: str = ""

    @property
    def rr_display(self) -> str:
        """Format rasio risiko dan keuntungan aktual (mis. 1:2.45 (TP1) | 1:3.80 (TP2))."""
        if self.rr_tp1 is None:
            return "-"
        if self.rr_tp2 is not None and self.rr_tp2 > self.rr_tp1:
            return f"1:{self.rr_tp1:.2f} (TP1) | 1:{self.rr_tp2:.2f} (TP2)"
        return f"1:{self.rr_tp1:.2f}"


def _format_wib(ts: Any) -> str:
    """Mengonversi timestamp pandas/ISO menjadi string WIB (UTC+7)."""
    if isinstance(ts, pd.Timestamp):
        dt = ts.to_pydatetime()
    elif isinstance(ts, datetime):
        dt = ts
    else:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return str(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WIB_TZ).strftime("%d-%m-%Y %H:%M WIB")


def _to_utc_iso(ts: Any) -> str:
    """Mengonversi timestamp menjadi string ISO-8601 UTC."""
    if isinstance(ts, pd.Timestamp):
        dt = ts.to_pydatetime()
    elif isinstance(ts, datetime):
        dt = ts
    else:
        return str(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _detect_swings(
    df: pd.DataFrame,
    window: int,
    digits: int,
) -> tuple[list[SwingPoint], list[SwingPoint]]:
    """Mendeteksi swing high & swing low fraktal yang konsisten tanpa lookahead."""
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    times = df["time"].tolist()
    n = len(df)

    swing_highs: list[SwingPoint] = []
    swing_lows: list[SwingPoint] = []

    for i in range(window, n - window):
        h = highs[i]
        if h >= np.max(highs[i - window : i]) and h > np.max(highs[i + 1 : i + window + 1]):
            swing_highs.append(
                SwingPoint(index=i, time=_to_utc_iso(times[i]), price=round(float(h), digits), kind="HIGH")
            )
        lo = lows[i]
        if lo <= np.min(lows[i - window : i]) and lo < np.min(lows[i + 1 : i + window + 1]):
            swing_lows.append(
                SwingPoint(index=i, time=_to_utc_iso(times[i]), price=round(float(lo), digits), kind="LOW")
            )

    return swing_highs, swing_lows


def _closed_candles(df: pd.DataFrame, drop_forming: bool = True) -> pd.DataFrame:
    """Mengambil candle yang sudah tertutup (menghindari data bar belum selesai)."""
    if drop_forming and len(df) > 30:
        return df.iloc[:-1].reset_index(drop=True)
    return df.reset_index(drop=True)


class SMCSniperStrategy:
    """Mesin strategi Multi-Timeframe H4 -> H1 -> M5 dengan fokus area Zero-Floating."""

    def __init__(
        self,
        proximity_atr_multiplier: float = 2.5,
        sl_atr_buffer_multiplier: float = 0.35,
        min_rr_ratio: float = 2.0,
        max_entry_drift_atr: float = 2.0,
        max_sl_pips_map: dict[str, float] | None = None,
        default_max_sl_pips: float = 100.0,
        recommended_lot_size: float = 0.10,
        drop_forming_candle: bool = True,
    ) -> None:
        self.proximity_atr_multiplier = float(proximity_atr_multiplier)
        self.sl_atr_buffer_multiplier = float(sl_atr_buffer_multiplier)
        self.min_rr_ratio = float(min_rr_ratio)
        self.max_entry_drift_atr = float(max_entry_drift_atr)
        self.max_sl_pips_map = max_sl_pips_map or {"XAUUSD": 100.0, "BTCUSD": 600.0}
        self.default_max_sl_pips = float(default_max_sl_pips)
        self.recommended_lot_size = float(recommended_lot_size)
        self.drop_forming_candle = drop_forming_candle

    def _get_max_sl_pips(self, pair: str) -> float:
        return float(self.max_sl_pips_map.get(pair.upper(), self.default_max_sl_pips))

    # ------------------------------------------------------------------
    # B. ANALISIS TIMEFRAME H4 – ARAH TREN UTAMA (HH/HL atau LL/LH)
    # ------------------------------------------------------------------
    def analyze_h4_trend(self, h4_data: SymbolMarketData) -> H4TrendAnalysis:
        """Menentukan arah tren utama H4 berdasarkan struktur swing & EMA candle tertutup."""
        df = _closed_candles(h4_data.ohlcv, drop_forming=self.drop_forming_candle)
        digits = h4_data.digits

        ema20 = float(FeatureEngine._calculate_ema(df["close"], 20).iloc[-1])
        ema50 = float(FeatureEngine._calculate_ema(df["close"], 50).iloc[-1])
        last_close = float(df["close"].iloc[-1])

        swing_highs, swing_lows = _detect_swings(df, window=2, digits=digits)
        recent_highs = swing_highs[-4:]
        recent_lows = swing_lows[-4:]

        hh = len(recent_highs) >= 2 and recent_highs[-1].price > recent_highs[-2].price
        hl = len(recent_lows) >= 2 and recent_lows[-1].price > recent_lows[-2].price
        ll = len(recent_lows) >= 2 and recent_lows[-1].price < recent_lows[-2].price
        lh = len(recent_highs) >= 2 and recent_highs[-1].price < recent_highs[-2].price

        # Cek apakah pembalikan arah berlawanan sudah terkonfirmasi oleh penutupan candle
        latest_low_price = recent_lows[-1].price if recent_lows else float(df["low"].tail(20).min())
        latest_high_price = recent_highs[-1].price if recent_highs else float(df["high"].tail(20).max())
        bull_broken = last_close < latest_low_price
        bear_broken = last_close > latest_high_price

        ema_bull = ema20 > ema50 and last_close >= ema50
        ema_bear = ema20 < ema50 and last_close <= ema50

        if (hh and hl and not bull_broken) or ((hh or hl) and ema_bull and not ll and not bull_broken):
            next_targets = [s.price for s in swing_highs if s.price > last_close]
            next_h4 = round(min(next_targets), digits) if next_targets else None
            return H4TrendAnalysis(
                direction="NAIK",
                structure_label="Tren naik (HH/HL terkonfirmasi)",
                swing_highs=recent_highs,
                swing_lows=recent_lows,
                next_h4_target=next_h4,
                ema_20=round(ema20, digits),
                ema_50=round(ema50, digits),
                reason="Struktur H4 membentuk Higher High / Higher Low tanpa pembalikan turun.",
            )

        if (ll and lh and not bear_broken) or ((ll or lh) and ema_bear and not hh and not bear_broken):
            next_targets = [s.price for s in swing_lows if s.price < last_close]
            next_h4 = round(max(next_targets), digits) if next_targets else None
            return H4TrendAnalysis(
                direction="TURUN",
                structure_label="Tren turun (LL/LH terkonfirmasi)",
                swing_highs=recent_highs,
                swing_lows=recent_lows,
                next_h4_target=next_h4,
                ema_20=round(ema20, digits),
                ema_50=round(ema50, digits),
                reason="Struktur H4 membentuk Lower Low / Lower High tanpa pembalikan naik.",
            )

        return H4TrendAnalysis(
            direction="MENDATAR",
            structure_label="Mendatar / struktur belum jelas",
            swing_highs=recent_highs,
            swing_lows=recent_lows,
            next_h4_target=None,
            ema_20=round(ema20, digits),
            ema_50=round(ema50, digits),
            reason="Struktur H4 masih mendatar atau terjadi konflik HH/LL; sinyal ditahan.",
        )

    # ------------------------------------------------------------------
    # C & H. ANALISIS TIMEFRAME H1 – AREA POTENSIAL & TARGET TP1/TP2
    # ------------------------------------------------------------------
    def analyze_h1_zones_and_targets(
        self,
        h1_data: SymbolMarketData,
        h4_trend: H4TrendAnalysis,
        current_price: float,
    ) -> tuple[H1ZoneCandidate | None, float, str]:
        """Mengidentifikasi area potensial H1 valid + target struktural TP1/TP2."""
        df = _closed_candles(h1_data.ohlcv, drop_forming=self.drop_forming_candle)
        digits = h1_data.digits
        atr_series = FeatureEngine._calculate_atr(df, 14)
        atr_h1 = float(atr_series.iloc[-1]) if len(atr_series) else 0.0

        if h4_trend.direction not in {"NAIK", "TURUN"}:
            return None, round(atr_h1, digits + 1), "Tren H4 mendatar; tidak mencari area H1."

        ema20_h1 = float(FeatureEngine._calculate_ema(df["close"], 20).iloc[-1])
        ema50_h1 = float(FeatureEngine._calculate_ema(df["close"], 50).iloc[-1])
        last_close_h1 = float(df["close"].iloc[-1])

        swing_highs, swing_lows = _detect_swings(df, window=2, digits=digits)
        opens = df["open"].to_numpy(dtype=float)
        highs = df["high"].to_numpy(dtype=float)
        lows = df["low"].to_numpy(dtype=float)
        closes = df["close"].to_numpy(dtype=float)
        atrs = atr_series.to_numpy(dtype=float)
        times = df["time"].tolist()
        n = len(df)

        # Cek konflik tajam antara H4 dan struktur ekstrem H1 (Filter I.1)
        if h4_trend.direction == "NAIK" and len(swing_lows) >= 2 and len(swing_highs) >= 2:
            if (
                swing_lows[-1].price < swing_lows[-2].price
                and swing_highs[-1].price < swing_highs[-2].price
                and ema20_h1 < ema50_h1
                and last_close_h1 < swing_lows[-1].price
            ):
                return None, round(atr_h1, digits + 1), "Arah H1 berlawanan tajam (downtrend) terhadap H4 naik."
        if h4_trend.direction == "TURUN" and len(swing_lows) >= 2 and len(swing_highs) >= 2:
            if (
                swing_highs[-1].price > swing_highs[-2].price
                and swing_lows[-1].price > swing_lows[-2].price
                and ema20_h1 > ema50_h1
                and last_close_h1 > swing_highs[-1].price
            ):
                return None, round(atr_h1, digits + 1), "Arah H1 berlawanan tajam (uptrend) terhadap H4 turun."

        candidates: list[H1ZoneCandidate] = []
        min_zone_pad = max(atr_h1 * 0.25, h1_data.point * 15)

        if h4_trend.direction == "NAIK":
            # 1. Cari zona Fresh/Valid Demand / Bullish Order Block H1
            for i in range(max(1, n - 80), n - 2):
                a = atrs[i]
                if a <= 0:
                    continue
                body = abs(closes[i] - opens[i])
                is_base_or_ob = (body <= a * 0.9) or (closes[i] < opens[i])
                impulse = max(closes[i + 1] - opens[i + 1], closes[i + 2] - opens[i + 1])
                if is_base_or_ob and impulse >= a * 1.15 and closes[i + 1] > highs[i]:
                    z_low = round(float(lows[i]), digits)
                    z_high = round(float(max(opens[i], closes[i])), digits)
                    if z_high <= z_low:
                        z_high = round(float(highs[i]), digits)
                    # Valid selama belum ditembus tutup candle H1 di bawah z_low
                    future_closes = closes[i + 2 :]
                    future_lows = lows[i + 2 :]
                    if len(future_closes) and float(np.min(future_closes)) < z_low:
                        continue
                    # Jangan terlalu tinggi di atas harga (harus di bawah atau sedang tersentuh harga)
                    if z_low > current_price + atr_h1 * 0.2:
                        continue
                    is_fresh = not (len(future_lows) and float(np.min(future_lows)) <= z_high)
                    tp1, tp2 = self._resolve_buy_targets_h1(
                        swing_highs, df, z_high, current_price, atr_h1, digits
                    )
                    ext_h4 = (
                        h4_trend.next_h4_target
                        if (h4_trend.next_h4_target is not None and h4_trend.next_h4_target > tp2)
                        else None
                    )
                    candidates.append(
                        H1ZoneCandidate(
                            zone_id=f"H1_DEMAND_{z_low:.{digits}f}_{z_high:.{digits}f}",
                            direction="BELI",
                            zone_type="Area Permintaan (Demand H1)",
                            zone_low=z_low,
                            zone_high=z_high,
                            is_fresh=is_fresh,
                            is_valid=True,
                            tp1=tp1,
                            tp2=tp2,
                            extended_h4_target=ext_h4,
                            created_time=_to_utc_iso(times[i]),
                        )
                    )

            # 2. Tambahan zona Support H1 dari swing low valid terdekat di bawah harga
            for sw in reversed(swing_lows[-8:]):
                if sw.price > current_price + min_zone_pad:
                    continue
                z_low = round(sw.price, digits)
                z_high = round(sw.price + min_zone_pad, digits)
                future_closes = closes[sw.index + 1 :]
                if len(future_closes) and float(np.min(future_closes)) < z_low:
                    continue
                tp1, tp2 = self._resolve_buy_targets_h1(
                    swing_highs, df, z_high, current_price, atr_h1, digits
                )
                ext_h4 = (
                    h4_trend.next_h4_target
                    if (h4_trend.next_h4_target is not None and h4_trend.next_h4_target > tp2)
                    else None
                )
                candidates.append(
                    H1ZoneCandidate(
                        zone_id=f"H1_SUPPORT_{z_low:.{digits}f}_{z_high:.{digits}f}",
                        direction="BELI",
                        zone_type="Area Dukungan (Support H1)",
                        zone_low=z_low,
                        zone_high=z_high,
                        is_fresh=False,
                        is_valid=True,
                        tp1=tp1,
                        tp2=tp2,
                        extended_h4_target=ext_h4,
                        created_time=sw.time,
                    )
                )
        else:
            # Skenario JUAL: Cari zona Fresh/Valid Supply / Bearish Order Block H1
            for i in range(max(1, n - 80), n - 2):
                a = atrs[i]
                if a <= 0:
                    continue
                body = abs(closes[i] - opens[i])
                is_base_or_ob = (body <= a * 0.9) or (closes[i] > opens[i])
                impulse = max(opens[i + 1] - closes[i + 1], opens[i + 1] - closes[i + 2])
                if is_base_or_ob and impulse >= a * 1.15 and closes[i + 1] < lows[i]:
                    z_high = round(float(highs[i]), digits)
                    z_low = round(float(min(opens[i], closes[i])), digits)
                    if z_low >= z_high:
                        z_low = round(float(lows[i]), digits)
                    future_closes = closes[i + 2 :]
                    future_highs = highs[i + 2 :]
                    if len(future_closes) and float(np.max(future_closes)) > z_high:
                        continue
                    if z_high < current_price - atr_h1 * 0.2:
                        continue
                    is_fresh = not (len(future_highs) and float(np.max(future_highs)) >= z_low)
                    tp1, tp2 = self._resolve_sell_targets_h1(
                        swing_lows, df, z_low, current_price, atr_h1, digits
                    )
                    ext_h4 = (
                        h4_trend.next_h4_target
                        if (h4_trend.next_h4_target is not None and h4_trend.next_h4_target < tp2)
                        else None
                    )
                    candidates.append(
                        H1ZoneCandidate(
                            zone_id=f"H1_SUPPLY_{z_low:.{digits}f}_{z_high:.{digits}f}",
                            direction="JUAL",
                            zone_type="Area Penawaran (Supply H1)",
                            zone_low=z_low,
                            zone_high=z_high,
                            is_fresh=is_fresh,
                            is_valid=True,
                            tp1=tp1,
                            tp2=tp2,
                            extended_h4_target=ext_h4,
                            created_time=_to_utc_iso(times[i]),
                        )
                    )

            # 2. Tambahan zona Resistance H1 dari swing high valid terdekat di atas harga
            for sw in reversed(swing_highs[-8:]):
                if sw.price < current_price - min_zone_pad:
                    continue
                z_high = round(sw.price, digits)
                z_low = round(sw.price - min_zone_pad, digits)
                future_closes = closes[sw.index + 1 :]
                if len(future_closes) and float(np.max(future_closes)) > z_high:
                    continue
                tp1, tp2 = self._resolve_sell_targets_h1(
                    swing_lows, df, z_low, current_price, atr_h1, digits
                )
                ext_h4 = (
                    h4_trend.next_h4_target
                    if (h4_trend.next_h4_target is not None and h4_trend.next_h4_target < tp2)
                    else None
                )
                candidates.append(
                    H1ZoneCandidate(
                        zone_id=f"H1_RESISTANCE_{z_low:.{digits}f}_{z_high:.{digits}f}",
                        direction="JUAL",
                        zone_type="Area Hambatan (Resistance H1)",
                        zone_low=z_low,
                        zone_high=z_high,
                        is_fresh=False,
                        is_valid=True,
                        tp1=tp1,
                        tp2=tp2,
                        extended_h4_target=ext_h4,
                        created_time=sw.time,
                    )
                )

        if not candidates:
            return None, round(atr_h1, digits + 1), "Belum ditemukan area Demand/Supply H1 yang valid."

        # Pilih zona paling dekat dengan harga saat ini (prioritaskan yang sedang tersentuh lalu fresh)
        def _zone_distance(z: H1ZoneCandidate) -> float:
            if z.zone_low <= current_price <= z.zone_high:
                return 0.0
            return min(abs(current_price - z.zone_low), abs(current_price - z.zone_high))

        candidates.sort(
            key=lambda z: (
                0 if _zone_distance(z) == 0.0 else 1,
                round(_zone_distance(z), digits),
                0 if z.is_fresh else 1,
            )
        )
        best = candidates[0]
        return best, round(atr_h1, digits + 1), f"{best.zone_type} valid ditemukan di {best.zone_low:.{digits}f} – {best.zone_high:.{digits}f}."

    @staticmethod
    def _resolve_buy_targets_h1(
        swing_highs: list[SwingPoint],
        df_h1: pd.DataFrame,
        ref_price: float,
        current_price: float,
        atr_h1: float,
        digits: int,
    ) -> tuple[float, float]:
        """Menentukan TP1 (puncak H1 relevan) dan TP2 (resistance H1 berikutnya)."""
        floor_price = max(ref_price, current_price)
        min_gap = max(atr_h1 * 0.5, 1e-6)
        above = sorted({s.price for s in swing_highs if s.price > floor_price + min_gap * 0.5})
        if len(above) >= 2:
            tp1 = above[0]
            tp2_candidates = [p for p in above[1:] if p >= tp1 + min_gap * 0.5]
            tp2 = tp2_candidates[0] if tp2_candidates else round(tp1 + max(atr_h1 * 1.2, tp1 - floor_price), digits)
            return round(tp1, digits), round(tp2, digits)
        if len(above) == 1:
            tp1 = above[0]
            tp2 = round(tp1 + max(atr_h1 * 1.2, (tp1 - floor_price) * 0.7), digits)
            return round(tp1, digits), tp2

        recent_high = float(df_h1["high"].tail(40).max())
        tp1 = max(recent_high, floor_price + max(atr_h1 * 1.5, min_gap))
        tp2 = tp1 + max(atr_h1 * 1.5, min_gap)
        return round(tp1, digits), round(tp2, digits)

    @staticmethod
    def _resolve_sell_targets_h1(
        swing_lows: list[SwingPoint],
        df_h1: pd.DataFrame,
        ref_price: float,
        current_price: float,
        atr_h1: float,
        digits: int,
    ) -> tuple[float, float]:
        """Menentukan TP1 (lembah H1 relevan) dan TP2 (support H1 berikutnya)."""
        ceil_price = min(ref_price, current_price)
        min_gap = max(atr_h1 * 0.5, 1e-6)
        below = sorted({s.price for s in swing_lows if s.price < ceil_price - min_gap * 0.5}, reverse=True)
        if len(below) >= 2:
            tp1 = below[0]
            tp2_candidates = [p for p in below[1:] if p <= tp1 - min_gap * 0.5]
            tp2 = tp2_candidates[0] if tp2_candidates else round(tp1 - max(atr_h1 * 1.2, ceil_price - tp1), digits)
            return round(tp1, digits), round(tp2, digits)
        if len(below) == 1:
            tp1 = below[0]
            tp2 = round(tp1 - max(atr_h1 * 1.2, (ceil_price - tp1) * 0.7), digits)
            return round(tp1, digits), tp2

        recent_low = float(df_h1["low"].tail(40).min())
        tp1 = min(recent_low, ceil_price - max(atr_h1 * 1.5, min_gap))
        tp2 = tp1 - max(atr_h1 * 1.5, min_gap)
        return round(tp1, digits), round(tp2, digits)

    # ------------------------------------------------------------------
    # D. ANALISIS TIMEFRAME M5 – KONFIRMASI FLEKSIBEL ZERO-FLOATING
    # ------------------------------------------------------------------
    def analyze_m5_confirmation(
        self,
        m5_data: SymbolMarketData,
        h1_zone: H1ZoneCandidate,
        atr_m5: float,
    ) -> M5ConfirmationResult:
        """Mengevaluasi 2 pola valid Zero-Floating pada candle M5 yang sudah tertutup.

        Pola 1 (SWEEP_REJECTION): Harga menyentuh/menyapu zona H1 lalu candle M5 tutup
            dengan penolakan kuat (wick panjang / engulfing reversal).
        Pola 2 (CHOCH_BOS_RETEST): Harga menyentuh zona H1 + terjadi CHOCH atau BOS
            di M5 + retest ke zona penembusan/origin + candle konfirmasi tertutup.
        """
        df = _closed_candles(m5_data.ohlcv, drop_forming=self.drop_forming_candle)
        digits = m5_data.digits
        lookback = df.tail(18).reset_index(drop=True)
        if len(lookback) < 8:
            return M5ConfirmationResult(
                confirmed=False,
                pattern_name="MENUNGGU",
                in_h1_zone=False,
                has_rejection=False,
                has_choch=False,
                has_bos=False,
                has_retest=False,
                detail_reason="Data candle M5 terlalu sedikit.",
            )

        last = lookback.iloc[-1]
        prev = lookback.iloc[-2]
        last_o = float(last["open"])
        last_h = float(last["high"])
        last_l = float(last["low"])
        last_c = float(last["close"])
        prev_o = float(prev["open"])
        prev_c = float(prev["close"])

        candle_range = max(last_h - last_l, m5_data.point)
        body = abs(last_c - last_o)
        lower_wick = min(last_o, last_c) - last_l
        upper_wick = last_h - max(last_o, last_c)

        # Toleransi sweep likuiditas tipis di luar ujung zona H1 (maks 0.5 ATR M5)
        sweep_pad = max(atr_m5 * 0.5, m5_data.point * 10)
        recent_10 = lookback.tail(10)

        swing_highs, swing_lows = _detect_swings(df.tail(50).reset_index(drop=True), window=2, digits=digits)

        if h1_zone.direction == "BELI":
            # Pastikan harga baru-baru ini memasuki/menyapu zona Demand/Support H1
            touched_zone = bool(
                (recent_10["low"].min() <= h1_zone.zone_high + sweep_pad * 0.3)
                and (recent_10["low"].min() >= h1_zone.zone_low - sweep_pad)
            )
            # Pastikan tidak jebol valid ke bawah
            zone_broken = last_c < (h1_zone.zone_low - sweep_pad * 0.8)
            if not touched_zone or zone_broken:
                return M5ConfirmationResult(
                    confirmed=False,
                    pattern_name="MENUNGGU",
                    in_h1_zone=touched_zone and not zone_broken,
                    has_rejection=False,
                    has_choch=False,
                    has_bos=False,
                    has_retest=False,
                    detail_reason=(
                        "Zona Demand H1 ditembus ke bawah."
                        if zone_broken
                        else "Harga belum memasuki area potensial H1."
                    ),
                )

            # Cek Rejection Bullish (pin bar wick bawah >= 45% range atau bullish engulfing)
            is_bull_close = last_c > last_o
            is_pin_bar = (lower_wick >= candle_range * 0.42) and (last_c >= last_l + candle_range * 0.55)
            is_engulfing = (
                is_bull_close
                and (prev_c < prev_o)
                and (last_c > prev_o)
                and (body >= max(abs(prev_c - prev_o) * 0.9, atr_m5 * 0.35))
            )
            has_rejection = is_bull_close and (is_pin_bar or is_engulfing)

            # Cek CHOCH / BOS Bullish di M5 (candle tutup di atas swing high mikro sebelumnya)
            recent_micro_highs = [s.price for s in swing_highs if s.index < len(df.tail(50)) - 1]
            choch_level = recent_micro_highs[-1] if recent_micro_highs else float(lookback["high"].iloc[-6:-1].max())
            bos_level = recent_micro_highs[-2] if len(recent_micro_highs) >= 2 else choch_level

            # Cek apakah pernah menembus choch_level dalam 5 candle terakhir atau di candle terakhir
            broke_choch_now = last_c > choch_level
            broke_choch_recent = bool((lookback["close"].tail(6) > choch_level).any())
            has_choch = broke_choch_now or broke_choch_recent
            has_bos = bool((lookback["close"].tail(6) > max(choch_level, bos_level)).any())

            # Cek Retest pada area penembusan / zona H1 / 50% wick
            retest_tol = max(atr_m5 * 0.6, m5_data.point * 10)
            has_retest = bool(
                has_choch
                and is_bull_close
                and (
                    (last_l <= choch_level + retest_tol and last_c >= choch_level - retest_tol * 0.3)
                    or (last_l <= h1_zone.zone_high + retest_tol)
                )
            )

            swing_sl_base = round(float(recent_10["low"].min()), digits)

            # Pola 2: CHOCH/BOS + Retest (konfirmasi struktur penuh)
            if has_choch and has_retest and is_bull_close:
                entry_low = round(max(h1_zone.zone_low, min(choch_level, last_c - atr_m5 * 0.25)), digits)
                entry_high = round(max(entry_low, last_c), digits)
                optimal = round((entry_low + entry_high) / 2.0, digits)
                konf_text = (
                    "Penembusan struktur (CHOCH + BOS) + pengujian ulang"
                    if has_bos
                    else "Perubahan struktur naik (CHOCH) + pengujian ulang"
                )
                return M5ConfirmationResult(
                    confirmed=True,
                    pattern_name="CHOCH_BOS_RETEST",
                    in_h1_zone=True,
                    has_rejection=has_rejection or True,
                    has_choch=True,
                    has_bos=has_bos,
                    has_retest=True,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    optimal_entry=optimal,
                    swing_sl_base=swing_sl_base,
                    confirmation_label=konf_text,
                    m5_structure_label="Perubahan struktur naik",
                    detail_reason=f"Harga masuk {h1_zone.zone_type}, membentuk {konf_text} dengan candle M5 bullish tertutup.",
                )

            # Pola 1: Sweep & Rejection Sniper Zero-Floating (langsung di zona H1)
            if has_rejection:
                # Area entry sniper: sekitar 50% wick / batas bawah body untuk minim floating
                sniper_low = round(max(h1_zone.zone_low, last_l + lower_wick * 0.45), digits)
                sniper_high = round(max(sniper_low, min(last_c, h1_zone.zone_high + atr_m5 * 0.25)), digits)
                optimal = round((sniper_low + sniper_high) / 2.0, digits)
                pattern_desc = "Sweep likuiditas + Rejection Bullish" if is_pin_bar else "Rejection + Bullish Engulfing"
                return M5ConfirmationResult(
                    confirmed=True,
                    pattern_name="SWEEP_REJECTION",
                    in_h1_zone=True,
                    has_rejection=True,
                    has_choch=has_choch,
                    has_bos=has_bos,
                    has_retest=True,
                    entry_low=sniper_low,
                    entry_high=sniper_high,
                    optimal_entry=optimal,
                    swing_sl_base=swing_sl_base,
                    confirmation_label=f"{pattern_desc} di zona H1 (Sniper Zero-Floating)",
                    m5_structure_label="Penolakan kuat & struktur mulai naik",
                    detail_reason=f"Harga menyentuh {h1_zone.zone_type} lalu membentuk {pattern_desc} pada candle M5 tertutup.",
                )

            return M5ConfirmationResult(
                confirmed=False,
                pattern_name="MENUNGGU",
                in_h1_zone=True,
                has_rejection=has_rejection,
                has_choch=has_choch,
                has_bos=has_bos,
                has_retest=has_retest,
                swing_sl_base=swing_sl_base,
                detail_reason="Harga sudah di area H1, menunggu candle M5 bullish rejection atau CHOCH + retest.",
            )

        # ---- Skenario JUAL ----
        touched_zone = bool(
            (recent_10["high"].max() >= h1_zone.zone_low - sweep_pad * 0.3)
            and (recent_10["high"].max() <= h1_zone.zone_high + sweep_pad)
        )
        zone_broken = last_c > (h1_zone.zone_high + sweep_pad * 0.8)
        if not touched_zone or zone_broken:
            return M5ConfirmationResult(
                confirmed=False,
                pattern_name="MENUNGGU",
                in_h1_zone=touched_zone and not zone_broken,
                has_rejection=False,
                has_choch=False,
                has_bos=False,
                has_retest=False,
                detail_reason=(
                    "Zona Supply H1 ditembus ke atas."
                    if zone_broken
                    else "Harga belum memasuki area potensial H1."
                ),
            )

        is_bear_close = last_c < last_o
        is_pin_bar = (upper_wick >= candle_range * 0.42) and (last_c <= last_h - candle_range * 0.55)
        is_engulfing = (
            is_bear_close
            and (prev_c > prev_o)
            and (last_c < prev_o)
            and (body >= max(abs(prev_c - prev_o) * 0.9, atr_m5 * 0.35))
        )
        has_rejection = is_bear_close and (is_pin_bar or is_engulfing)

        recent_micro_lows = [s.price for s in swing_lows if s.index < len(df.tail(50)) - 1]
        choch_level = recent_micro_lows[-1] if recent_micro_lows else float(lookback["low"].iloc[-6:-1].min())
        bos_level = recent_micro_lows[-2] if len(recent_micro_lows) >= 2 else choch_level

        broke_choch_now = last_c < choch_level
        broke_choch_recent = bool((lookback["close"].tail(6) < choch_level).any())
        has_choch = broke_choch_now or broke_choch_recent
        has_bos = bool((lookback["close"].tail(6) < min(choch_level, bos_level)).any())

        retest_tol = max(atr_m5 * 0.6, m5_data.point * 10)
        has_retest = bool(
            has_choch
            and is_bear_close
            and (
                (last_h >= choch_level - retest_tol and last_c <= choch_level + retest_tol * 0.3)
                or (last_h >= h1_zone.zone_low - retest_tol)
            )
        )

        swing_sl_base = round(float(recent_10["high"].max()), digits)

        if has_choch and has_retest and is_bear_close:
            entry_high = round(min(h1_zone.zone_high, max(choch_level, last_c + atr_m5 * 0.25)), digits)
            entry_low = round(min(entry_high, last_c), digits)
            optimal = round((entry_low + entry_high) / 2.0, digits)
            konf_text = (
                "Penembusan struktur (CHOCH + BOS) + pengujian ulang"
                if has_bos
                else "Perubahan struktur turun (CHOCH) + pengujian ulang"
            )
            return M5ConfirmationResult(
                confirmed=True,
                pattern_name="CHOCH_BOS_RETEST",
                in_h1_zone=True,
                has_rejection=has_rejection or True,
                has_choch=True,
                has_bos=has_bos,
                has_retest=True,
                entry_low=entry_low,
                entry_high=entry_high,
                optimal_entry=optimal,
                swing_sl_base=swing_sl_base,
                confirmation_label=konf_text,
                m5_structure_label="Perubahan struktur turun",
                detail_reason=f"Harga masuk {h1_zone.zone_type}, membentuk {konf_text} dengan candle M5 bearish tertutup.",
            )

        if has_rejection:
            sniper_high = round(min(h1_zone.zone_high, last_h - upper_wick * 0.45), digits)
            sniper_low = round(min(sniper_high, max(last_c, h1_zone.zone_low - atr_m5 * 0.25)), digits)
            optimal = round((sniper_low + sniper_high) / 2.0, digits)
            pattern_desc = "Sweep likuiditas + Rejection Bearish" if is_pin_bar else "Rejection + Bearish Engulfing"
            return M5ConfirmationResult(
                confirmed=True,
                pattern_name="SWEEP_REJECTION",
                in_h1_zone=True,
                has_rejection=True,
                has_choch=has_choch,
                has_bos=has_bos,
                has_retest=True,
                entry_low=sniper_low,
                entry_high=sniper_high,
                optimal_entry=optimal,
                swing_sl_base=swing_sl_base,
                confirmation_label=f"{pattern_desc} di zona H1 (Sniper Zero-Floating)",
                m5_structure_label="Penolakan kuat & struktur mulai turun",
                detail_reason=f"Harga menyentuh {h1_zone.zone_type} lalu membentuk {pattern_desc} pada candle M5 tertutup.",
            )

        return M5ConfirmationResult(
            confirmed=False,
            pattern_name="MENUNGGU",
            in_h1_zone=True,
            has_rejection=has_rejection,
            has_choch=has_choch,
            has_bos=has_bos,
            has_retest=has_retest,
            swing_sl_base=swing_sl_base,
            detail_reason="Harga sudah di area H1, menunggu candle M5 bearish rejection atau CHOCH + retest.",
        )

    # ------------------------------------------------------------------
    # ORKESTRASI EVALUASI LENGKAP (A - I)
    # ------------------------------------------------------------------
    def evaluate(
        self,
        h4_data: SymbolMarketData,
        h1_data: SymbolMarketData,
        m5_data: SymbolMarketData,
        max_spread_points: float,
        news_safe: bool = True,
        news_reason: str = "",
    ) -> StrategyEvaluation:
        """Menjalankan evaluasi lengkap H4 -> H1 -> M5 + seluruh filter tambahan."""
        pair = m5_data.pair.upper()
        digits = m5_data.digits
        point = m5_data.point
        pip_size = infer_pip_size(pair, point, digits)

        m5_closed = _closed_candles(m5_data.ohlcv, drop_forming=self.drop_forming_candle)
        atr_m5 = float(FeatureEngine._calculate_atr(m5_closed, 14).iloc[-1])
        last_m5_time = m5_closed["time"].iloc[-1]
        current_price = round((m5_data.bid + m5_data.ask) / 2.0, digits) if m5_data.ask > 0 else round(float(m5_data.ohlcv["close"].iloc[-1]), digits)

        # 1. Evaluasi H4
        h4 = self.analyze_h4_trend(h4_data)
        base_eval = StrategyEvaluation(
            pair=pair,
            digits=digits,
            point=point,
            pip_size=pip_size,
            source=m5_data.source,
            current_price=current_price,
            bid=m5_data.bid,
            ask=m5_data.ask,
            spread_points=m5_data.current_spread_points,
            max_spread_points=max_spread_points,
            candle_time_utc=_to_utc_iso(last_m5_time),
            candle_time_wib=_format_wib(last_m5_time),
            atr_m5=round(atr_m5, digits + 1),
            atr_h1=0.0,
            stage="NONE",
            direction="NETRAL",
            h4=h4,
            lot_size=self.recommended_lot_size,
        )

        if h4.direction == "MENDATAR":
            base_eval.filter_failures.append(h4.reason)
            base_eval.summary_reason = h4.reason
            return base_eval

        base_eval.direction = "BELI" if h4.direction == "NAIK" else "JUAL"

        # 2. Evaluasi H1 (Area potensial + target struktural)
        h1_zone, atr_h1, h1_note = self.analyze_h1_zones_and_targets(h1_data, h4, current_price)
        base_eval.atr_h1 = atr_h1
        base_eval.h1_zone = h1_zone
        if h1_zone is None:
            base_eval.filter_failures.append(h1_note)
            base_eval.summary_reason = h1_note
            return base_eval

        # Hitung jarak harga saat ini ke area H1
        if h1_zone.zone_low <= current_price <= h1_zone.zone_high:
            dist_price = 0.0
        else:
            dist_price = min(abs(current_price - h1_zone.zone_low), abs(current_price - h1_zone.zone_high))
        base_eval.distance_to_zone_price = round(dist_price, digits)
        base_eval.distance_to_zone_pips = round(dist_price / pip_size, 1) if pip_size > 0 else 0.0
        base_eval.tp1 = h1_zone.tp1
        base_eval.tp2 = h1_zone.tp2
        base_eval.extended_target = h1_zone.extended_h4_target

        # Cek filter berita & spread (Bagian I.4 & I.6)
        if not news_safe:
            base_eval.filter_failures.append(news_reason)
        if m5_data.current_spread_points > max_spread_points:
            base_eval.filter_failures.append(
                f"Spread aktual ({m5_data.current_spread_points:.1f} pts) melebihi batas wajar ({max_spread_points:.1f} pts)."
            )

        # 3. Evaluasi M5
        m5_conf = self.analyze_m5_confirmation(m5_data, h1_zone, atr_m5)
        base_eval.m5 = m5_conf

        # Hitung estimasi SL berbasis swing M5 + buffer ATR M5 (Bagian G)
        buffer_price = max(atr_m5 * self.sl_atr_buffer_multiplier, point * 10)
        spread_price = m5_data.current_spread_points * point
        max_sl_pips = self._get_max_sl_pips(pair)

        if m5_conf.confirmed:
            entry_ref = m5_conf.optimal_entry
            if h1_zone.direction == "BELI":
                sl_price = round(min(m5_conf.swing_sl_base, h1_zone.zone_low) - buffer_price, digits)
                risk_dist = entry_ref - sl_price
                reward1_net = (h1_zone.tp1 - entry_ref) - spread_price
                reward2_net = (h1_zone.tp2 - entry_ref) - spread_price
            else:
                sl_price = round(max(m5_conf.swing_sl_base, h1_zone.zone_high) + buffer_price, digits)
                risk_dist = sl_price - entry_ref
                reward1_net = (entry_ref - h1_zone.tp1) - spread_price
                reward2_net = (entry_ref - h1_zone.tp2) - spread_price

            sl_pips = round(risk_dist / pip_size, 1) if pip_size > 0 else 0.0
            tp1_pips = round(max(0.0, reward1_net) / pip_size, 1) if pip_size > 0 else 0.0
            tp2_pips = round(max(0.0, reward2_net) / pip_size, 1) if pip_size > 0 else 0.0
            rr1 = round(reward1_net / risk_dist, 2) if risk_dist > 0 else 0.0
            rr2 = round(reward2_net / risk_dist, 2) if risk_dist > 0 else 0.0

            base_eval.entry_low = m5_conf.entry_low
            base_eval.entry_high = m5_conf.entry_high
            base_eval.optimal_entry = entry_ref
            base_eval.stop_loss = sl_price
            base_eval.sl_pips = sl_pips
            base_eval.tp1_pips = tp1_pips
            base_eval.tp2_pips = tp2_pips
            base_eval.rr_tp1 = rr1
            base_eval.rr_tp2 = rr2

            # Filter I.5: harga saat ini belum lari terlalu jauh dari area entry
            drift = abs(current_price - entry_ref)
            if atr_m5 > 0 and drift > (atr_m5 * self.max_entry_drift_atr):
                base_eval.filter_failures.append(
                    f"Harga sudah bergerak terlalu jauh ({drift:.{digits}f}) dari area entry optimal."
                )

            # Filter G: jarak SL valid & tidak terlalu lebar
            if risk_dist <= 0 or sl_pips <= 0:
                base_eval.filter_failures.append("Struktur Stop Loss tidak valid terhadap harga entry.")
            elif sl_pips > max_sl_pips:
                base_eval.filter_failures.append(
                    f"Jarak SL ({sl_pips:.1f} pip) melebihi batas manajemen risiko ({max_sl_pips:.0f} pip)."
                )

            # Filter H & I.8: R:R bersih minimal 1:2 setelah spread (TP1 atau TP2 memenuhi, minimal TP1 >= 1:1.5 dan TP2 >= 1:2, atau TP1 >= 1:2)
            # Sesuai spesifikasi: pastikan potensi keuntungan minimal 2x risiko (cek TP1 >= min_rr_ratio)
            if rr1 < self.min_rr_ratio:
                base_eval.filter_failures.append(
                    f"Rasio risiko:keuntungan TP1 (1:{rr1:.2f}) di bawah syarat minimal 1:{self.min_rr_ratio:.1f} setelah spread."
                )

            if not base_eval.filter_failures:
                base_eval.stage = "TERKONFIRMASI"
                base_eval.summary_reason = m5_conf.detail_reason
                return base_eval

            # Gagal filter tambahan -> batal jadi sinyal terkonfirmasi
            base_eval.stage = "NONE"
            base_eval.summary_reason = "; ".join(base_eval.filter_failures)
            return base_eval

        # 4. Belum konfirmasi final M5 -> cek Tahap 1: PERINGATAN POTENSI ENTRY (Bagian E)
        proximity_limit = max(atr_m5 * self.proximity_atr_multiplier, pip_size * 5)
        if dist_price <= proximity_limit and not base_eval.filter_failures:
            base_eval.stage = "PERINGATAN_POTENSI"
            base_eval.entry_low = h1_zone.zone_low
            base_eval.entry_high = h1_zone.zone_high
            base_eval.optimal_entry = round(h1_zone.mid_price, digits)
            # Estimasi SL berbasis swing M5 jika tersedia atau batas zona H1 + buffer
            if h1_zone.direction == "BELI":
                base_sl = m5_conf.swing_sl_base if m5_conf.swing_sl_base > 0 else h1_zone.zone_low
                base_eval.stop_loss = round(min(base_sl, h1_zone.zone_low) - buffer_price, digits)
            else:
                base_sl = m5_conf.swing_sl_base if m5_conf.swing_sl_base > 0 else h1_zone.zone_high
                base_eval.stop_loss = round(max(base_sl, h1_zone.zone_high) + buffer_price, digits)
            base_eval.summary_reason = (
                f"Harga mendekati {h1_zone.zone_type} ({h1_zone.zone_low:.{digits}f} – {h1_zone.zone_high:.{digits}f}), "
                f"jarak {dist_price:.{digits}f} (~{base_eval.distance_to_zone_pips:.1f} pip). {m5_conf.detail_reason}"
            )
            return base_eval

        base_eval.stage = "NONE"
        base_eval.summary_reason = (
            "; ".join(base_eval.filter_failures)
            if base_eval.filter_failures
            else f"Harga masih berjarak {dist_price:.{digits}f} (~{base_eval.distance_to_zone_pips:.1f} pip) dari {h1_zone.zone_type}; menunggu mendekati area."
        )
        return base_eval
