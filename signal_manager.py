"""Manajer Siklus Hidup Sinyal, Anti-Duplikat, Riwayat SQLite, dan Statistik Performa.

Mengelola seluruh siklus hidup sinyal XAUUSD & BTCUSD (Bagian J, M, N, O):
- PERINGATAN_POTENSI  : Peringatan awal sebelum harga masuk area H1 (berlaku selama area valid)
- TERKONFIRMASI       : Sinyal entry siap eksekusi (masa berlaku 15 mnt, perpanjang maks 30 mnt jika valid)
- AKTIF               : Harga menyentuh/memasuki area entry
- DIBATALKAN          : Struktur pasar rusak / SL jebol sebelum entry tersentuh
- KEDALUWARSA         : Harga tidak masuk area entry setelah batas waktu habis
- TP1_TERCAPAI        : Target pertama (TP1) tercapai (lanjut pantau TP2/SL)
- TP2_TERCAPAI        : Target kedua (TP2) tercapai (posisi selesai WIN)
- SL_TERSENTUH        : Stop Loss tersentuh (posisi selesai LOSS atau PARTIAL WIN jika TP1 sudah kena)

Setiap transisi status dicatat di tabel `signal_events` SQLite agar tidak pernah
mengirim notifikasi berulang untuk kejadian yang sama.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from smc_strategy import StrategyEvaluation, WIB_TZ

logger = logging.getLogger(__name__)

ACTIVE_LIFECYCLE_STATUSES: frozenset[str] = frozenset(
    {"PERINGATAN_POTENSI", "TERKONFIRMASI", "AKTIF", "TP1_TERCAPAI"}
)
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"DIBATALKAN", "KEDALUWARSA", "TP2_TERCAPAI", "SL_TERSENTUH"}
)


@dataclass
class TrackedSignal:
    """Representasi satu sinyal yang disimpan di database SQLite."""

    signal_id: str
    pair: str
    direction: str  # "BELI" atau "JUAL"
    status: str
    zone_id: str
    digits: int
    pip_size: float
    h4_summary: str
    h1_summary: str
    m5_summary: str
    confirmation_label: str
    entry_low: float
    entry_high: float
    optimal_entry: float
    stop_loss: float
    tp1: float
    tp2: float
    extended_target: float | None
    rr_tp1: float
    rr_tp2: float
    sl_pips: float
    tp1_pips: float
    tp2_pips: float
    spread_points: float
    signal_price: float
    lot_size: float
    created_at_utc: str
    updated_at_utc: str
    expires_at_utc: str
    max_expires_at_utc: str
    extended_once: bool = False
    tp1_hit: bool = False
    outcome: str = "OPEN"  # OPEN, WIN_TP2, PARTIAL_WIN_TP1, LOSS_SL, CANCELLED, EXPIRED
    realized_r: float = 0.0
    notes: str = ""


@dataclass
class SignalStatusEvent:
    """Event perubahan status sinyal yang siap dikirim ke Telegram (anti-duplikat)."""

    event_type: str  # PERINGATAN_POTENSI, TERKONFIRMASI, AKTIF, DIBATALKAN, KEDALUWARSA, TP1_TERCAPAI, TP2_TERCAPAI, SL_TERSENTUH
    signal: TrackedSignal
    current_price: float
    spread_points: float
    event_time_utc: datetime
    reason: str = ""
    evaluation: StrategyEvaluation | None = None

    @property
    def event_time_wib_str(self) -> str:
        return self.event_time_utc.astimezone(WIB_TZ).strftime("%d-%m-%Y %H:%M WIB")


class SignalLifecycleManager:
    """Pengelola state machine sinyal & riwayat performa berbasis SQLite."""

    def __init__(
        self,
        db_path: str = "logs/signals_history.db",
        warning_expiry_minutes: int = 180,
        confirmed_expiry_minutes: int = 15,
        confirmed_max_expiry_minutes: int = 30,
    ) -> None:
        self.db_path = Path(db_path)
        self.warning_expiry_minutes = max(15, int(warning_expiry_minutes))
        self.confirmed_expiry_minutes = max(5, int(confirmed_expiry_minutes))
        self.confirmed_max_expiry_minutes = max(
            self.confirmed_expiry_minutes, int(confirmed_max_expiry_minutes)
        )
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """Membuat tabel `signals` dan `signal_events` jika belum ada."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS signals (
                    signal_id TEXT PRIMARY KEY,
                    pair TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL,
                    zone_id TEXT NOT NULL,
                    digits INTEGER NOT NULL,
                    pip_size REAL NOT NULL,
                    h4_summary TEXT NOT NULL,
                    h1_summary TEXT NOT NULL,
                    m5_summary TEXT NOT NULL,
                    confirmation_label TEXT NOT NULL,
                    entry_low REAL NOT NULL,
                    entry_high REAL NOT NULL,
                    optimal_entry REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL,
                    extended_target REAL,
                    rr_tp1 REAL NOT NULL,
                    rr_tp2 REAL NOT NULL,
                    sl_pips REAL NOT NULL,
                    tp1_pips REAL NOT NULL,
                    tp2_pips REAL NOT NULL,
                    spread_points REAL NOT NULL,
                    signal_price REAL NOT NULL,
                    lot_size REAL NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    max_expires_at_utc TEXT NOT NULL,
                    extended_once INTEGER NOT NULL DEFAULT 0,
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    outcome TEXT NOT NULL DEFAULT 'OPEN',
                    realized_r REAL NOT NULL DEFAULT 0.0,
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    event_time_utc TEXT NOT NULL,
                    price REAL NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    UNIQUE(signal_id, event_type)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_signals_pair_status ON signals(pair, status)"
            )
            conn.commit()

    @staticmethod
    def _row_to_signal(row: sqlite3.Row) -> TrackedSignal:
        return TrackedSignal(
            signal_id=row["signal_id"],
            pair=row["pair"],
            direction=row["direction"],
            status=row["status"],
            zone_id=row["zone_id"],
            digits=int(row["digits"]),
            pip_size=float(row["pip_size"]),
            h4_summary=row["h4_summary"],
            h1_summary=row["h1_summary"],
            m5_summary=row["m5_summary"],
            confirmation_label=row["confirmation_label"],
            entry_low=float(row["entry_low"]),
            entry_high=float(row["entry_high"]),
            optimal_entry=float(row["optimal_entry"]),
            stop_loss=float(row["stop_loss"]),
            tp1=float(row["tp1"]),
            tp2=float(row["tp2"]),
            extended_target=float(row["extended_target"]) if row["extended_target"] is not None else None,
            rr_tp1=float(row["rr_tp1"]),
            rr_tp2=float(row["rr_tp2"]),
            sl_pips=float(row["sl_pips"]),
            tp1_pips=float(row["tp1_pips"]),
            tp2_pips=float(row["tp2_pips"]),
            spread_points=float(row["spread_points"]),
            signal_price=float(row["signal_price"]),
            lot_size=float(row["lot_size"]),
            created_at_utc=row["created_at_utc"],
            updated_at_utc=row["updated_at_utc"],
            expires_at_utc=row["expires_at_utc"],
            max_expires_at_utc=row["max_expires_at_utc"],
            extended_once=bool(row["extended_once"]),
            tp1_hit=bool(row["tp1_hit"]),
            outcome=row["outcome"],
            realized_r=float(row["realized_r"]),
            notes=row["notes"],
        )

    def _upsert_signal(self, sig: TrackedSignal) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO signals (
                    signal_id, pair, direction, status, zone_id, digits, pip_size,
                    h4_summary, h1_summary, m5_summary, confirmation_label,
                    entry_low, entry_high, optimal_entry, stop_loss, tp1, tp2,
                    extended_target, rr_tp1, rr_tp2, sl_pips, tp1_pips, tp2_pips,
                    spread_points, signal_price, lot_size, created_at_utc,
                    updated_at_utc, expires_at_utc, max_expires_at_utc,
                    extended_once, tp1_hit, outcome, realized_r, notes
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                """,
                (
                    sig.signal_id, sig.pair, sig.direction, sig.status, sig.zone_id,
                    sig.digits, sig.pip_size, sig.h4_summary, sig.h1_summary,
                    sig.m5_summary, sig.confirmation_label, sig.entry_low,
                    sig.entry_high, sig.optimal_entry, sig.stop_loss, sig.tp1,
                    sig.tp2, sig.extended_target, sig.rr_tp1, sig.rr_tp2,
                    sig.sl_pips, sig.tp1_pips, sig.tp2_pips, sig.spread_points,
                    sig.signal_price, sig.lot_size, sig.created_at_utc,
                    sig.updated_at_utc, sig.expires_at_utc, sig.max_expires_at_utc,
                    1 if sig.extended_once else 0, 1 if sig.tp1_hit else 0,
                    sig.outcome, sig.realized_r, sig.notes,
                ),
            )
            conn.commit()

    def _record_event_if_new(
        self,
        signal_id: str,
        event_type: str,
        now_utc: datetime,
        price: float,
        reason: str = "",
    ) -> bool:
        """Mencatat event unik; mengembalikan True jika belum pernah dikirim."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO signal_events (signal_id, event_type, event_time_utc, price, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                (signal_id, event_type, now_utc.isoformat(), float(price), reason),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_active_signals(self, pair: str | None = None) -> list[TrackedSignal]:
        """Mengambil semua sinyal yang masih aktif (belum selesai/terminal)."""
        placeholders = ",".join("?" for _ in ACTIVE_LIFECYCLE_STATUSES)
        params: list[Any] = list(ACTIVE_LIFECYCLE_STATUSES)
        query = f"SELECT * FROM signals WHERE status IN ({placeholders})"
        if pair:
            query += " AND pair = ?"
            params.append(pair.upper())
        query += " ORDER BY created_at_utc DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_signal(r) for r in rows]

    @staticmethod
    def _parse_iso(ts: str) -> datetime:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    def process_cycle(
        self,
        evaluation: StrategyEvaluation,
        bar_high: float,
        bar_low: float,
        now_utc: datetime | None = None,
    ) -> list[SignalStatusEvent]:
        """Memperbarui siklus hidup sinyal aktif + mendeteksi peringatan/sinyal baru.

        Menggunakan `bar_high`, `bar_low`, dan `evaluation.current_price` agar
        bekerja akurat baik di mode real-time Windows MT5 maupun mode 5-menit Cloud.
        """
        now = now_utc or datetime.now(timezone.utc)
        pair = evaluation.pair.upper()
        price = evaluation.current_price
        high_check = max(float(bar_high), price)
        low_check = min(float(bar_low), price)

        events: list[SignalStatusEvent] = []
        active_list = self.get_active_signals(pair)

        # ------------------------------------------------------------------
        # 1. Perbarui seluruh sinyal yang sedang berjalan pada pair ini
        # ------------------------------------------------------------------
        for sig in active_list:
            # A. Status PERINGATAN_POTENSI
            if sig.status == "PERINGATAN_POTENSI":
                # Upgrade langsung ke TERKONFIRMASI jika setup M5 sudah selesai di arah yang sama
                if (
                    evaluation.stage == "TERKONFIRMASI"
                    and evaluation.direction == sig.direction
                ):
                    sig.status = "TERKONFIRMASI"
                    sig.entry_low = float(evaluation.entry_low or sig.entry_low)
                    sig.entry_high = float(evaluation.entry_high or sig.entry_high)
                    sig.optimal_entry = float(evaluation.optimal_entry or sig.optimal_entry)
                    sig.stop_loss = float(evaluation.stop_loss or sig.stop_loss)
                    sig.tp1 = float(evaluation.tp1 or sig.tp1)
                    sig.tp2 = float(evaluation.tp2 or sig.tp2)
                    sig.extended_target = evaluation.extended_target
                    sig.rr_tp1 = float(evaluation.rr_tp1 or 0.0)
                    sig.rr_tp2 = float(evaluation.rr_tp2 or 0.0)
                    sig.sl_pips = float(evaluation.sl_pips or 0.0)
                    sig.tp1_pips = float(evaluation.tp1_pips or 0.0)
                    sig.tp2_pips = float(evaluation.tp2_pips or 0.0)
                    sig.spread_points = evaluation.spread_points
                    sig.signal_price = price
                    sig.h4_summary = evaluation.h4.structure_label
                    sig.h1_summary = evaluation.h1_zone.zone_type if evaluation.h1_zone else sig.h1_summary
                    sig.m5_summary = evaluation.m5.m5_structure_label if evaluation.m5 else "Terkonfirmasi"
                    sig.confirmation_label = evaluation.m5.confirmation_label if evaluation.m5 else "-"
                    sig.updated_at_utc = now.isoformat()
                    sig.expires_at_utc = (now + timedelta(minutes=self.confirmed_expiry_minutes)).isoformat()
                    sig.max_expires_at_utc = (now + timedelta(minutes=self.confirmed_max_expiry_minutes)).isoformat()
                    sig.notes = evaluation.summary_reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "TERKONFIRMASI", now, price, sig.notes):
                        events.append(
                            SignalStatusEvent(
                                event_type="TERKONFIRMASI",
                                signal=sig,
                                current_price=price,
                                spread_points=evaluation.spread_points,
                                event_time_utc=now,
                                reason=sig.notes,
                                evaluation=evaluation,
                            )
                        )
                    continue

                # Cek apakah area H1 sudah rusak / ditembus atau H4 berbalik arah
                zone_broken = (
                    (sig.direction == "BELI" and price < sig.stop_loss)
                    or (sig.direction == "JUAL" and price > sig.stop_loss)
                    or (sig.direction == "BELI" and evaluation.h4.direction == "TURUN")
                    or (sig.direction == "JUAL" and evaluation.h4.direction == "NAIK")
                )
                if zone_broken:
                    sig.status = "DIBATALKAN"
                    sig.outcome = "CANCELLED"
                    sig.updated_at_utc = now.isoformat()
                    reason = "Area potensial H1 ditembus atau arah tren H4 berubah sebelum konfirmasi M5."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "DIBATALKAN", now, price, reason):
                        events.append(
                            SignalStatusEvent("DIBATALKAN", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

                # Cek masa berlaku peringatan awal
                if now >= self._parse_iso(sig.expires_at_utc):
                    sig.status = "KEDALUWARSA"
                    sig.outcome = "EXPIRED"
                    sig.updated_at_utc = now.isoformat()
                    reason = "Masa berlaku peringatan potensi entry berakhir tanpa konfirmasi M5."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "KEDALUWARSA", now, price, reason):
                        events.append(
                            SignalStatusEvent("KEDALUWARSA", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

            # B. Status TERKONFIRMASI (menunggu harga menyentuh area entry)
            elif sig.status == "TERKONFIRMASI":
                # Cek pembatalan jika SL/struktur jebol sebelum entry tersentuh
                structure_broken = (
                    (sig.direction == "BELI" and low_check <= sig.stop_loss)
                    or (sig.direction == "JUAL" and high_check >= sig.stop_loss)
                    or (sig.direction == "BELI" and evaluation.h4.direction == "TURUN")
                    or (sig.direction == "JUAL" and evaluation.h4.direction == "NAIK")
                )
                if structure_broken:
                    sig.status = "DIBATALKAN"
                    sig.outcome = "CANCELLED"
                    sig.updated_at_utc = now.isoformat()
                    reason = "Struktur pasar rusak / batas Stop Loss tersentuh sebelum harga memasuki area entry."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "DIBATALKAN", now, price, reason):
                        events.append(
                            SignalStatusEvent("DIBATALKAN", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

                # Cek apakah harga menyentuh area entry [entry_low, entry_high]
                touched_entry = (low_check <= sig.entry_high) and (high_check >= sig.entry_low)
                if touched_entry:
                    sig.status = "AKTIF"
                    sig.updated_at_utc = now.isoformat()
                    reason = (
                        f"Harga memasuki area entry ({sig.entry_low:.{sig.digits}f} – "
                        f"{sig.entry_high:.{sig.digits}f}). Posisi dipantau menuju TP1/TP2/SL."
                    )
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "AKTIF", now, price, reason):
                        events.append(
                            SignalStatusEvent("AKTIF", sig, price, evaluation.spread_points, now, reason)
                        )
                    # Lanjutkan cek apakah di candle yang sama TP/SL juga tersentuh
                else:
                    # Belum masuk area entry -> cek batas waktu 15 menit (perpanjang maks 30 mnt jika masih valid)
                    exp_dt = self._parse_iso(sig.expires_at_utc)
                    max_exp_dt = self._parse_iso(sig.max_expires_at_utc)
                    if now >= max_exp_dt:
                        sig.status = "KEDALUWARSA"
                        sig.outcome = "EXPIRED"
                        sig.updated_at_utc = now.isoformat()
                        reason = (
                            f"Harga belum memasuki area entry setelah batas waktu maksimal "
                            f"({self.confirmed_max_expiry_minutes} menit)."
                        )
                        sig.notes = reason
                        self._upsert_signal(sig)
                        if self._record_event_if_new(sig.signal_id, "KEDALUWARSA", now, price, reason):
                            events.append(
                                SignalStatusEvent("KEDALUWARSA", sig, price, evaluation.spread_points, now, reason)
                            )
                        continue
                    if now >= exp_dt and not sig.extended_once:
                        # Perpanjang hingga maks 30 menit hanya jika struktur H4 masih sejalan & SL aman
                        still_valid = (
                            (sig.direction == "BELI" and evaluation.h4.direction == "NAIK" and price > sig.stop_loss)
                            or (sig.direction == "JUAL" and evaluation.h4.direction == "TURUN" and price < sig.stop_loss)
                        )
                        if still_valid:
                            sig.extended_once = True
                            sig.expires_at_utc = max_exp_dt.isoformat()
                            sig.updated_at_utc = now.isoformat()
                            self._upsert_signal(sig)
                            logger.info(
                                "Sinyal %s (%s) diperpanjang otomatis hingga batas maksimal %d menit karena setup masih valid.",
                                sig.signal_id,
                                sig.pair,
                                self.confirmed_max_expiry_minutes,
                            )
                        else:
                            sig.status = "KEDALUWARSA"
                            sig.outcome = "EXPIRED"
                            sig.updated_at_utc = now.isoformat()
                            reason = "Masa berlaku 15 menit habis dan kondisi teknikal sudah berubah."
                            sig.notes = reason
                            self._upsert_signal(sig)
                            if self._record_event_if_new(sig.signal_id, "KEDALUWARSA", now, price, reason):
                                events.append(
                                    SignalStatusEvent("KEDALUWARSA", sig, price, evaluation.spread_points, now, reason)
                                )
                            continue

            # C. Status AKTIF atau TP1_TERCAPAI (pantau SL, TP1, TP2)
            if sig.status in {"AKTIF", "TP1_TERCAPAI"}:
                sl_hit = (
                    (sig.direction == "BELI" and low_check <= sig.stop_loss)
                    or (sig.direction == "JUAL" and high_check >= sig.stop_loss)
                )
                tp2_hit = (
                    (sig.direction == "BELI" and high_check >= sig.tp2)
                    or (sig.direction == "JUAL" and low_check <= sig.tp2)
                )
                tp1_hit_now = (
                    (sig.direction == "BELI" and high_check >= sig.tp1)
                    or (sig.direction == "JUAL" and low_check <= sig.tp1)
                )

                # Konservatif: jika SL & TP tersentuh di bar yang sama dan TP1 belum pernah kena, prioritaskan SL
                if sl_hit and not sig.tp1_hit:
                    sig.status = "SL_TERSENTUH"
                    sig.outcome = "LOSS_SL"
                    sig.realized_r = -1.0
                    sig.updated_at_utc = now.isoformat()
                    reason = f"Stop Loss di {sig.stop_loss:.{sig.digits}f} tersentuh."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "SL_TERSENTUH", now, sig.stop_loss, reason):
                        events.append(
                            SignalStatusEvent("SL_TERSENTUH", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

                if tp1_hit_now and not sig.tp1_hit:
                    sig.tp1_hit = True
                    sig.status = "TP1_TERCAPAI"
                    sig.realized_r = round(sig.rr_tp1 * 0.5, 2)
                    sig.updated_at_utc = now.isoformat()
                    reason = f"Target Pertama (TP1) di {sig.tp1:.{sig.digits}f} tercapai (+{sig.tp1_pips:.1f} pip). Pertimbangkan geser SL ke Break Even."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "TP1_TERCAPAI", now, sig.tp1, reason):
                        events.append(
                            SignalStatusEvent("TP1_TERCAPAI", sig, price, evaluation.spread_points, now, reason)
                        )

                if tp2_hit:
                    sig.tp1_hit = True
                    sig.status = "TP2_TERCAPAI"
                    sig.outcome = "WIN_TP2"
                    sig.realized_r = round((sig.rr_tp1 + sig.rr_tp2) / 2.0, 2)
                    sig.updated_at_utc = now.isoformat()
                    reason = f"Target Kedua (TP2) di {sig.tp2:.{sig.digits}f} tercapai (+{sig.tp2_pips:.1f} pip)."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "TP2_TERCAPAI", now, sig.tp2, reason):
                        events.append(
                            SignalStatusEvent("TP2_TERCAPAI", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

                if sl_hit and sig.tp1_hit:
                    sig.status = "SL_TERSENTUH"
                    sig.outcome = "PARTIAL_WIN_TP1"
                    sig.realized_r = round(max(0.0, sig.rr_tp1 * 0.5 - 0.5), 2)
                    sig.updated_at_utc = now.isoformat()
                    reason = f"Stop Loss di {sig.stop_loss:.{sig.digits}f} tersentuh setelah TP1 tercapai sebelumnya."
                    sig.notes = reason
                    self._upsert_signal(sig)
                    if self._record_event_if_new(sig.signal_id, "SL_TERSENTUH", now, sig.stop_loss, reason):
                        events.append(
                            SignalStatusEvent("SL_TERSENTUH", sig, price, evaluation.spread_points, now, reason)
                        )
                    continue

        # ------------------------------------------------------------------
        # 2. Jika tidak ada sinyal aktif di pair ini, buat sinyal baru bila memenuhi syarat
        # ------------------------------------------------------------------
        still_active = self.get_active_signals(pair)
        if still_active or evaluation.stage == "NONE" or evaluation.h1_zone is None:
            return events

        # Anti-duplikat: jangan kirim ulang zona persis sama yang baru selesai dalam 60 menit terakhir
        if self._was_zone_recently_signaled(pair, evaluation.h1_zone.zone_id, now, cooldown_minutes=60):
            logger.info(
                "Anti-duplikat: zona %s pada %s sudah pernah diproses baru-baru ini.",
                evaluation.h1_zone.zone_id,
                pair,
            )
            return events

        new_id = f"{pair}_{now.strftime('%Y%m%d%H%M')}_{uuid.uuid4().hex[:6].upper()}"

        if evaluation.stage == "PERINGATAN_POTENSI":
            sig = TrackedSignal(
                signal_id=new_id,
                pair=pair,
                direction=evaluation.direction,
                status="PERINGATAN_POTENSI",
                zone_id=evaluation.h1_zone.zone_id,
                digits=evaluation.digits,
                pip_size=evaluation.pip_size,
                h4_summary=evaluation.h4.structure_label,
                h1_summary=evaluation.h1_zone.zone_type,
                m5_summary="Menunggu konfirmasi",
                confirmation_label="Belum terkonfirmasi",
                entry_low=float(evaluation.entry_low or evaluation.h1_zone.zone_low),
                entry_high=float(evaluation.entry_high or evaluation.h1_zone.zone_high),
                optimal_entry=float(evaluation.optimal_entry or evaluation.h1_zone.mid_price),
                stop_loss=float(evaluation.stop_loss or 0.0),
                tp1=float(evaluation.tp1 or evaluation.h1_zone.tp1),
                tp2=float(evaluation.tp2 or evaluation.h1_zone.tp2),
                extended_target=evaluation.extended_target,
                rr_tp1=0.0,
                rr_tp2=0.0,
                sl_pips=0.0,
                tp1_pips=0.0,
                tp2_pips=0.0,
                spread_points=evaluation.spread_points,
                signal_price=price,
                lot_size=evaluation.lot_size,
                created_at_utc=now.isoformat(),
                updated_at_utc=now.isoformat(),
                expires_at_utc=(now + timedelta(minutes=self.warning_expiry_minutes)).isoformat(),
                max_expires_at_utc=(now + timedelta(minutes=self.warning_expiry_minutes)).isoformat(),
                notes=evaluation.summary_reason,
            )
            self._upsert_signal(sig)
            if self._record_event_if_new(sig.signal_id, "PERINGATAN_POTENSI", now, price, sig.notes):
                events.append(
                    SignalStatusEvent(
                        event_type="PERINGATAN_POTENSI",
                        signal=sig,
                        current_price=price,
                        spread_points=evaluation.spread_points,
                        event_time_utc=now,
                        reason=sig.notes,
                        evaluation=evaluation,
                    )
                )
        elif evaluation.stage == "TERKONFIRMASI":
            sig = TrackedSignal(
                signal_id=new_id,
                pair=pair,
                direction=evaluation.direction,
                status="TERKONFIRMASI",
                zone_id=evaluation.h1_zone.zone_id,
                digits=evaluation.digits,
                pip_size=evaluation.pip_size,
                h4_summary=evaluation.h4.structure_label,
                h1_summary=evaluation.h1_zone.zone_type,
                m5_summary=evaluation.m5.m5_structure_label if evaluation.m5 else "Terkonfirmasi",
                confirmation_label=evaluation.m5.confirmation_label if evaluation.m5 else "-",
                entry_low=float(evaluation.entry_low or price),
                entry_high=float(evaluation.entry_high or price),
                optimal_entry=float(evaluation.optimal_entry or price),
                stop_loss=float(evaluation.stop_loss or 0.0),
                tp1=float(evaluation.tp1 or evaluation.h1_zone.tp1),
                tp2=float(evaluation.tp2 or evaluation.h1_zone.tp2),
                extended_target=evaluation.extended_target,
                rr_tp1=float(evaluation.rr_tp1 or 0.0),
                rr_tp2=float(evaluation.rr_tp2 or 0.0),
                sl_pips=float(evaluation.sl_pips or 0.0),
                tp1_pips=float(evaluation.tp1_pips or 0.0),
                tp2_pips=float(evaluation.tp2_pips or 0.0),
                spread_points=evaluation.spread_points,
                signal_price=price,
                lot_size=evaluation.lot_size,
                created_at_utc=now.isoformat(),
                updated_at_utc=now.isoformat(),
                expires_at_utc=(now + timedelta(minutes=self.confirmed_expiry_minutes)).isoformat(),
                max_expires_at_utc=(now + timedelta(minutes=self.confirmed_max_expiry_minutes)).isoformat(),
                notes=evaluation.summary_reason,
            )
            self._upsert_signal(sig)
            if self._record_event_if_new(sig.signal_id, "TERKONFIRMASI", now, price, sig.notes):
                events.append(
                    SignalStatusEvent(
                        event_type="TERKONFIRMASI",
                        signal=sig,
                        current_price=price,
                        spread_points=evaluation.spread_points,
                        event_time_utc=now,
                        reason=sig.notes,
                        evaluation=evaluation,
                    )
                )

        return events

    def _was_zone_recently_signaled(
        self,
        pair: str,
        zone_id: str,
        now_utc: datetime,
        cooldown_minutes: int = 60,
    ) -> bool:
        """Mencegah sinyal berulang pada zona H1 yang persis sama dalam jendela waktu singkat."""
        cutoff = (now_utc - timedelta(minutes=cooldown_minutes)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT signal_id FROM signals
                WHERE pair = ? AND zone_id = ? AND updated_at_utc >= ?
                LIMIT 1
                """,
                (pair.upper(), zone_id, cutoff),
            ).fetchone()
        return row is not None

    def get_performance_stats(self, pair: str | None = None) -> dict[str, Any]:
        """Menghitung statistik riwayat & evaluasi performa strategi."""
        params: list[Any] = []
        where = ""
        if pair:
            where = "WHERE pair = ?"
            params.append(pair.upper())

        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM signals {where}", params).fetchall()

        total = len(rows)
        active = sum(1 for r in rows if r["status"] in ACTIVE_LIFECYCLE_STATUSES)
        win_tp2 = sum(1 for r in rows if r["outcome"] == "WIN_TP2")
        partial_tp1 = sum(1 for r in rows if r["outcome"] == "PARTIAL_WIN_TP1")
        loss_sl = sum(1 for r in rows if r["outcome"] == "LOSS_SL")
        cancelled = sum(1 for r in rows if r["outcome"] == "CANCELLED")
        expired = sum(1 for r in rows if r["outcome"] == "EXPIRED")

        closed_trades = win_tp2 + partial_tp1 + loss_sl
        wins = win_tp2 + partial_tp1
        win_rate = round((wins / closed_trades) * 100.0, 1) if closed_trades > 0 else 0.0
        net_r = round(sum(float(r["realized_r"]) for r in rows), 2)
        rr_values = [float(r["rr_tp1"]) for r in rows if float(r["rr_tp1"]) > 0]
        avg_rr = round(sum(rr_values) / len(rr_values), 2) if rr_values else 0.0

        return {
            "pair": pair.upper() if pair else "SEMUA PAIR",
            "total_signals": total,
            "active_signals": active,
            "closed_trades": closed_trades,
            "win_tp2": win_tp2,
            "partial_win_tp1": partial_tp1,
            "loss_sl": loss_sl,
            "cancelled": cancelled,
            "expired": expired,
            "win_rate_pct": win_rate,
            "avg_rr_tp1": avg_rr,
            "total_net_r": net_r,
        }

    def format_performance_report_html(self, pair: str | None = None) -> str:
        """Memformat laporan statistik & evaluasi performa strategi (Bahasa Indonesia)."""
        st = self.get_performance_stats(pair)
        return (
            f"📈 <b>EVALUASI &amp; STATISTIK SINYAL ({st['pair']})</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Total Riwayat Sinyal:</b> {st['total_signals']}\n"
            f"🔄 <b>Sedang Aktif / Dipantau:</b> {st['active_signals']}\n"
            f"✅ <b>TP2 Tercapai (Full Win):</b> {st['win_tp2']}\n"
            f"🎯 <b>TP1 Tercapai (Partial Win):</b> {st['partial_win_tp1']}\n"
            f"🛑 <b>Stop Loss Tersentuh:</b> {st['loss_sl']}\n"
            f"⚠️ <b>Dibatalkan:</b> {st['cancelled']} | ⌛ <b>Kedaluwarsa:</b> {st['expired']}\n\n"
            f"🏆 <b>Win Rate (Closed Trade):</b> <code>{st['win_rate_pct']:.1f}%</code> ({st['closed_trades']} trade)\n"
            f"📐 <b>Rata-rata R:R TP1:</b> <code>1:{st['avg_rr_tp1']:.2f}</code>\n"
            f"💹 <b>Akumulasi Net R:</b> <code>{st['total_net_r']:+.2f}R</code>\n\n"
            f"<i>Data tersimpan otomatis di {self.db_path.as_posix()} (mode read-only).</i>"
        )
