"""Listener perintah Telegram real-time (24/7 long-polling) untuk kontrol bot.

Mendengarkan perintah dari Chat ID yang terdaftar di `TELEGRAM_CHAT_ID` secara
terus-menerus (respon instan < 1-2 detik):
- `/start` atau `/on` (atau `start` / `on`): aktifkan pemantauan otomatis &
  LANGSUNG kirim analisis XAUUSD (H4/H1 -> M5 S&R + S&D) terkini
- `/off` atau `/stop` (atau `off` / `stop`): jeda pengiriman otomatis
- `/analisa` atau `/now` (atau `analisa`): langsung kirim analisis terkini on-demand
- `/status` atau `/help`: tampilkan status sistem, jadwal, & daftar perintah

Keamanan: pesan dari Chat ID di luar whitelist `.env` diabaikan otomatis.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable

import requests

from config import AppConfig
from telegram_notifier import TelegramNotifier

logger = logging.getLogger(__name__)


class TelegramCommandListener:
    """Kontroler perintah interaktif Telegram via long-polling `getUpdates`."""

    def __init__(
        self,
        config: AppConfig,
        notifier: TelegramNotifier,
        on_analyze_now: Callable[[str], None],
        get_status_info: Callable[[], dict[str, Any]] | None = None,
        get_stats_report: Callable[[], str] | None = None,
        shutdown_event: threading.Event | None = None,
        long_poll_timeout: int = 20,
    ) -> None:
        self.config = config
        self.notifier = notifier
        self.on_analyze_now = on_analyze_now
        self.get_status_info = get_status_info
        self.get_stats_report = get_stats_report
        self.shutdown_event = shutdown_event or threading.Event()
        self.long_poll_timeout = long_poll_timeout

        self.allowed_chat_ids: set[str] = set(config.telegram_chat_ids)
        self.state_path = Path(config.control_state_file)
        self._state_lock = threading.Lock()
        self._enabled: bool = True
        self._offset: int | None = None
        self._load_control_state()
        self._thread: threading.Thread | None = None

    def _load_control_state(self) -> None:
        """Memuat status ON/OFF dan offset `last_update_id` dari file JSON lokal."""
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "enabled" in data:
                    self._enabled = bool(data["enabled"])
                if data.get("last_update_id") is not None:
                    self._offset = int(data["last_update_id"]) + 1
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Gagal membaca %s (%s); memakai default ON.", self.state_path, exc)

    def _save_control_state(self, updated_by: str = "") -> None:
        """Menyimpan status ON/OFF dan `last_update_id` ke file JSON lokal."""
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            last_update_id = (self._offset - 1) if self._offset is not None else None
            payload = {
                "enabled": self._enabled,
                "last_update_id": last_update_id,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": updated_by,
            }
            self.state_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            logger.error("Gagal menyimpan state kontrol ke %s: %s", self.state_path, exc)

    @property
    def is_enabled(self) -> bool:
        """Mengembalikan True apabila analisis otomatis sedang ON."""
        with self._state_lock:
            return self._enabled

    def set_enabled(self, enabled: bool, updated_by: str = "") -> None:
        """Mengubah status ON/OFF secara thread-safe dan menyimpannya ke disk."""
        with self._state_lock:
            self._enabled = enabled
            self._save_control_state(updated_by=updated_by)

    @staticmethod
    def _normalize_command(raw_text: str) -> str:
        """Menormalisasi teks pesan menjadi kata kunci perintah (tanpa @botname)."""
        cleaned = (raw_text or "").strip().lower()
        if not cleaned:
            return ""
        first_token = cleaned.split()[0]
        # Hilangkan suffix @nama_bot pada perintah grup (misal /start@mt5_trader_bot)
        if "@" in first_token:
            first_token = first_token.split("@", 1)[0]
        return first_token.lstrip("/")

    def _format_status_message(self) -> str:
        """Menyusun pesan status sistem untuk perintah `/status` atau `/help`."""
        status_badge = "🟢 ON (Aktif 24/7)" if self.is_enabled else "⏸️ OFF (Dijeda)"
        extra = self.get_status_info() if self.get_status_info else {}
        source = html.escape(str(extra.get("source", "-")))
        last_candle = html.escape(str(extra.get("last_candle_time", "-")))
        pairs_str = html.escape(", ".join(self.config.pairs))

        return (
            "🤖 <b>STATUS SISTEM ANALISIS PASAR</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"⚡ <b>Status Otomatis:</b> {status_badge}\n"
            f"🥇 <b>Pair Fokus:</b> <code>{pairs_str}</code>\n"
            f"📐 <b>Metode:</b> H4/H1 (Tren) → M5 (Entry S&amp;R + S&amp;D)\n"
            f"🎯 <b>Target Pips:</b> TP1 ≥ {self.config.min_tp1_pips:.0f} pips | "
            f"TP2 ≤ {self.config.max_safe_tp_pips:.0f} pips | "
            f"SL ≤ {self.config.max_sl_pips:.0f} pips\n"
            f"📡 <b>Sumber Data:</b> <code>{source}</code>\n"
            f"⏱️ <b>Cek Pasar:</b> Setiap {self.config.poll_interval_seconds} detik (24/7)\n"
            f"🕒 <b>Candle M5 Terakhir:</b> <code>{last_candle}</code>\n\n"
            "<b>Daftar Perintah:</b>\n"
            "• <code>/start</code> atau <code>/on</code> — Aktifkan sistem &amp; langsung analisa sekarang\n"
            "• <code>/analisa</code> — Jalankan analisa XAUUSD terkini saat ini juga\n"
            "• <code>/off</code> — Jeda pengiriman otomatis\n"
            "• <code>/statistik</code> — Lihat riwayat &amp; win rate sinyal\n"
            "• <code>/status</code> — Cek status sistem"
        )

    def handle_incoming_message(self, chat_id: str, text: str) -> str:
        """Memproses satu pesan masuk dan mengembalikan jenis aksi yang dieksekusi."""
        str_chat_id = str(chat_id).strip()
        if str_chat_id not in self.allowed_chat_ids:
            logger.warning(
                "Mengabaikan pesan dari Chat ID tidak terdaftar: %s", str_chat_id
            )
            return "UNAUTHORIZED"

        cmd = self._normalize_command(text)
        if not cmd:
            return "IGNORED"

        if cmd in {"start", "on"}:
            self.set_enabled(True, updated_by=str_chat_id)
            logger.info("Perintah '%s' diterima dari chat_id=%s -> Sistem ON + analisa langsung.", cmd, str_chat_id)
            loading_msg_id = self.notifier.send_text_with_id(
                str_chat_id,
                "⏳ <b>Loading...</b>\n"
                "Sistem AKTIF (ON 24/7). Sedang menganalisis pasar <b>(H4/H1 → M5 S&amp;R + S&amp;D)</b>...",
            )
            try:
                self.on_analyze_now(str_chat_id)
            finally:
                if loading_msg_id is not None:
                    self.notifier.delete_message(str_chat_id, loading_msg_id)
            return "ON_AND_ANALYZE"

        if cmd in {"analisa", "analisis", "now", "scan", "cek"}:
            logger.info("Perintah '%s' diterima dari chat_id=%s -> Analisa on-demand.", cmd, str_chat_id)
            loading_msg_id = self.notifier.send_text_with_id(
                str_chat_id,
                "⏳ <b>Loading...</b>\n"
                "Sedang menganalisis pasar <b>(H4/H1 → M5 S&amp;R + S&amp;D)</b>...",
            )
            try:
                self.on_analyze_now(str_chat_id)
            finally:
                if loading_msg_id is not None:
                    self.notifier.delete_message(str_chat_id, loading_msg_id)
            return "ANALYZE_NOW"

        if cmd in {"off", "stop", "pause"}:
            self.set_enabled(False, updated_by=str_chat_id)
            logger.info("Perintah '%s' diterima dari chat_id=%s -> Sistem OFF.", cmd, str_chat_id)
            self.notifier.send_text(
                str_chat_id,
                "⏸️ <b>Analisis otomatis dijeda (OFF).</b>\n"
                "Bot tetap siaga 24/7. Kirim <code>/on</code> atau <code>/start</code> "
                "kapan saja untuk mengaktifkan kembali &amp; langsung menerima analisis terbaru.",
            )
            return "OFF"

        if cmd in {"statistik", "stats", "riwayat", "performa"}:
            logger.info("Perintah '%s' diterima dari chat_id=%s.", cmd, str_chat_id)
            report = (
                self.get_stats_report()
                if self.get_stats_report
                else "📊 Belum ada data statistik sinyal yang tersimpan."
            )
            self.notifier.send_text(str_chat_id, report)
            return "STATS"

        if cmd in {"status", "help", "menu"}:
            logger.info("Perintah '%s' diterima dari chat_id=%s.", cmd, str_chat_id)
            self.notifier.send_text(str_chat_id, self._format_status_message())
            return "STATUS"

        return "UNKNOWN"

    def _skip_old_updates(self) -> None:
        """Melewati backlog pesan lama saat bot baru dinyalakan agar tidak reply ganda."""
        if not self.config.telegram_bot_token:
            return
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/getUpdates"
        try:
            resp = requests.get(url, params={"timeout": 0}, timeout=10)
            data = resp.json()
            if resp.ok and data.get("ok"):
                results = data.get("result", [])
                if results:
                    last_id = max(int(item["update_id"]) for item in results if "update_id" in item)
                    self._offset = last_id + 1
                    logger.info(
                        "Listener Telegram melewati %d update lama (offset=%d).",
                        len(results),
                        self._offset,
                    )
        except Exception as exc:  # noqa: BLE001
            safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
            logger.warning("Gagal menyinkronkan offset awal getUpdates: %s", safe_err)

    def _poll_loop(self) -> None:
        """Loop long-polling real-time 24/7 untuk menerima perintah Telegram."""
        if not self.config.telegram_bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN kosong; listener perintah tidak berjalan.")
            return

        self._skip_old_updates()
        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/getUpdates"
        logger.info(
            "Listener perintah Telegram aktif 24/7 (whitelist=%d chat, long_poll=%ds).",
            len(self.allowed_chat_ids),
            self.long_poll_timeout,
        )

        while not self.shutdown_event.is_set():
            params: dict[str, Any] = {
                "timeout": self.long_poll_timeout,
                "allowed_updates": json.dumps(["message"]),
            }
            if self._offset is not None:
                params["offset"] = self._offset

            try:
                resp = requests.get(
                    url,
                    params=params,
                    timeout=self.long_poll_timeout + 10,
                )
                data = resp.json()
                if not resp.ok or not data.get("ok", False):
                    raw_desc = data.get("description", f"HTTP {resp.status_code}")
                    safe_desc = str(raw_desc).replace(self.config.telegram_bot_token, "***")
                    logger.warning("getUpdates mengembalikan error: %s", safe_desc)
                    self.shutdown_event.wait(timeout=3.0)
                    continue

                for update in data.get("result", []):
                    update_id = update.get("update_id")
                    if update_id is not None:
                        self._offset = int(update_id) + 1

                    msg = update.get("message")
                    if not isinstance(msg, dict):
                        continue
                    chat = msg.get("chat") or {}
                    chat_id = chat.get("id")
                    text = msg.get("text", "")
                    if chat_id is None or not text:
                        continue

                    try:
                        self.handle_incoming_message(str(chat_id), str(text))
                    except Exception as exc:  # noqa: BLE001
                        safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                        logger.exception(
                            "Gagal memproses perintah Telegram dari chat_id=%s: %s",
                            chat_id,
                            safe_err,
                        )
                        self.notifier.send_text(
                            str(chat_id),
                            "⚠️ Terjadi kendala sementara saat memproses analisis. "
                            "Silakan coba kirim <code>/analisa</code> lagi dalam beberapa detik.",
                        )
            except requests.RequestException as exc:
                if self.shutdown_event.is_set():
                    break
                safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                logger.warning("Koneksi getUpdates terganggu (ulangi 2 detik): %s", safe_err)
                time.sleep(2.0)
            except Exception as exc:  # noqa: BLE001
                if self.shutdown_event.is_set():
                    break
                safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                logger.exception("Error tak terduga pada listener Telegram: %s", safe_err)
                time.sleep(3.0)

        logger.info("Listener perintah Telegram berhenti dengan bersih.")

    def poll_once(self, max_initial_age_seconds: int = 900) -> list[str]:
        """Memeriksa inbox perintah Telegram satu kali (cocok untuk GitHub Actions / Cron).

        - Menggunakan `offset` tersimpan agar perintah lama tidak pernah dibalas dua kali.
        - Jika perintah analisis (`/start`, `/on`, `/analisa`) dikirim berulang dalam
          satu batch 5 menit, analisis hanya dijalankan sekali agar tidak spam.
        """
        if not self.config.telegram_bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN kosong; melewati pengecekan inbox Telegram.")
            return []

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/getUpdates"
        params: dict[str, Any] = {
            "timeout": 0,
            "allowed_updates": json.dumps(["message"]),
        }
        is_first_run = self._offset is None
        if self._offset is not None:
            params["offset"] = self._offset

        try:
            resp = requests.get(url, params=params, timeout=15)
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
            logger.warning("Gagal mengambil inbox Telegram (poll_once): %s", safe_err)
            return []

        if not resp.ok or not data.get("ok", False):
            raw_desc = data.get("description", f"HTTP {resp.status_code}")
            safe_desc = str(raw_desc).replace(self.config.telegram_bot_token, "***")
            logger.warning("getUpdates (poll_once) error: %s", safe_desc)
            return []

        updates = data.get("result", [])
        if not updates:
            return []

        now_ts = time.time()
        actions: list[str] = []
        analyzed_in_batch = False
        max_update_id: int | None = None

        for update in updates:
            uid = update.get("update_id")
            if uid is not None:
                uid_int = int(uid)
                if max_update_id is None or uid_int > max_update_id:
                    max_update_id = uid_int

            msg = update.get("message")
            if not isinstance(msg, dict):
                continue

            # Pada run pertama tanpa offset tersimpan, abaikan pesan terlalu lama (>15 menit)
            if is_first_run:
                msg_date = msg.get("date")
                if isinstance(msg_date, (int, float)) and (now_ts - float(msg_date)) > max_initial_age_seconds:
                    continue

            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            text = msg.get("text", "")
            if chat_id is None or not text:
                continue

            str_chat_id = str(chat_id).strip()
            cmd = self._normalize_command(str(text))

            # Cegah duplikasi pemanggilan Gemini dalam satu batch 5 menit
            if cmd in {"start", "on", "analisa", "analisis", "now", "scan", "cek"} and analyzed_in_batch:
                if str_chat_id in self.allowed_chat_ids and cmd in {"start", "on"}:
                    self.set_enabled(True, updated_by=str_chat_id)
                actions.append("DEDUP_SKIPPED")
                continue

            try:
                action = self.handle_incoming_message(str_chat_id, str(text))
                actions.append(action)
                if action in {"ON_AND_ANALYZE", "ANALYZE_NOW"}:
                    analyzed_in_batch = True
            except Exception as exc:  # noqa: BLE001
                safe_err = str(exc).replace(self.config.telegram_bot_token, "***")
                logger.exception(
                    "Gagal memproses perintah poll_once dari chat_id=%s: %s",
                    str_chat_id,
                    safe_err,
                )

        if max_update_id is not None:
            with self._state_lock:
                self._offset = max_update_id + 1
                self._save_control_state(updated_by="poll_once")

        if actions:
            logger.info("Hasil pengecekan inbox Telegram (poll_once): %s", actions)
        return actions

    def start(self) -> None:
        """Menjalankan listener Telegram di background thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="telegram-command-listener",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Meminta background thread listener berhenti dengan rapi."""
        self.shutdown_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
