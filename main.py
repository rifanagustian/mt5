"""Orkestrator utama 24/7 `mt5-gemini-telegram-analyst` (H4/H1 -> M5 S&R + S&D).

Fitur utama:
1. Listener perintah Telegram real-time 24/7 (`telegram_bot_controller.py`):
   - `/start` atau `/on`  -> aktifkan pemantauan otomatis & LANGSUNG analisa XAUUSD
   - `/analisa`           -> jalankan analisa on-demand saat itu juga
   - `/off`               -> jeda pengiriman otomatis (bot tetap siaga 24/7)
   - `/status`            -> tampilkan status sistem, target pips, & candle terakhir
2. Pemantauan pasar kontinu 24/7 (default cek setiap 30 detik):
   - Mengambil 200 candle H4, H1, dan M5 secara read-only
   - Begitu terbentuk candle M5 baru (dan status ON), langsung memanggil Gemini API
     + guardrail risiko/pips lalu mengirim laporan ke seluruh Chat ID terdaftar
   - Anti-spam pra-LLM melewati panggilan Gemini saat candle M5 belum berubah
     sehingga aman berjalan setiap waktu tanpa memboroskan kuota API

Contoh penggunaan:
    python main.py                  # Jalankan mode 24/7 penuh + perintah Telegram
    python main.py --once --force   # Jalankan 1 siklus sekarang lalu keluar
    python main.py --poll-seconds 30
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any

from config import AppConfig, ConfigValidationError, load_config
from feature_engine import FeatureEngine
from gemini_analyst import GeminiAnalyst
from mt5_fetcher import MT5Fetcher
from news_filter import EconomicNewsFilter
from signal_manager import SignalLifecycleManager
from smc_strategy import SMCSniperStrategy
from telegram_bot_controller import TelegramCommandListener
from telegram_notifier import TelegramNotifier

# Event global untuk menghentikan loop & listener secara rapi (SIGINT/SIGTERM)
_SHUTDOWN_EVENT = threading.Event()


def setup_logging(log_file: str, log_level: str) -> logging.Logger:
    """Mengatur logging ke console dan file berotasi."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)
    root_logger.handlers.clear()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    return logging.getLogger("main")


def _register_signal_handlers(logger: logging.Logger) -> None:
    """Mendaftarkan penangkap sinyal Ctrl+C / SIGTERM agar shutdown bersih."""

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Sinyal berhenti diterima (%s). Menutup aplikasi...", signum)
        _SHUTDOWN_EVENT.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)


def parse_args() -> argparse.Namespace:
    """Mendefinisikan argumen baris perintah (CLI)."""
    parser = argparse.ArgumentParser(
        description="Analisis Top-Down XAUUSD 24/7 (H4/H1 -> M5 S&R+S&D) + Kontrol Telegram."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Jalankan satu siklus analisis lalu keluar.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Paksa analisis & kirim Telegram meski candle M5 belum berubah.",
    )
    parser.add_argument(
        "--check-commands",
        action="store_true",
        help="Periksa inbox perintah Telegram sekali sebelum siklus --once (untuk GitHub Actions/Cron).",
    )
    parser.add_argument(
        "--delete-chat-id",
        type=str,
        default=None,
        help="Chat ID pesan loading sementara yang akan dihapus otomatis setelah sinyal terkirim.",
    )
    parser.add_argument(
        "--delete-message-id",
        type=str,
        default=None,
        help="Message ID pesan loading sementara yang akan dihapus otomatis setelah sinyal terkirim.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Override interval scheduler dalam menit (mengatur poll = interval*60 detik).",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=None,
        help="Override interval cek candle M5 dalam detik (minimal 5 detik, default 30).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Jalankan analisis tanpa mengirim pesan live ke Telegram.",
    )
    parser.add_argument(
        "--csv-fallback",
        action="store_true",
        help="Paksa pembacaan data pasar dari file CSV lokal.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Tampilkan laporan statistik & evaluasi performa sinyal lalu keluar.",
    )
    return parser.parse_args()


def run_smc_cycle(
    config: AppConfig,
    fetcher: MT5Fetcher,
    strategy: SMCSniperStrategy,
    news_filter: EconomicNewsFilter,
    signal_manager: SignalLifecycleManager,
    notifier: TelegramNotifier,
    dry_run: bool,
    logger: logging.Logger,
    force: bool = False,
    target_chat_ids: list[str] | None = None,
    analysis_lock: threading.Lock | None = None,
) -> dict[str, int]:
    """Menjalankan satu siklus algoritmik SMC Zero-Floating (H4 -> H1 -> M5 + 8 Status)."""
    stats = {"processed": 0, "sent": 0, "skipped": 0, "errors": 0}
    start_time = time.monotonic()

    lock = analysis_lock or threading.Lock()
    with lock:
        logger.info(
            "Memulai siklus SMC MTF | Pairs=%s | Sumber=%s | DryRun=%s | Force=%s",
            config.pairs,
            fetcher.active_source,
            dry_run,
            force,
        )

        for pair in config.pairs:
            if _SHUTDOWN_EVENT.is_set():
                logger.info("Siklus dihentikan lebih awal karena sinyal shutdown.")
                return stats

            try:
                max_spread = config.get_max_spread_points(pair)
                h4_raw = fetcher.fetch_ohlcv(pair, "H4", config.candle_count)
                h1_raw = fetcher.fetch_ohlcv(pair, "H1", config.candle_count)
                m5_raw = fetcher.fetch_ohlcv(pair, config.entry_timeframe, config.candle_count)

                # Filter berita berdampak tinggi (USD High-Impact News)
                news_safe, news_reason = news_filter.check_pair(
                    pair, allow_network=not fetcher.is_csv_fallback
                )

                evaluation = strategy.evaluate(
                    h4_data=h4_raw,
                    h1_data=h1_raw,
                    m5_data=m5_raw,
                    max_spread_points=max_spread,
                    news_safe=news_safe,
                    news_reason=news_reason,
                )

                # Gunakan high/low candle M5 terbaru agar sentuhan entry/TP/SL akurat
                last_bar = m5_raw.ohlcv.iloc[-1]
                bar_high = float(last_bar["high"])
                bar_low = float(last_bar["low"])

                events = signal_manager.process_cycle(
                    evaluation=evaluation,
                    bar_high=bar_high,
                    bar_low=bar_low,
                )

                stats["processed"] += 1
                for ev in events:
                    html_msg = notifier.format_smc_event_message(ev)
                    outcome = notifier.broadcast_html(
                        html_msg,
                        dry_run=dry_run,
                        target_chat_ids=target_chat_ids,
                    )
                    if outcome.get("sent"):
                        stats["sent"] += 1
                    if dry_run:
                        logger.info(
                            "Preview Event SMC [%s | %s]:\n%s",
                            pair,
                            ev.event_type,
                            html_msg,
                        )

                # Jika dipicu manual (/analisa atau /start) dan tidak ada event baru,
                # tetap kirim ringkasan kondisi H4/H1/M5 terkini agar pengguna tahu status pasar
                if force and not events:
                    active_sigs = signal_manager.get_active_signals(pair)
                    snap_msg = notifier.format_smc_snapshot_message(evaluation, active_sigs)
                    outcome = notifier.broadcast_html(
                        snap_msg,
                        dry_run=dry_run,
                        target_chat_ids=target_chat_ids,
                    )
                    if outcome.get("sent"):
                        stats["sent"] += 1
                    if dry_run:
                        logger.info("Preview Snapshot SMC [%s]:\n%s", pair, snap_msg)
                elif not events:
                    stats["skipped"] += 1
                    logger.info(
                        "SMC %s: %s (stage=%s, H4=%s)",
                        pair,
                        evaluation.summary_reason,
                        evaluation.stage,
                        evaluation.h4.direction,
                    )
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                logger.exception(
                    "Terjadi kesalahan saat memproses siklus SMC %s: %s",
                    pair,
                    exc,
                )

    elapsed = time.monotonic() - start_time
    logger.info(
        "Siklus SMC selesai dalam %.2f detik | Diproses=%d | Terkirim=%d | Dilewati=%d | Error=%d",
        elapsed,
        stats["processed"],
        stats["sent"],
        stats["skipped"],
        stats["errors"],
    )
    return stats


def run_analysis_cycle(
    config: AppConfig,
    fetcher: MT5Fetcher,
    feature_engine: FeatureEngine,
    analyst: GeminiAnalyst,
    notifier: TelegramNotifier,
    dry_run: bool,
    logger: logging.Logger,
    force: bool = False,
    target_chat_ids: list[str] | None = None,
    update_state: bool = True,
    analysis_lock: threading.Lock | None = None,
) -> dict[str, int]:
    """Menjalankan satu siklus Top-Down Multi-Timeframe (H4/H1 -> M5) per pair."""
    stats = {"processed": 0, "sent": 0, "skipped": 0, "errors": 0}
    start_time = time.monotonic()

    lock = analysis_lock or threading.Lock()
    with lock:
        logger.info(
            "Memulai siklus MTF | Pairs=%s | Tren=%s | Entry=%s | Sumber=%s | DryRun=%s | Force=%s",
            config.pairs,
            config.trend_timeframes,
            config.entry_timeframe,
            fetcher.active_source,
            dry_run,
            force,
        )

        for pair in config.pairs:
            if _SHUTDOWN_EVENT.is_set():
                logger.info("Siklus dihentikan lebih awal karena sinyal shutdown.")
                return stats

            try:
                max_spread = config.get_max_spread_points(pair)

                # 1. Ambil data H4, H1 (tren mayor) dan M5 (eksekusi entry)
                h4_raw = fetcher.fetch_ohlcv(pair, "H4", config.candle_count)
                h1_raw = fetcher.fetch_ohlcv(pair, "H1", config.candle_count)
                m5_raw = fetcher.fetch_ohlcv(pair, config.entry_timeframe, config.candle_count)

                # 2. Ekstrak indikator + S&R + S&D di ketiga timeframe
                h4_feat = feature_engine.compute(h4_raw, max_spread_points=max_spread)
                h1_feat = feature_engine.compute(h1_raw, max_spread_points=max_spread)
                m5_feat = feature_engine.compute(m5_raw, max_spread_points=max_spread)

                mtf_summary = feature_engine.build_mtf_summary(
                    h4=h4_feat,
                    h1=h1_feat,
                    m5=m5_feat,
                    min_tp1_pips=config.min_tp1_pips,
                    max_safe_tp_pips=config.max_safe_tp_pips,
                    max_sl_pips=config.max_sl_pips,
                )

                # 3. Cek anti-spam pra-LLM agar hemat kuota Gemini jika candle M5 sama
                if not force:
                    allowed, skip_reason = notifier.should_process_candle(
                        pair, mtf_summary.timeframe_label, mtf_summary.last_candle_time
                    )
                    if not allowed:
                        stats["skipped"] += 1
                        logger.debug(
                            "Melewati panggilan Gemini untuk %s (%s): %s",
                            pair,
                            mtf_summary.timeframe_label,
                            skip_reason,
                        )
                        continue

                # 4. Analisis Multi-Timeframe via Gemini API + Guardrail Pips/Risiko
                result = analyst.analyze_mtf(mtf_summary)

                # Mode otomatis 24/7: jika SEND_ONLY_VALID_SIGNALS=true dan hasilnya
                # NO_TRADE / WAIT, catat candle saja tanpa spam Telegram
                if (
                    not force
                    and config.send_only_valid_signals
                    and result.guardrail_triggered
                ):
                    if update_state:
                        notifier.record_sent(result)
                    stats["processed"] += 1
                    stats["skipped"] += 1
                    logger.info(
                        "Hasil %s (%s) = NO_TRADE / WAIT; tidak dikirim otomatis "
                        "(SEND_ONLY_VALID_SIGNALS=true).",
                        pair,
                        mtf_summary.timeframe_label,
                    )
                    continue

                # 5. Kirim laporan ke penerima Telegram (semua ID atau peminta perintah)
                send_outcome = notifier.send_analysis(
                    result,
                    dry_run=dry_run,
                    force=force,
                    target_chat_ids=target_chat_ids,
                    update_state=update_state,
                )

                stats["processed"] += 1
                if send_outcome.get("sent"):
                    stats["sent"] += 1
                elif send_outcome.get("skipped"):
                    stats["skipped"] += 1

                if dry_run and send_outcome.get("message"):
                    logger.info(
                        "Preview pesan MTF [%s]:\n%s",
                        pair,
                        send_outcome["message"],
                    )
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                logger.exception(
                    "Terjadi kesalahan saat memproses siklus MTF %s: %s",
                    pair,
                    exc,
                )

    elapsed = time.monotonic() - start_time
    logger.info(
        "Siklus MTF selesai dalam %.2f detik | Diproses=%d | Terkirim=%d | Dilewati=%d | Error=%d",
        elapsed,
        stats["processed"],
        stats["sent"],
        stats["skipped"],
        stats["errors"],
    )
    return stats


def main() -> int:
    """Titik masuk utama aplikasi."""
    args = parse_args()

    try:
        config = load_config(require_live_credentials=not args.dry_run)
    except ConfigValidationError as exc:
        print(f"[ERROR KONFIGURASI]\n{exc}", file=sys.stderr)
        return 1

    if args.csv_fallback:
        config.force_csv_fallback = True
    if args.interval is not None:
        if args.interval < 1:
            print("[ERROR] Argumen --interval minimal 1 menit.", file=sys.stderr)
            return 1
        config.schedule_interval_minutes = args.interval
        config.poll_interval_seconds = args.interval * 60
    if args.poll_seconds is not None:
        if args.poll_seconds < 5:
            print("[ERROR] Argumen --poll-seconds minimal 5 detik.", file=sys.stderr)
            return 1
        config.poll_interval_seconds = args.poll_seconds

    logger = setup_logging(config.log_file, config.log_level)
    _register_signal_handlers(logger)

    logger.info("Memulai mt5-gemini-telegram-analyst | Config=%s", config.redacted_summary())

    fetcher = MT5Fetcher(config)
    feature_engine = FeatureEngine()
    analyst = GeminiAnalyst(config) if config.engine_mode == "gemini" else None
    smc_strategy = SMCSniperStrategy(
        proximity_atr_multiplier=config.proximity_atr_multiplier,
        sl_atr_buffer_multiplier=config.sl_atr_buffer_multiplier,
        min_rr_ratio=config.min_rr_ratio,
        max_entry_drift_atr=config.max_entry_drift_atr,
        max_sl_pips_map={
            "XAUUSD": config.max_sl_pips,
            "BTCUSD": config.max_sl_pips_btc,
        },
        default_max_sl_pips=config.max_sl_pips,
        recommended_lot_size=config.recommended_lot_size,
    )
    news_filter = EconomicNewsFilter(
        enabled=config.enable_news_filter,
        window_minutes=config.news_window_minutes,
        cache_file=config.news_cache_file,
        apply_to_btc=config.apply_news_filter_to_btc,
    )
    signal_manager = SignalLifecycleManager(
        db_path=config.signals_db_file,
        warning_expiry_minutes=config.warning_expiry_minutes,
        confirmed_expiry_minutes=config.confirmed_expiry_minutes,
        confirmed_max_expiry_minutes=config.confirmed_max_expiry_minutes,
    )
    notifier = TelegramNotifier(config)
    analysis_lock = threading.Lock()
    controller: TelegramCommandListener | None = None

    if args.stats:
        print(signal_manager.format_performance_report_html())
        return 0

    def _run_cycle(force_flag: bool, target_ids: list[str] | None = None, update_st: bool = True) -> dict[str, int]:
        if config.engine_mode == "smc":
            return run_smc_cycle(
                config=config,
                fetcher=fetcher,
                strategy=smc_strategy,
                news_filter=news_filter,
                signal_manager=signal_manager,
                notifier=notifier,
                dry_run=args.dry_run,
                logger=logger,
                force=force_flag,
                target_chat_ids=target_ids,
                analysis_lock=analysis_lock,
            )
        assert analyst is not None
        return run_analysis_cycle(
            config=config,
            fetcher=fetcher,
            feature_engine=feature_engine,
            analyst=analyst,
            notifier=notifier,
            dry_run=args.dry_run,
            logger=logger,
            force=force_flag,
            target_chat_ids=target_ids,
            update_state=update_st,
            analysis_lock=analysis_lock,
        )

    try:
        fetcher.connect()

        # Callback on-demand ketika user mengirim /start, /on, atau /analisa di Telegram
        # Hasil analisis langsung dikirim ke seluruh penerima Telegram terdaftar
        def _handle_analyze_now(_reply_chat_id: str) -> None:
            _run_cycle(force_flag=True, target_ids=None, update_st=False)

        def _get_status_info() -> dict[str, Any]:
            state_key = notifier._state_key(config.pairs[0], "H4/H1 -> M5")
            last_candle = notifier._state.get(state_key, {}).get("last_candle_time", "-")
            return {
                "source": fetcher.active_source,
                "last_candle_time": last_candle,
            }

        def _get_stats_report() -> str:
            return signal_manager.format_performance_report_html()

        if args.once:
            already_analyzed = False
            is_active = True

            # Mode GitHub Actions / Cron: cek inbox perintah Telegram sekali
            if args.check_commands and config.enable_telegram_commands and not args.dry_run:
                controller = TelegramCommandListener(
                    config=config,
                    notifier=notifier,
                    on_analyze_now=_handle_analyze_now,
                    get_status_info=_get_status_info,
                    get_stats_report=_get_stats_report,
                    shutdown_event=_SHUTDOWN_EVENT,
                )
                actions = controller.poll_once()
                already_analyzed = any(
                    act in {"ON_AND_ANALYZE", "ANALYZE_NOW"} for act in actions
                )
                is_active = controller.is_enabled

            if args.force and not already_analyzed:
                _run_cycle(force_flag=True)
            elif is_active and not already_analyzed:
                _run_cycle(force_flag=False)
            elif not is_active:
                logger.info(
                    "Siklus otomatis dilewati karena status sistem sedang OFF (/off)."
                )

            # Hapus otomatis pesan loading dari Cloudflare Worker setelah hasil analisis terkirim
            loading_chat_id = (
                args.delete_chat_id or os.getenv("LOADING_CHAT_ID", "")
            ).strip()
            loading_msg_id = (
                args.delete_message_id or os.getenv("LOADING_MESSAGE_ID", "")
            ).strip()
            if loading_chat_id and loading_msg_id and not args.dry_run:
                notifier.delete_message(loading_chat_id, loading_msg_id)
            return 0

        # Jalankan listener perintah Telegram real-time 24/7 di background thread
        if config.enable_telegram_commands and not args.dry_run:
            controller = TelegramCommandListener(
                config=config,
                notifier=notifier,
                on_analyze_now=_handle_analyze_now,
                get_status_info=_get_status_info,
                get_stats_report=_get_stats_report,
                shutdown_event=_SHUTDOWN_EVENT,
            )
            controller.start()

        poll_seconds = config.poll_interval_seconds
        logger.info(
            "Monitor pasar 24/7 aktif (mode=%s | cek setiap %d detik | perintah Telegram real-time: %s). "
            "Tekan Ctrl+C untuk berhenti.",
            config.engine_mode.upper(),
            poll_seconds,
            "AKTIF" if controller is not None else "NONAKTIF",
        )

        while not _SHUTDOWN_EVENT.is_set():
            is_active = controller.is_enabled if controller is not None else True
            if is_active:
                _run_cycle(force_flag=False)
            else:
                logger.debug("Pemantauan otomatis dijeda (OFF); menunggu perintah /on atau /start.")

            if _SHUTDOWN_EVENT.wait(timeout=poll_seconds):
                break
    finally:
        if controller is not None:
            controller.stop()
        fetcher.disconnect()
        logger.info("Aplikasi berhenti dengan bersih.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
