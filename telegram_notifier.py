"""Modul notifikasi Telegram Bot API dengan HTML escaping aman dan anti-spam.

Mengirim hasil analisis terstruktur (Single-TF maupun Multi-Timeframe H4/H1 -> M5
berbasis S&R dan S&D) dari `GeminiAnalyst` ke satu atau beberapa Chat ID Telegram
melalui endpoint `sendMessage` (`parse_mode="HTML"`).

Mendukung:
- Broadcast ke banyak Chat ID dengan isolasi error per penerima
- Retry otomatis untuk error jaringan sementara (mis. ConnectionResetError 10054)
- Sanitasi token bot agar tidak pernah bocor di log
- Anti-spam berbasis timestamp candle terakhir & cooldown (termasuk pengecekan
  pra-LLM `should_process_candle` untuk menghemat kuota Gemini API)
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import logging
from pathlib import Path
import time
from typing import Any

import requests

from config import AppConfig
from gemini_analyst import AnalysisResult
from signal_manager import SignalStatusEvent, TrackedSignal
from smc_strategy import StrategyEvaluation

logger = logging.getLogger(__name__)

# Batas panjang pesan maksimum Telegram Bot API
TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def _escape_html(text: str) -> str:
    """Melakukan escape karakter HTML agar aman untuk `parse_mode='HTML'`."""
    return html.escape(str(text), quote=False)


def _format_price(value: float, digits: int) -> str:
    """Memformat angka harga sesuai presisi desimal instrumen."""
    return f"{value:.{max(0, digits)}f}"


def _format_levels(levels: list[float], digits: int) -> str:
    """Memformat daftar level support/resistance menjadi string ringkas."""
    if not levels:
        return "-"
    return " | ".join(_format_price(level, digits) for level in levels)


def _format_sd_list(zones: list[str]) -> str:
    """Memformat daftar zona Supply/Demand menjadi string ringkas."""
    if not zones:
        return "-"
    return "\n".join(f"  • {_escape_html(z)}" for z in zones[:3])


class TelegramNotifier:
    """Pengirim laporan analisis pasar ke Telegram dengan mekanisme anti-spam."""

    def __init__(
        self,
        config: AppConfig,
        timeout_seconds: int = 15,
        max_retries: int = 2,
    ) -> None:
        self.config = config
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, max_retries)
        self.state_path = Path(config.cooldown_state_file)
        self._state: dict[str, dict[str, str]] = self._load_state()

    def _load_state(self) -> dict[str, dict[str, str]]:
        """Memuat riwayat sinyal terkirim dari file JSON lokal."""
        if not self.state_path.exists():
            return {}
        try:
            with self.state_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Gagal membaca state cooldown di %s (%s); memulai state baru.",
                self.state_path,
                exc,
            )
            return {}

    def _save_state(self) -> None:
        """Menyimpan riwayat sinyal terkirim ke file JSON lokal."""
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with self.state_path.open("w", encoding="utf-8") as handle:
                json.dump(self._state, handle, indent=2, ensure_ascii=False)
        except OSError as exc:
            logger.error("Gagal menyimpan state cooldown ke %s: %s", self.state_path, exc)

    @staticmethod
    def _state_key(pair: str, timeframe: str) -> str:
        norm_tf = (
            timeframe.upper()
            .replace("->", "_")
            .replace("/", "_")
            .replace(" ", "")
        )
        return f"{pair.upper()}_{norm_tf}"

    def should_process_candle(
        self,
        pair: str,
        timeframe: str,
        candle_time: str,
    ) -> tuple[bool, str]:
        """Memeriksa sebelum memanggil Gemini apakah candle sudah pernah diproses."""
        key = self._state_key(pair, timeframe)
        entry = self._state.get(key)
        if not entry:
            return True, "Belum ada laporan sebelumnya untuk pair/timeframe ini."

        last_candle_time = entry.get("last_candle_time", "")
        if candle_time and last_candle_time == candle_time:
            return (
                False,
                f"Anti-spam: laporan untuk {key} candle {candle_time} sudah terkirim.",
            )

        if self.config.cooldown_minutes > 0:
            last_sent_raw = entry.get("last_sent_at", "")
            if last_sent_raw:
                try:
                    last_sent_dt = datetime.fromisoformat(last_sent_raw)
                    if last_sent_dt.tzinfo is None:
                        last_sent_dt = last_sent_dt.replace(tzinfo=timezone.utc)
                    elapsed_minutes = (
                        datetime.now(timezone.utc) - last_sent_dt
                    ).total_seconds() / 60.0
                    if elapsed_minutes < self.config.cooldown_minutes:
                        remaining = self.config.cooldown_minutes - elapsed_minutes
                        return (
                            False,
                            f"Cooldown aktif untuk {key} (sisa {remaining:.1f} menit).",
                        )
                except ValueError:
                    pass

        return True, "Candle baru dan masa cooldown sudah selesai."

    def should_send(self, result: AnalysisResult) -> tuple[bool, str]:
        """Memeriksa apakah laporan ini layak dikirim berdasarkan aturan anti-spam."""
        return self.should_process_candle(
            result.pair, result.timeframe, result.candle_time
        )

    def record_sent(self, result: AnalysisResult) -> None:
        """Mencatat waktu pengiriman laporan agar tidak terjadi duplikasi."""
        key = self._state_key(result.pair, result.timeframe)
        self._state[key] = {
            "last_candle_time": result.candle_time,
            "last_sent_at": datetime.now(timezone.utc).isoformat(),
            "status": result.status,
            "entry_signal": result.entry_signal,
        }
        self._save_state()

    def _format_mtf_message(self, result: AnalysisResult) -> str:
        """Memformat laporan Multi-Timeframe (H4/H1 tren -> M5 eksekusi S&R + S&D)."""
        digits = result.digits
        display_pair = (
            f"{result.pair[:3]}/{result.pair[3:]}"
            if len(result.pair) == 6 and result.pair.isalpha()
            else result.pair
        )
        price_str = _format_price(result.current_price, digits)
        spread_str = (
            f"{result.spread_points:.1f}/{result.max_spread_points:.1f} pts "
            f"({result.spread_status})"
        )
        support_str = _format_levels(result.key_levels.get("support", []), digits)
        resistance_str = _format_levels(result.key_levels.get("resistance", []), digits)
        demand_block = _format_sd_list(result.sd_zones.get("demand", []))
        supply_block = _format_sd_list(result.sd_zones.get("supply", []))

        htf_line = (
            f"🧭 <b>Tren HTF:</b> H4 <b>{_escape_html(result.htf_trend_h4 or '-')}</b> | "
            f"H1 <b>{_escape_html(result.htf_trend_h1 or '-')}</b> (Entry M5)"
        )

        if result.guardrail_triggered or not result.trade_plan:
            reason_lines = "\n".join(
                f"• {_escape_html(reason)}" for reason in result.guardrail_reasons
            )
            message = (
                f"⛔ <b>{_escape_html(display_pair)} – NO_TRADE / WAIT</b>\n"
                f"--------------------------\n\n"
                f"{htf_line}\n"
                f"🎯 <b>Keyakinan:</b> {result.confidence_score}/100 | "
                f"<b>Harga M5:</b> <code>{_escape_html(price_str)}</code>\n"
                f"📏 <b>Spread:</b> {_escape_html(spread_str)}\n\n"
                f"<b>Alasan Menunggu (Tanpa Entry):</b>\n{reason_lines}\n\n"
                f"🧱 <b>Support (S&amp;R):</b> <code>{_escape_html(support_str)}</code>\n"
                f"🚧 <b>Resistance (S&amp;R):</b> <code>{_escape_html(resistance_str)}</code>\n"
                f"🟩 <b>Demand (S&amp;D):</b>\n{demand_block}\n"
                f"🟥 <b>Supply (S&amp;D):</b>\n{supply_block}\n\n"
                f"💡 <b>Analisa Singkat:</b>\n{_escape_html(result.entry_reason or result.setup_summary)}\n\n"
                f"🕒 <b>Candle M5 (UTC):</b> <code>{_escape_html(result.candle_time or '-')}</code>"
            )
        else:
            sig = result.entry_signal.upper()
            tp = result.trade_plan
            z_low = _format_price(float(tp["entry_zone_low"]), digits)
            z_high = _format_price(float(tp["entry_zone_high"]), digits)
            opt_entry = _format_price(float(tp["optimal_entry"]), digits)
            sl_str = _format_price(float(tp["stop_loss"]), digits)
            tp1_str = _format_price(float(tp["tp1"]), digits)
            tp2_str = _format_price(float(tp["tp2"]), digits)
            lot_size = float(tp.get("lot_size", self.config.recommended_lot_size))
            risk_usd = float(tp.get("risk_trade_usd", tp["sl_pips"] * 10.0 * lot_size))
            rew1_usd = float(tp.get("reward_tp1_usd", tp["tp1_pips"] * 10.0 * lot_size))
            rew2_usd = float(tp.get("reward_tp2_usd", tp["tp2_pips"] * 10.0 * lot_size))

            # Kartu sinyal bersih & ringkas persis format lampiran
            message = (
                f"<b>{_escape_html(display_pair)} – {sig} LIMIT</b>\n"
                f"--------------------------\n\n"
                f"📍 <b>Area Entry:</b> <code>{z_low} – {z_high}</code> (Optimal: <code>{opt_entry}</code>)\n\n"
                f"🛑 <b>Stop Loss:</b> <code>{sl_str}</code> (~{tp['sl_pips']:.0f} pip)\n\n"
                f"🎯 <b>TP 1:</b> <code>{tp1_str}</code> (~{tp['tp1_pips']:.0f} pip)\n\n"
                f"🏆 <b>TP 2:</b> <code>{tp2_str}</code> (~{tp['tp2_pips']:.0f} pip)\n\n"
                f"📊 <b>Risk Reward:</b> TP1 {tp['rr_tp1']} | TP2 {tp['rr_tp2']} (~{tp['tp2_pips']:.0f} pip)\n\n"
                f"💼 <b>Lot Size (rekomendasi):</b> {lot_size:g} lot\n\n"
                f"🔻 <b>Risk per Trade:</b> ~${risk_usd:,.0f} untuk {tp['sl_pips']:.0f} pip SL\n\n"
                f"🎯 <b>Reward Target:</b> ~${rew1_usd:,.0f} (TP1) / ~${rew2_usd:,.0f} (TP2)\n\n"
                f"💡 <b>Alasan Entry:</b>\n"
                f"• Tren: H4 <b>{_escape_html(result.htf_trend_h4 or '-')}</b> | "
                f"H1 <b>{_escape_html(result.htf_trend_h1 or '-')}</b> (Entry M5 S&amp;R + S&amp;D)\n"
                f"• {_escape_html(result.entry_reason or result.setup_summary)}\n"
                f"• Invalidasi: {_escape_html(result.invalidation_scenario)}\n\n"
                f"<i>⚠️ Edukasi/read-only (bukan ajakan transaksi). Target area zero-floating "
                f"bertujuan meminimalkan drawdown. Candle M5: {_escape_html(result.candle_time or '-')}</i>"
            )

        if len(message) > TELEGRAM_MAX_MESSAGE_LENGTH:
            trunc_suffix = "\n... [pesan dipotong]"
            message = message[: TELEGRAM_MAX_MESSAGE_LENGTH - len(trunc_suffix)] + trunc_suffix
        return message

    def format_message(self, result: AnalysisResult) -> str:
        """Memformat hasil analisis menjadi pesan HTML ringkas dan nyaman dibaca di HP."""
        if result.is_mtf:
            return self._format_mtf_message(result)

        pair_tf = _escape_html(f"{result.pair} | {result.timeframe}")
        bias = _escape_html(result.market_bias)
        status_text = _escape_html(result.status)
        price_str = _format_price(result.current_price, result.digits)
        spread_str = (
            f"{result.spread_points:.1f}/{result.max_spread_points:.1f} pts "
            f"({result.spread_status})"
        )
        support_str = _format_levels(result.key_levels.get("support", []), result.digits)
        resistance_str = _format_levels(
            result.key_levels.get("resistance", []), result.digits
        )

        if result.guardrail_triggered:
            status_line = f"⛔ <b>Status:</b> {status_text} (Tanpa Rekomendasi Entry)"
            bias_line = (
                f"🧭 <b>Bias Observasi:</b> {bias} | "
                f"<b>Skor:</b> {result.confidence_score}/100"
            )
            reason_block = (
                "\n<b>Alasan Guardrail:</b>\n"
                + "\n".join(
                    f"• {_escape_html(reason)}" for reason in result.guardrail_reasons
                )
                + "\n"
            )
        else:
            bias_icon = (
                "🟢"
                if result.market_bias == "BULLISH"
                else ("🔴" if result.market_bias == "BEARISH" else "⚪")
            )
            status_line = f"✅ <b>Status:</b> {status_text}"
            bias_line = (
                f"{bias_icon} <b>Bias:</b> {bias} | "
                f"<b>Skor Keyakinan:</b> {result.confidence_score}/100"
            )
            reason_block = ""

        message = (
            f"📊 <b>LAPORAN ANALISIS {pair_tf}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{status_line}\n"
            f"{bias_line}\n"
            f"💵 <b>Harga:</b> <code>{_escape_html(price_str)}</code>\n"
            f"📏 <b>Spread:</b> {_escape_html(spread_str)}\n"
            f"{reason_block}\n"
            f"🧱 <b>Support:</b> <code>{_escape_html(support_str)}</code>\n"
            f"🚧 <b>Resistance:</b> <code>{_escape_html(resistance_str)}</code>\n\n"
            f"📝 <b>Ringkasan Analisis:</b>\n"
            f"{_escape_html(result.setup_summary)}\n\n"
            f"❌ <b>Skenario Invalidasi:</b>\n"
            f"{_escape_html(result.invalidation_scenario)}\n\n"
            f"⚠️ <b>Peringatan Risiko:</b>\n"
            f"{_escape_html(result.risk_warning)}\n\n"
            f"<i>Disclaimer: Informasi ini bersifat edukasi/analisis read-only, bukan "
            f"ajakan beli/jual. Kelola risiko secara mandiri.</i>\n"
            f"🕒 <b>Candle (UTC):</b> <code>{_escape_html(result.candle_time or '-')}</code>"
        )

        if len(message) > TELEGRAM_MAX_MESSAGE_LENGTH:
            trunc_suffix = "\n... [pesan dipotong]"
            message = message[: TELEGRAM_MAX_MESSAGE_LENGTH - len(trunc_suffix)] + trunc_suffix

        return message

    def send_text_with_id(self, chat_id: str, html_text: str) -> int | None:
        """Mengirim pesan teks HTML singkat dan mengembalikan `message_id` Telegram."""
        if not self.config.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN wajib diisi di file .env.")

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        payload = {
            "chat_id": str(chat_id),
            "text": html_text[:TELEGRAM_MAX_MESSAGE_LENGTH],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(self.max_retries + 1):
            try:
                response = requests.post(url, json=payload, timeout=self.timeout_seconds)
                try:
                    resp_json = response.json()
                except ValueError:
                    resp_json = {"ok": False, "description": response.text}

                if response.ok and resp_json.get("ok", False):
                    msg_id = resp_json.get("result", {}).get("message_id")
                    return int(msg_id) if msg_id is not None else None

                raw_desc = resp_json.get("description", f"HTTP {response.status_code}")
                safe_desc = str(raw_desc).replace(self.config.telegram_bot_token, "***")
                logger.warning(
                    "Gagal mengirim pesan teks ke chat_id=%s: %s", chat_id, safe_desc
                )
                return None
            except requests.RequestException as exc:
                safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                if attempt < self.max_retries:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                logger.warning(
                    "Error jaringan saat mengirim teks ke chat_id=%s: %s",
                    chat_id,
                    safe_err,
                )
                return None
        return None

    def send_text(self, chat_id: str, html_text: str) -> bool:
        """Mengirim pesan teks HTML singkat ke satu Chat ID (untuk balasan perintah)."""
        return self.send_text_with_id(chat_id, html_text) is not None

    # ------------------------------------------------------------------
    # FORMAT NOTIFIKASI BAHASA INDONESIA – SMC MULTI-TIMEFRAME (K, L, M)
    # ------------------------------------------------------------------
    def format_smc_event_message(self, event: SignalStatusEvent) -> str:
        """Memformat notifikasi 2 tahap & 8 perubahan status (Bagian K, L, M)."""
        sig = event.signal
        digits = sig.digits
        pair = _escape_html(sig.pair)
        now_price = _format_price(event.current_price, digits)
        entry_low = _format_price(sig.entry_low, digits)
        entry_high = _format_price(sig.entry_high, digits)
        opt_entry = _format_price(sig.optimal_entry, digits)
        sl_str = _format_price(sig.stop_loss, digits) if sig.stop_loss > 0 else "Menunggu struktur swing M5"
        tp1_str = _format_price(sig.tp1, digits)
        tp2_str = _format_price(sig.tp2, digits)
        spread_str = f"{event.spread_points:.1f} poin"
        wib_time = _escape_html(event.event_time_wib_str)

        ext_line = ""
        if sig.extended_target is not None and sig.extended_target > 0:
            ext_line = f"\nTarget Lanjutan H4: <code>{_format_price(sig.extended_target, digits)}</code>"

        # 1. PERINGATAN POTENSI ENTRY (Bagian K)
        if event.event_type == "PERINGATAN_POTENSI":
            ev = event.evaluation
            dist_str = "-"
            if ev is not None and ev.distance_to_zone_price is not None:
                dist_str = f"{ev.distance_to_zone_price:.{digits}f} (~{ev.distance_to_zone_pips:.1f} pip)"
            message = (
                f"🟡 <b>PERINGATAN POTENSI ENTRY {pair}</b>\n\n"
                f"<b>Arah Potensial:</b> {_escape_html(sig.direction)}\n"
                f"<b>Harga Saat Ini:</b> <code>{now_price}</code>\n\n"
                f"<b>AREA POTENSIAL ENTRY:</b>\n"
                f"<code>{entry_low} – {entry_high}</code>\n\n"
                f"<b>ANALISIS MULTI TIMEFRAME:</b>\n"
                f"H4: {_escape_html(sig.h4_summary)}\n"
                f"H1: {_escape_html(sig.h1_summary)} teridentifikasi\n"
                f"M5: Menunggu konfirmasi\n\n"
                f"<b>Target Potensial:</b> TP1 <code>{tp1_str}</code> | TP2 <code>{tp2_str}</code>{ext_line}\n"
                f"<b>Stop Loss Estimasi:</b> <code>{sl_str}</code>\n"
                f"<b>Jarak Menuju Area:</b> <code>{_escape_html(dist_str)}</code>\n\n"
                f"<b>STATUS: MENUNGGU KONFIRMASI</b>\n\n"
                f"<b>Keterangan:</b>\n"
                f"Harga sedang mendekati area potensial. Belum disarankan membuka posisi "
                f"sebelum seluruh konfirmasi M5 terpenuhi.\n\n"
                f"<i>Waktu: {wib_time} | Spread: {_escape_html(spread_str)} | ID: {sig.signal_id}</i>"
            )
            return message[:TELEGRAM_MAX_MESSAGE_LENGTH]

        # 2. SINYAL ENTRY TERKONFIRMASI (Bagian L)
        if event.event_type == "TERKONFIRMASI":
            icon = "🟢" if sig.direction == "BELI" else "🔴"
            rr_text = (
                f"1:{sig.rr_tp1:.2f} (TP1) | 1:{sig.rr_tp2:.2f} (TP2)"
                if sig.rr_tp2 > sig.rr_tp1
                else f"1:{sig.rr_tp1:.2f}"
            )
            message = (
                f"{icon} <b>SINYAL {_escape_html(sig.direction)} {pair}</b>\n\n"
                f"<b>HARGA ENTRY (Area Zero-Floating):</b>\n"
                f"<code>{entry_low} – {entry_high}</code> (Optimal: <code>{opt_entry}</code>)\n\n"
                f"<b>STOP LOSS:</b>\n"
                f"<code>{sl_str}</code> (~{sig.sl_pips:.1f} pip)\n\n"
                f"<b>TARGET KEUNTUNGAN:</b>\n"
                f"TP1: <code>{tp1_str}</code> (~{sig.tp1_pips:.1f} pip)\n"
                f"TP2: <code>{tp2_str}</code> (~{sig.tp2_pips:.1f} pip){ext_line}\n\n"
                f"<b>ANALISIS MULTI TIMEFRAME:</b>\n"
                f"H4: {_escape_html(sig.h4_summary)}\n"
                f"H1: {_escape_html(sig.h1_summary)}\n"
                f"M5: {_escape_html(sig.m5_summary)}\n"
                f"Konfirmasi: {_escape_html(sig.confirmation_label)}\n\n"
                f"<b>RASIO RISIKO DAN KEUNTUNGAN:</b>\n"
                f"<code>{rr_text}</code>\n\n"
                f"<b>STATUS: TERKONFIRMASI – SIAP DIEKSEKUSI</b>\n\n"
                f"Waktu Sinyal: <code>{wib_time}</code>\n"
                f"Harga Saat Pengiriman: <code>{now_price}</code>\n"
                f"Spread: <code>{_escape_html(spread_str)}</code>\n"
                f"<i>Masa berlaku entry: {self.config.confirmed_expiry_minutes} mnt "
                f"(maks {self.config.confirmed_max_expiry_minutes} mnt jika valid) | ID: {sig.signal_id}</i>"
            )
            return message[:TELEGRAM_MAX_MESSAGE_LENGTH]

        # 3-8. NOTIFIKASI PERUBAHAN STATUS (Bagian M)
        status_headers = {
            "AKTIF": ("✅", "HARGA MEMASUKI AREA ENTRY (AKTIF)"),
            "DIBATALKAN": ("⚠️", "SINYAL DIBATALKAN"),
            "KEDALUWARSA": ("⌛", "SINYAL KEDALUWARSA"),
            "TP1_TERCAPAI": ("🎯", "TARGET PERTAMA (TP1) TERCAPAI"),
            "TP2_TERCAPAI": ("🏆", "TARGET KEDUA (TP2) TERCAPAI"),
            "SL_TERSENTUH": ("🛑", "STOP LOSS TERSENTUH"),
        }
        icon, title = status_headers.get(event.event_type, ("ℹ️", event.event_type))
        message = (
            f"{icon} <b>{title} — {pair} ({_escape_html(sig.direction)})</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💵 <b>Harga Aktual:</b> <code>{now_price}</code>\n"
            f"📍 <b>Area Entry:</b> <code>{entry_low} – {entry_high}</code>\n"
            f"🛑 <b>SL:</b> <code>{sl_str}</code> | 🎯 <b>TP1:</b> <code>{tp1_str}</code> | 🏆 <b>TP2:</b> <code>{tp2_str}</code>\n\n"
            f"📝 <b>Keterangan:</b>\n{_escape_html(event.reason or sig.notes)}\n\n"
            f"<i>Waktu: {wib_time} | ID: {sig.signal_id}</i>"
        )
        return message[:TELEGRAM_MAX_MESSAGE_LENGTH]

    def format_smc_snapshot_message(
        self,
        ev: StrategyEvaluation,
        active_signals: list[TrackedSignal],
    ) -> str:
        """Memformat ringkasan status on-demand (/analisa) ketika belum ada event baru."""
        digits = ev.digits
        pair = _escape_html(ev.pair)
        price_str = _format_price(ev.current_price, digits)
        h1_text = (
            f"{ev.h1_zone.zone_type} (<code>{_format_price(ev.h1_zone.zone_low, digits)} – "
            f"{_format_price(ev.h1_zone.zone_high, digits)}</code>)"
            if ev.h1_zone
            else "Belum ada area H1 valid"
        )
        m5_text = ev.m5.detail_reason if ev.m5 else "Menunggu harga mendekati area H1"
        active_block = ""
        if active_signals:
            lines = [
                f"• <code>{s.signal_id}</code> — <b>{s.direction}</b> ({s.status}) | "
                f"Entry <code>{_format_price(s.entry_low, s.digits)}–{_format_price(s.entry_high, s.digits)}</code>"
                for s in active_signals[:2]
            ]
            active_block = "\n\n📌 <b>Sinyal Sedang Dipantau:</b>\n" + "\n".join(lines)

        return (
            f"🔎 <b>PEMANTAUAN PASAR {pair} (H4 → H1 → M5)</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💵 <b>Harga Aktual:</b> <code>{price_str}</code> | <b>Spread:</b> {ev.spread_points:.1f} poin\n"
            f"🧭 <b>H4:</b> {_escape_html(ev.h4.structure_label)}\n"
            f"📐 <b>H1:</b> {h1_text}\n"
            f"⏱️ <b>M5:</b> {_escape_html(m5_text)}\n\n"
            f"<b>STATUS: MENUNGGU SETUP VALID</b>\n"
            f"💡 <b>Ringkasan:</b> {_escape_html(ev.summary_reason)}"
            f"{active_block}\n\n"
            f"<i>Candle M5: {_escape_html(ev.candle_time_wib)} | Sumber: {_escape_html(ev.source)}</i>"
        )

    def broadcast_html(
        self,
        html_text: str,
        dry_run: bool = False,
        target_chat_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Mengirim pesan HTML ke seluruh penerima terdaftar dengan retry & isolasi error."""
        recipients = (
            list(target_chat_ids)
            if target_chat_ids is not None
            else list(self.config.telegram_chat_ids)
        )
        if dry_run:
            return {
                "sent": False,
                "dry_run": True,
                "target_chat_ids": recipients,
                "message": html_text,
            }
        if not self.config.telegram_bot_token or not recipients:
            raise ValueError(
                "TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID wajib diisi di file .env."
            )

        delivered: list[str] = []
        failed: dict[str, str] = {}
        for cid in recipients:
            msg_id = self.send_text_with_id(cid, html_text)
            if msg_id is not None:
                delivered.append(cid)
            else:
                failed[cid] = "Gagal mengirim pesan Telegram"

        if not delivered:
            raise RuntimeError(f"Gagal mengirim notifikasi ke semua penerima ({failed})")

        return {
            "sent": True,
            "dry_run": False,
            "delivered_chat_ids": delivered,
            "failed_chat_ids": failed,
            "message": html_text,
        }

    def delete_message(self, chat_id: str, message_id: int | str) -> bool:
        """Menghapus pesan Telegram (mis. pesan loading sementara) secara otomatis."""
        if not self.config.telegram_bot_token or not chat_id or not message_id:
            return False
        try:
            numeric_msg_id = int(str(message_id).strip())
        except ValueError:
            return False

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/deleteMessage"
        payload = {
            "chat_id": str(chat_id).strip(),
            "message_id": numeric_msg_id,
        }
        for attempt in range(self.max_retries + 1):
            try:
                response = requests.post(url, json=payload, timeout=self.timeout_seconds)
                try:
                    resp_json = response.json()
                except ValueError:
                    resp_json = {"ok": False, "description": response.text}

                if response.ok and resp_json.get("ok", False):
                    logger.info(
                        "Pesan loading message_id=%s di chat_id=%s berhasil dihapus otomatis.",
                        numeric_msg_id,
                        chat_id,
                    )
                    return True

                raw_desc = resp_json.get("description", f"HTTP {response.status_code}")
                safe_desc = str(raw_desc).replace(self.config.telegram_bot_token, "***")
                logger.debug(
                    "Gagal menghapus message_id=%s di chat_id=%s: %s",
                    numeric_msg_id,
                    chat_id,
                    safe_desc,
                )
                return False
            except requests.RequestException as exc:
                safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                if attempt < self.max_retries:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                logger.debug(
                    "Error jaringan saat menghapus message_id=%s: %s",
                    numeric_msg_id,
                    safe_err,
                )
                return False
        return False

    def send_analysis(
        self,
        result: AnalysisResult,
        dry_run: bool = False,
        force: bool = False,
        target_chat_ids: list[str] | None = None,
        update_state: bool = True,
    ) -> dict[str, Any]:
        """Mengirim pesan analisis ke seluruh (atau sebagian) Telegram Chat ID."""
        if not force:
            allowed, reason = self.should_send(result)
            if not allowed:
                logger.info(
                    "Melewati pengiriman Telegram untuk %s %s: %s",
                    result.pair,
                    result.timeframe,
                    reason,
                )
                return {
                    "sent": False,
                    "skipped": True,
                    "reason": reason,
                    "message": "",
                }

        formatted_message = self.format_message(result)
        recipients = (
            list(target_chat_ids)
            if target_chat_ids is not None
            else list(self.config.telegram_chat_ids)
        )

        if dry_run:
            logger.info(
                "[DRY-RUN] Pesan Telegram siap kirim untuk %s %s (%d karakter, %d penerima).",
                result.pair,
                result.timeframe,
                len(formatted_message),
                len(recipients),
            )
            if update_state:
                self.record_sent(result)
            return {
                "sent": False,
                "skipped": False,
                "dry_run": True,
                "reason": "Mode dry-run aktif; pesan tidak dikirim ke Telegram.",
                "target_chat_ids": recipients,
                "message": formatted_message,
            }

        if not self.config.telegram_bot_token or not recipients:
            raise ValueError(
                "TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID wajib diisi di file .env."
            )

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        delivered_chat_ids: list[str] = []
        failed_chat_ids: dict[str, str] = {}
        telegram_responses: dict[str, Any] = {}

        for chat_id in recipients:
            payload = {
                "chat_id": chat_id,
                "text": formatted_message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            for attempt in range(self.max_retries + 1):
                try:
                    response = requests.post(
                        url, json=payload, timeout=self.timeout_seconds
                    )
                    try:
                        resp_json = response.json()
                    except ValueError:
                        resp_json = {"ok": False, "description": response.text}

                    if not response.ok or not resp_json.get("ok", False):
                        raw_desc = resp_json.get(
                            "description", f"HTTP {response.status_code}"
                        )
                        description = str(raw_desc).replace(
                            self.config.telegram_bot_token, "***"
                        )
                        failed_chat_ids[chat_id] = description
                        logger.warning(
                            "Gagal mengirim laporan %s %s ke chat_id=%s: %s",
                            result.pair,
                            result.timeframe,
                            chat_id,
                            description,
                        )
                        break

                    delivered_chat_ids.append(chat_id)
                    telegram_responses[chat_id] = resp_json
                    break
                except requests.RequestException as exc:
                    safe_err = str(exc).replace(
                        self.config.telegram_bot_token, "***"
                    )
                    if attempt < self.max_retries:
                        wait_seconds = 0.8 * (attempt + 1)
                        logger.warning(
                            "Koneksi gagal saat mengirim %s %s ke chat_id=%s "
                            "(percobaan %d/%d), ulangi dalam %.1f detik: %s",
                            result.pair,
                            result.timeframe,
                            chat_id,
                            attempt + 1,
                            self.max_retries + 1,
                            wait_seconds,
                            safe_err,
                        )
                        time.sleep(wait_seconds)
                        continue
                    failed_chat_ids[chat_id] = safe_err
                    logger.warning(
                        "Kesalahan jaringan saat mengirim %s %s ke chat_id=%s: %s",
                        result.pair,
                        result.timeframe,
                        chat_id,
                        safe_err,
                    )

        if not delivered_chat_ids:
            error_summary = "; ".join(
                f"{cid}: {err}" for cid, err in failed_chat_ids.items()
            )
            raise RuntimeError(
                f"Gagal mengirim pesan Telegram ke semua penerima ({error_summary})"
            )

        if update_state:
            self.record_sent(result)
        if failed_chat_ids:
            reason_text = (
                f"Terkirim sebagian ({len(delivered_chat_ids)}/{len(recipients)} penerima)."
            )
            logger.warning(
                "Laporan %s %s %s | Gagal=%s",
                result.pair,
                result.timeframe,
                reason_text,
                failed_chat_ids,
            )
        else:
            reason_text = f"Terkirim ke {len(delivered_chat_ids)} penerima Telegram."
            logger.info(
                "Laporan %s %s berhasil dikirim ke %d penerima Telegram (status=%s).",
                result.pair,
                result.timeframe,
                len(delivered_chat_ids),
                result.status,
            )

        return {
            "sent": True,
            "skipped": False,
            "dry_run": False,
            "reason": reason_text,
            "delivered_chat_ids": delivered_chat_ids,
            "failed_chat_ids": failed_chat_ids,
            "telegram_responses": telegram_responses,
            "message": formatted_message,
        }
