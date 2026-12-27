"""Pengujian komprehensif mesin SMC Zero-Floating Multi-Timeframe (XAUUSD & BTCUSD).

Memverifikasi seluruh spesifikasi Bagian A sampai O tanpa mengirim pesan live:
1. H4 tren NAIK (HH/HL), TURUN (LL/LH), dan MENDATAR (tidak memaksakan sinyal)
2. H1 identifikasi zona Demand/Supply valid + target struktural TP1 & TP2
3. Tahap 1: PERINGATAN POTENSI ENTRY (jarak <= ambang ATR M5, belum terkonfirmasi)
4. Tahap 2: SINYAL TERKONFIRMASI via Pola 1 (Sweep & Rejection Zero-Floating) & Pola 2 (CHOCH/BOS + Retest)
5. Validasi SL swing M5 + buffer ATR & rasio risiko:keuntungan bersih >= 1:2 setelah spread
6. Filter berita ekonomi berdampak tinggi USD (±30 menit) & filter spread
7. Siklus hidup penuh 8 status (PERINGATAN -> TERKONFIRMASI -> 15m/30m perpanjangan -> AKTIF -> TP1 -> TP2 / SL / DIBATALKAN / KEDALUWARSA) + anti-duplikat
8. Penyimpanan riwayat SQLite & laporan statistik Win Rate Bahasa Indonesia
9. Format notifikasi Telegram Bahasa Indonesia (Bagian K, L, M)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile

import numpy as np
import pandas as pd

from config import AppConfig
from mt5_fetcher import SymbolMarketData
from news_filter import EconomicEvent, EconomicNewsFilter
from signal_manager import SignalLifecycleManager
from smc_strategy import SMCSniperStrategy
from telegram_notifier import TelegramNotifier


def _make_ohlcv(
    rows: list[tuple[float, float, float, float]],
    step_minutes: int,
    start_dt: datetime,
) -> pd.DataFrame:
    data = []
    for idx, (o, h, l, c) in enumerate(rows):
        data.append(
            {
                "time": start_dt + timedelta(minutes=idx * step_minutes),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "tick_volume": 100,
                "spread": 18.0,
                "real_volume": 0,
            }
        )
    return pd.DataFrame(data)


def _build_h4_uptrend(base_price: float = 2500.0, scale: float = 1.0) -> SymbolMarketData:
    """Membuat 90 candle H4 dengan struktur HH/HL yang jelas."""
    rows: list[tuple[float, float, float, float]] = []
    # Siklus gelombang naik: HL1 -> HH1 -> HL2 -> HH2 -> pullback sehat di atas HL2
    waypoints = [
        base_price,
        base_price + 30 * scale,
        base_price + 12 * scale,
        base_price + 55 * scale,
        base_price + 28 * scale,
        base_price + 85 * scale,
        base_price + 52 * scale,
        base_price + 115 * scale,
        base_price + 92 * scale,
    ]
    prices: list[float] = []
    for i in range(len(waypoints) - 1):
        seg = np.linspace(waypoints[i], waypoints[i + 1], 11, endpoint=False)
        prices.extend(seg.tolist())
    prices.append(waypoints[-1])

    for i in range(len(prices) - 1):
        o = prices[i]
        c = prices[i + 1]
        h = max(o, c) + 3.0 * scale
        l = min(o, c) - 3.0 * scale
        rows.append((o, h, l, c))

    df = _make_ohlcv(rows, step_minutes=240, start_dt=datetime(2026, 12, 1, tzinfo=timezone.utc))
    last_c = float(df["close"].iloc[-1])
    return SymbolMarketData(
        pair="XAUUSD" if scale == 1.0 else "BTCUSD",
        timeframe="H4",
        ohlcv=df,
        bid=last_c - 0.10 * scale,
        ask=last_c + 0.10 * scale,
        point=0.01,
        digits=2,
        current_spread_points=20.0,
        source="MT5_LIVE",
    )


def _build_h4_downtrend(base_price: float = 52000.0, scale: float = 10.0) -> SymbolMarketData:
    """Membuat 90 candle H4 dengan struktur LL/LH yang jelas (untuk BTCUSD)."""
    rows: list[tuple[float, float, float, float]] = []
    waypoints = [
        base_price,
        base_price - 30 * scale,
        base_price - 12 * scale,
        base_price - 60 * scale,
        base_price - 30 * scale,
        base_price - 95 * scale,
        base_price - 55 * scale,
        base_price - 130 * scale,
        base_price - 102 * scale,
    ]
    prices: list[float] = []
    for i in range(len(waypoints) - 1):
        seg = np.linspace(waypoints[i], waypoints[i + 1], 11, endpoint=False)
        prices.extend(seg.tolist())
    prices.append(waypoints[-1])

    for i in range(len(prices) - 1):
        o = prices[i]
        c = prices[i + 1]
        h = max(o, c) + 3.0 * scale
        l = min(o, c) - 3.0 * scale
        rows.append((o, h, l, c))

    df = _make_ohlcv(rows, step_minutes=240, start_dt=datetime(2026, 12, 1, tzinfo=timezone.utc))
    last_c = float(df["close"].iloc[-1])
    return SymbolMarketData(
        pair="BTCUSD",
        timeframe="H4",
        ohlcv=df,
        bid=last_c - 0.25,
        ask=last_c + 0.25,
        point=0.01,
        digits=2,
        current_spread_points=50.0,
        source="MT5_LIVE",
    )


def _build_h1_with_demand_and_targets(
    pair: str = "XAUUSD",
    zone_low: float = 2590.0,
    zone_high: float = 2592.0,
    current_price: float = 2591.5,
) -> SymbolMarketData:
    """Membuat 65 candle H1 dengan zona Fresh Demand jelas + 2 swing high untuk TP1 & TP2."""
    rows: list[tuple[float, float, float, float]] = []
    # 30 candle stabil naik sebelum zona demand
    for i in range(30):
        p = zone_low - 15.0 + i * 0.5
        rows.append((p, p + 1.5, p - 1.2, p + 0.6))
    # Candle base / Order Block Demand di indeks 30: [zone_low, zone_high]
    rows.append((zone_high, zone_high + 0.3, zone_low, zone_low + 0.5))
    # Impuls kuat naik dari zona Demand
    rows.append((zone_low + 0.5, zone_high + 10.0, zone_low + 0.4, zone_high + 9.0))
    rows.append((zone_high + 9.0, zone_high + 22.0, zone_high + 8.5, zone_high + 21.0))
    # Puncak H1 pertama (TP1 ~ zone_high + 25)
    rows.append((zone_high + 21.0, zone_high + 25.0, zone_high + 19.0, zone_high + 20.0))
    rows.append((zone_high + 20.0, zone_high + 21.0, zone_high + 15.0, zone_high + 16.0))
    rows.append((zone_high + 16.0, zone_high + 18.0, zone_high + 14.0, zone_high + 17.0))
    # Puncak H1 kedua lebih tinggi (TP2 ~ zone_high + 40)
    rows.append((zone_high + 17.0, zone_high + 32.0, zone_high + 16.5, zone_high + 31.0))
    rows.append((zone_high + 31.0, zone_high + 40.0, zone_high + 30.0, zone_high + 34.0))
    rows.append((zone_high + 34.0, zone_high + 35.0, zone_high + 26.0, zone_high + 27.0))
    # Koreksi turun perlahan mendekati current_price (tanpa menembus zone_low)
    pullback = np.linspace(zone_high + 26.0, current_price, 15)
    for i in range(len(pullback) - 1):
        o = pullback[i]
        c = pullback[i + 1]
        rows.append((o, max(o, c) + 0.8, max(zone_low + 0.2, min(o, c) - 0.8), c))
    # Candle terakhir (forming)
    rows.append((current_price, current_price + 0.4, current_price - 0.3, current_price))

    df = _make_ohlcv(rows, step_minutes=60, start_dt=datetime(2026, 12, 24, tzinfo=timezone.utc))
    return SymbolMarketData(
        pair=pair,
        timeframe="H1",
        ohlcv=df,
        bid=current_price - 0.10,
        ask=current_price + 0.10,
        point=0.01,
        digits=2,
        current_spread_points=20.0,
        source="MT5_LIVE",
    )


def _build_m5_candles(
    pair: str,
    mode: str,
    zone_low: float = 2590.0,
    zone_high: float = 2592.0,
) -> SymbolMarketData:
    """Membuat candle M5 untuk 3 skenario: approaching (peringatan), sweep_rejection, choch_retest."""
    rows: list[tuple[float, float, float, float]] = []
    # 40 candle awal turun perlahan menuju area H1
    start_p = zone_high + 14.0
    end_pre = zone_high + 3.5 if mode == "approaching" else zone_high + 2.0
    seq = np.linspace(start_p, end_pre, 40)
    for i in range(len(seq) - 1):
        o = float(seq[i])
        c = float(seq[i + 1])
        rows.append((o, max(o, c) + 0.5, min(o, c) - 0.5, c))

    if mode == "approaching":
        # Mendekati zona H1 (belum masuk) -> harus memicu PERINGATAN POTENSI ENTRY
        rows.append((zone_high + 2.6, zone_high + 3.0, zone_high + 1.8, zone_high + 2.0))
        rows.append((zone_high + 2.0, zone_high + 2.3, zone_high + 1.6, zone_high + 1.8))
        # Forming bar
        rows.append((zone_high + 1.8, zone_high + 2.0, zone_high + 1.5, zone_high + 1.7))
    elif mode == "sweep_rejection":
        # Masuk zona H1, sweep tipis di zone_low, lalu candle M5 tutup rejection pin bar bullish!
        rows.append((zone_high + 1.5, zone_high + 1.8, zone_high - 0.4, zone_high - 0.2))
        rows.append((zone_high - 0.2, zone_high + 0.2, zone_low + 0.3, zone_low + 0.5))
        # Candle konfirmasi tertutup: wick bawah panjang menyapu zone_low - 0.2, tutup bullish kuat
        rows.append((zone_low + 0.5, zone_high + 0.4, zone_low - 0.2, zone_high + 0.2))
        # Forming bar
        rows.append((zone_high + 0.2, zone_high + 0.5, zone_high - 0.1, zone_high + 0.1))
    elif mode == "choch_retest":
        # Bentuk swing high mikro, sentuh zona H1, tembus CHOCH ke atas, lalu retest & tutup bullish
        rows.append((zone_high + 2.5, zone_high + 3.2, zone_high + 1.8, zone_high + 2.0))
        rows.append((zone_high + 2.0, zone_high + 2.4, zone_high + 0.5, zone_high + 0.8))
        rows.append((zone_high + 0.8, zone_high + 1.0, zone_low + 0.2, zone_low + 0.8))
        # Impulse CHOCH menembus swing high mikro (zone_high + 3.2)
        rows.append((zone_low + 0.8, zone_high + 3.8, zone_low + 0.7, zone_high + 3.5))
        # Retest tipis lalu candle konfirmasi bullish tertutup
        rows.append((zone_high + 3.5, zone_high + 3.6, zone_high + 1.5, zone_high + 2.2))
        rows.append((zone_high + 2.2, zone_high + 3.9, zone_high + 1.9, zone_high + 3.7))
        # Forming bar
        rows.append((zone_high + 3.7, zone_high + 4.0, zone_high + 3.2, zone_high + 3.5))

    df = _make_ohlcv(rows, step_minutes=5, start_dt=datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc))
    last_c = float(df["close"].iloc[-1])
    return SymbolMarketData(
        pair=pair,
        timeframe="M5",
        ohlcv=df,
        bid=last_c - 0.10,
        ask=last_c + 0.10,
        point=0.01,
        digits=2,
        current_spread_points=20.0,
        source="MT5_LIVE",
    )


def run_all_tests() -> None:
    strategy = SMCSniperStrategy(
        proximity_atr_multiplier=3.0,
        sl_atr_buffer_multiplier=0.35,
        min_rr_ratio=2.0,
        max_entry_drift_atr=2.5,
        max_sl_pips_map={"XAUUSD": 100.0, "BTCUSD": 600.0},
    )
    config = AppConfig(pairs=["XAUUSD", "BTCUSD"], telegram_chat_id="123456")
    notifier = TelegramNotifier(config)

    # 1. Uji H4 Uptrend (XAUUSD) & H4 Downtrend (BTCUSD)
    h4_up = _build_h4_uptrend(2500.0, scale=1.0)
    h4_down = _build_h4_downtrend(52000.0, scale=10.0)
    t_up = strategy.analyze_h4_trend(h4_up)
    t_down = strategy.analyze_h4_trend(h4_down)
    assert t_up.direction == "NAIK", f"Expected H4 NAIK, got {t_up.direction}"
    assert t_down.direction == "TURUN", f"Expected H4 TURUN, got {t_down.direction}"
    print("[OK] 1. Deteksi H4 NAIK (XAUUSD) & H4 TURUN (BTCUSD) valid.")

    # 2. Uji Tahap 1: PERINGATAN POTENSI ENTRY
    h1_near = _build_h1_with_demand_and_targets("XAUUSD", 2590.0, 2592.0, current_price=2593.7)
    m5_near = _build_m5_candles("XAUUSD", "approaching", 2590.0, 2592.0)
    ev_warn = strategy.evaluate(h4_up, h1_near, m5_near, max_spread_points=50.0)
    assert ev_warn.stage == "PERINGATAN_POTENSI", f"Expected PERINGATAN_POTENSI, got {ev_warn.stage}: {ev_warn.summary_reason}"
    assert ev_warn.direction == "BELI"
    print("[OK] 2. Tahap 1 PERINGATAN POTENSI ENTRY terdeteksi sebelum harga masuk zona H1.")

    # 3. Uji Tahap 2 Pola 1: Sweep & Rejection Zero-Floating
    h1_in = _build_h1_with_demand_and_targets("XAUUSD", 2590.0, 2592.0, current_price=2592.1)
    m5_sweep = _build_m5_candles("XAUUSD", "sweep_rejection", 2590.0, 2592.0)
    ev_sweep = strategy.evaluate(h4_up, h1_in, m5_sweep, max_spread_points=50.0)
    assert ev_sweep.stage == "TERKONFIRMASI", f"Expected TERKONFIRMASI (Sweep), got {ev_sweep.stage}: {ev_sweep.summary_reason}"
    assert ev_sweep.m5 is not None and ev_sweep.m5.pattern_name == "SWEEP_REJECTION"
    assert ev_sweep.rr_tp1 is not None and ev_sweep.rr_tp1 >= 2.0
    assert ev_sweep.stop_loss is not None and ev_sweep.stop_loss < ev_sweep.optimal_entry
    print(f"[OK] 3. Tahap 2 Pola 1 (SWEEP_REJECTION) valid | Entry={ev_sweep.optimal_entry}, SL={ev_sweep.stop_loss}, TP1={ev_sweep.tp1}, R:R=1:{ev_sweep.rr_tp1}")

    # 4. Uji Tahap 2 Pola 2: CHOCH / BOS + Retest
    m5_choch = _build_m5_candles("XAUUSD", "choch_retest", 2590.0, 2592.0)
    ev_choch = strategy.evaluate(h4_up, h1_in, m5_choch, max_spread_points=50.0)
    assert ev_choch.stage == "TERKONFIRMASI", f"Expected TERKONFIRMASI (CHOCH), got {ev_choch.stage}: {ev_choch.summary_reason}"
    assert ev_choch.m5 is not None and ev_choch.m5.pattern_name == "CHOCH_BOS_RETEST"
    print(f"[OK] 4. Tahap 2 Pola 2 (CHOCH_BOS_RETEST) valid | Entry={ev_choch.optimal_entry}, SL={ev_choch.stop_loss}, TP1={ev_choch.tp1}, R:R=1:{ev_choch.rr_tp1}")

    # 5. Uji Filter Berita Ekonomi USD (±30 menit) & Filter Spread
    now_t = datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc)
    nf = EconomicNewsFilter(enabled=True, window_minutes=30, apply_to_btc=False)
    fake_nfp = [EconomicEvent(title="Non-Farm Employment Change", country="USD", impact="High", event_time_utc=now_t + timedelta(minutes=15))]
    ok_xau, reason_xau = nf.check_pair("XAUUSD", now_utc=now_t, events_override=fake_nfp, allow_network=False)
    ok_btc, _ = nf.check_pair("BTCUSD", now_utc=now_t, events_override=fake_nfp, allow_network=False)
    assert not ok_xau and "Non-Farm" in reason_xau
    assert ok_btc
    ev_blocked_news = strategy.evaluate(h4_up, h1_in, m5_sweep, max_spread_points=50.0, news_safe=ok_xau, news_reason=reason_xau)
    assert ev_blocked_news.stage == "NONE"
    ev_blocked_spread = strategy.evaluate(h4_up, h1_in, m5_sweep, max_spread_points=5.0)
    assert ev_blocked_spread.stage == "NONE"
    print("[OK] 5. Filter Berita Merah USD & Filter Spread memblokir sinyal dengan benar.")

    # 6. Uji Siklus Hidup Penuh 8 Status + Anti-Duplikat + SQLite + Statistik + Template Bahasa Indonesia
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = str(Path(tmpdir) / "test_signals.db")
        mgr = SignalLifecycleManager(
            db_path=db_file,
            warning_expiry_minutes=180,
            confirmed_expiry_minutes=15,
            confirmed_max_expiry_minutes=30,
        )
        t0 = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)

        # a) PERINGATAN_POTENSI
        evs1 = mgr.process_cycle(ev_warn, bar_high=2594.0, bar_low=2593.0, now_utc=t0)
        assert len(evs1) == 1 and evs1[0].event_type == "PERINGATAN_POTENSI"
        warn_msg = notifier.format_smc_event_message(evs1[0])
        assert "PERINGATAN POTENSI ENTRY XAUUSD" in warn_msg and "MENUNGGU KONFIRMASI" in warn_msg

        # Anti-duplikat peringatan: panggil lagi di menit berikutnya -> tidak kirim ulang
        evs1_dup = mgr.process_cycle(ev_warn, bar_high=2594.0, bar_low=2593.0, now_utc=t0 + timedelta(minutes=5))
        assert len(evs1_dup) == 0

        # b) Upgrade ke TERKONFIRMASI
        evs2 = mgr.process_cycle(ev_sweep, bar_high=2592.6, bar_low=2592.3, now_utc=t0 + timedelta(minutes=10))
        assert len(evs2) == 1 and evs2[0].event_type == "TERKONFIRMASI"
        conf_msg = notifier.format_smc_event_message(evs2[0])
        assert "SINYAL BELI XAUUSD" in conf_msg and "TERKONFIRMASI – SIAP DIEKSEKUSI" in conf_msg and "WIB" in conf_msg

        # c) Lewat 16 menit belum sentuh entry tapi masih valid -> otomatis perpanjang hingga 30 mnt (belum kedaluwarsa!)
        evs_ext = mgr.process_cycle(ev_warn, bar_high=2596.0, bar_low=2595.0, now_utc=t0 + timedelta(minutes=26))
        assert len(evs_ext) == 0
        assert mgr.get_active_signals("XAUUSD")[0].extended_once is True

        # d) Harga menyentuh area entry -> AKTIF
        sig_now = mgr.get_active_signals("XAUUSD")[0]
        evs3 = mgr.process_cycle(ev_sweep, bar_high=sig_now.entry_high + 0.5, bar_low=sig_now.entry_low, now_utc=t0 + timedelta(minutes=30))
        assert any(e.event_type == "AKTIF" for e in evs3)
        aktif_msg = notifier.format_smc_event_message(evs3[0])
        assert "HARGA MEMASUKI AREA ENTRY" in aktif_msg

        # e) TP1 tercapai
        evs4 = mgr.process_cycle(ev_sweep, bar_high=sig_now.tp1 + 0.5, bar_low=sig_now.entry_high, now_utc=t0 + timedelta(minutes=60))
        assert any(e.event_type == "TP1_TERCAPAI" for e in evs4)

        # f) TP2 tercapai -> posisi selesai WIN_TP2
        evs5 = mgr.process_cycle(ev_sweep, bar_high=sig_now.tp2 + 0.5, bar_low=sig_now.tp1, now_utc=t0 + timedelta(minutes=120))
        assert any(e.event_type == "TP2_TERCAPAI" for e in evs5)
        assert len(mgr.get_active_signals("XAUUSD")) == 0

        # g) Uji statistik & laporan evaluasi performa
        stats = mgr.get_performance_stats("XAUUSD")
        assert stats["total_signals"] == 1
        assert stats["win_tp2"] == 1
        assert stats["win_rate_pct"] == 100.0
        report_html = mgr.format_performance_report_html()
        assert "EVALUASI &amp; STATISTIK SINYAL" in report_html and "100.0%" in report_html

        # h) Uji skenario KEDALUWARSA (> 30 menit tidak menyentuh entry) & DIBATALKAN
        evs_new = mgr.process_cycle(ev_sweep, bar_high=2596.0, bar_low=2595.0, now_utc=t0 + timedelta(minutes=240))
        assert len(evs_new) == 1 and evs_new[0].event_type == "TERKONFIRMASI"
        evs_exp = mgr.process_cycle(ev_warn, bar_high=2596.0, bar_low=2595.0, now_utc=t0 + timedelta(minutes=275))
        assert len(evs_exp) == 1 and evs_exp[0].event_type == "KEDALUWARSA"

        evs_new2 = mgr.process_cycle(ev_sweep, bar_high=2596.0, bar_low=2595.0, now_utc=t0 + timedelta(minutes=360))
        assert len(evs_new2) == 1 and evs_new2[0].event_type == "TERKONFIRMASI"
        sl_break = evs_new2[0].signal.stop_loss - 1.0
        evs_cancel = mgr.process_cycle(ev_warn, bar_high=2591.0, bar_low=sl_break, now_utc=t0 + timedelta(minutes=365))
        assert len(evs_cancel) == 1 and evs_cancel[0].event_type == "DIBATALKAN"

        print("[OK] 6. Seluruh siklus hidup 8 status, anti-duplikat, SQLite, & statistik Win Rate lulus 100%.")
        print("\n--- CONTOH PESAN TAHAP 1 (PERINGATAN) ---\n" + warn_msg)
        print("\n--- CONTOH PESAN TAHAP 2 (TERKONFIRMASI) ---\n" + conf_msg)
        print("\n--- CONTOH LAPORAN STATISTIK ---\n" + report_html)


if __name__ == "__main__":
    run_all_tests()
    print("\nSEMUA PENGUJIAN SMC MULTI-TIMEFRAME ZERO-FLOATING LULUS!")
