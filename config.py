"""Modul konfigurasi aplikasi `mt5-gemini-telegram-analyst`.

Memuat variabel lingkungan dari file `.env` (menggunakan `python-dotenv` jika
tersedia, atau parser bawaan sebagai fallback) lalu memvalidasi seluruh
pengaturan penting sebelum pipeline dijalankan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Daftar timeframe MT5 yang didukung oleh aplikasi
VALID_TIMEFRAMES: frozenset[str] = frozenset(
    {"M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1"}
)

# Sumber data pasar yang didukung
VALID_DATA_SOURCES: frozenset[str] = frozenset({"auto", "mt5", "yfinance", "csv"})

# Mode mesin analisis yang didukung ("smc" = algoritmik MTF H4/H1/M5 murni, "gemini" = legacy AI)
VALID_ENGINE_MODES: frozenset[str] = frozenset({"smc", "gemini"})

# Pola nilai placeholder yang tidak boleh lolos validasi mode live
_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "isi_dengan_",
    "your_",
    "replace_",
    "changeme",
    "example",
)


class ConfigValidationError(ValueError):
    """Error khusus ketika konfigurasi aplikasi tidak valid atau tidak lengkap."""


def _parse_bool(value: str | None, default: bool = False) -> bool:
    """Mengonversi string environment menjadi nilai boolean."""
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "ya", "on"}


def _parse_int(name: str, value: str | None, default: int) -> int:
    """Mengonversi string environment menjadi integer dengan pesan error jelas."""
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigValidationError(
            f"Konfigurasi '{name}' harus berupa bilangan bulat, diterima: {value!r}"
        ) from exc


def _parse_float(name: str, value: str | None, default: float) -> float:
    """Mengonversi string environment menjadi float dengan pesan error jelas."""
    if value is None or value.strip() == "":
        return default
    try:
        return float(value.strip())
    except ValueError as exc:
        raise ConfigValidationError(
            f"Konfigurasi '{name}' harus berupa angka desimal, diterima: {value!r}"
        ) from exc


def _parse_list(value: str | None, default: list[str]) -> list[str]:
    """Memecah string dipisahkan koma menjadi daftar huruf kapital bersih."""
    if value is None or value.strip() == "":
        return list(default)
    return [item.strip().upper() for item in value.split(",") if item.strip()]


def _parse_chat_ids(value: str | None) -> list[str]:
    """Memecah satu atau beberapa Telegram Chat ID (dipisahkan koma).

    Menghapus spasi berlebih, entri kosong, dan duplikasi dengan mempertahankan
    urutan asli.
    """
    if value is None or value.strip() == "":
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in value.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _is_valid_chat_id(chat_id: str) -> bool:
    """Memeriksa apakah Telegram Chat ID berupa angka bulat (mendukung tanda '-')."""
    if not chat_id:
        return False
    numeric_part = chat_id[1:] if chat_id.startswith("-") else chat_id
    return numeric_part.isdigit()


def _parse_spread_map(value: str | None) -> dict[str, float]:
    """Mem-parsing JSON batas spread per pair menjadi dictionary ter-normalisasi."""
    default_map = {"XAUUSD": 50.0, "BTCUSD": 100.0}
    if value is None or value.strip() == "":
        return default_map
    try:
        raw = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ConfigValidationError(
            f"Konfigurasi 'MAX_SPREAD_POINTS_JSON' bukan JSON valid: {exc}"
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigValidationError(
            "Konfigurasi 'MAX_SPREAD_POINTS_JSON' harus berupa objek JSON."
        )

    parsed: dict[str, float] = {}
    for pair_key, limit_val in raw.items():
        try:
            numeric_limit = float(limit_val)
        except (TypeError, ValueError) as exc:
            raise ConfigValidationError(
                f"Batas spread untuk '{pair_key}' harus berupa angka, diterima: {limit_val!r}"
            ) from exc
        if numeric_limit <= 0:
            raise ConfigValidationError(
                f"Batas spread untuk '{pair_key}' harus lebih besar dari 0."
            )
        parsed[str(pair_key).strip().upper()] = numeric_limit
    return parsed


def _is_placeholder(value: str) -> bool:
    """Memeriksa apakah sebuah kredensial masih berisi teks placeholder contoh."""
    cleaned = value.strip().lower()
    if not cleaned:
        return True
    if cleaned.startswith(_PLACEHOLDER_PREFIXES):
        return True
    # Deteksi nilai contoh bawaan dari .env.example
    return cleaned in {
        "1234567890:abcdefghi jklmnopqrstuvwxy z".replace(" ", ""),
        "1234567890:abcdefghijklmnopqrstuvwxy",
        "1234567890:abcdefghijklmnopqrstuvwxyz",
        "123456789",
        "namabroker-server",
    }


def _load_env_file(env_path: str | Path | None = None) -> Path | None:
    """Memuat file `.env` ke `os.environ` tanpa menimpa variabel yang sudah ada.

    Menggunakan `python-dotenv` apabila terpasang. Jika tidak tersedia
    (misalnya saat pengujian offline minimal), digunakan parser bawaan Python.
    """
    if env_path is not None:
        candidate = Path(env_path)
    else:
        candidate = Path(__file__).resolve().parent / ".env"

    if not candidate.exists():
        logger.debug("File .env tidak ditemukan di %s; memakai environment sistem.", candidate)
        return None

    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv(dotenv_path=candidate, override=False)
        logger.debug("File .env berhasil dimuat melalui python-dotenv: %s", candidate)
        return candidate
    except ImportError:
        logger.debug(
            "python-dotenv belum terpasang; menggunakan parser .env bawaan."
        )

    # Parser fallback sederhana untuk format KEY=VALUE
    with candidate.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            # Hapus tanda kutip pembungkus tunggal atau ganda
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                val = val[1:-1]
            os.environ.setdefault(key, val)

    return candidate


@dataclass
class AppConfig:
    """Kumpulan seluruh parameter konfigurasi aplikasi."""

    # Kredensial dan pengaturan Gemini API
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_temperature: float = 0.2

    # Kredensial MetaTrader 5 (opsional bila memakai mode terminal aktif / CSV)
    mt5_login: int | None = None
    mt5_password: str = ""
    mt5_server: str = ""
    mt5_path: str = ""

    # Kredensial Telegram Bot (mendukung 1 atau banyak Chat ID dipisahkan koma)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_chat_ids: list[str] = field(default_factory=list)

    # Pengaturan instrumen dan timeframe (Top-Down: H4/H1 tren -> M5 entry)
    pairs: list[str] = field(default_factory=lambda: ["XAUUSD", "BTCUSD"])
    timeframes: list[str] = field(default_factory=lambda: ["H4", "H1", "M5"])
    trend_timeframes: list[str] = field(default_factory=lambda: ["H4", "H1"])
    entry_timeframe: str = "M5"
    candle_count: int = 200

    # Guardrail keyakinan, batas spread, lot & target pips aman (XAUUSD: 1 pip = $0.10, BTCUSD: $1.00)
    min_confidence_score: int = 65
    min_tp1_pips: float = 100.0
    max_safe_tp_pips: float = 300.0
    max_sl_pips: float = 100.0
    recommended_lot_size: float = 0.10
    default_max_spread_points: float = 30.0
    max_spread_points_map: dict[str, float] = field(
        default_factory=lambda: {"XAUUSD": 50.0, "BTCUSD": 100.0}
    )

    # Mode mesin analisis & parameter strategi SMC Zero-Floating (H4 -> H1 -> M5)
    engine_mode: str = "smc"  # "smc" (algoritmik deterministik) atau "gemini"
    min_rr_ratio: float = 2.0
    proximity_atr_multiplier: float = 2.5
    sl_atr_buffer_multiplier: float = 0.35
    max_entry_drift_atr: float = 2.0
    max_sl_pips_btc: float = 600.0
    warning_expiry_minutes: int = 180
    confirmed_expiry_minutes: int = 15
    confirmed_max_expiry_minutes: int = 30
    signals_db_file: str = "logs/signals_history.db"

    # Filter berita ekonomi berdampak tinggi (High-Impact News USD)
    enable_news_filter: bool = True
    news_window_minutes: int = 30
    news_cache_file: str = "logs/economic_news_cache.json"
    apply_news_filter_to_btc: bool = False

    # Penjadwalan, polling real-time, dan anti-spam
    schedule_interval_minutes: int = 5
    poll_interval_seconds: int = 30
    cooldown_minutes: int = 15
    cooldown_state_file: str = "logs/sent_signals_state.json"
    control_state_file: str = "logs/bot_control_state.json"
    enable_telegram_commands: bool = True
    send_only_valid_signals: bool = True

    # Pengaturan sumber data & fallback CSV
    data_source: str = "auto"  # "auto", "mt5", "yfinance", "csv"
    csv_fallback_dir: str = "data"
    force_csv_fallback: bool = False

    # Logging
    log_file: str = "logs/analyst.log"
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        """Menjaga sinkronisasi antara `telegram_chat_id` dan `telegram_chat_ids`."""
        if self.telegram_chat_ids:
            normalized = _parse_chat_ids(",".join(str(cid) for cid in self.telegram_chat_ids))
            self.telegram_chat_ids = normalized
            self.telegram_chat_id = ",".join(normalized)
        elif self.telegram_chat_id:
            normalized = _parse_chat_ids(self.telegram_chat_id)
            self.telegram_chat_ids = normalized
            self.telegram_chat_id = ",".join(normalized)

    def __repr__(self) -> str:
        """Representasi aman yang menyembunyikan seluruh kredensial rahasia."""
        summary = self.redacted_summary()
        return f"AppConfig({summary})"

    def redacted_summary(self) -> dict[str, Any]:
        """Mengembalikan ringkasan konfigurasi tanpa membocorkan rahasia."""
        return {
            "gemini_api_key": "***" if self.gemini_api_key else "",
            "gemini_model": self.gemini_model,
            "gemini_temperature": self.gemini_temperature,
            "mt5_login": "***" if self.mt5_login else None,
            "mt5_password": "***" if self.mt5_password else "",
            "mt5_server": self.mt5_server,
            "telegram_bot_token": "***" if self.telegram_bot_token else "",
            "telegram_chat_id": (
                f"*** ({len(self.telegram_chat_ids)} chat)"
                if self.telegram_chat_ids
                else ""
            ),
            "pairs": self.pairs,
            "timeframes": self.timeframes,
            "trend_timeframes": self.trend_timeframes,
            "entry_timeframe": self.entry_timeframe,
            "candle_count": self.candle_count,
            "min_confidence_score": self.min_confidence_score,
            "min_tp1_pips": self.min_tp1_pips,
            "max_safe_tp_pips": self.max_safe_tp_pips,
            "max_sl_pips": self.max_sl_pips,
            "recommended_lot_size": self.recommended_lot_size,
            "engine_mode": self.engine_mode,
            "min_rr_ratio": self.min_rr_ratio,
            "proximity_atr_multiplier": self.proximity_atr_multiplier,
            "sl_atr_buffer_multiplier": self.sl_atr_buffer_multiplier,
            "warning_expiry_minutes": self.warning_expiry_minutes,
            "confirmed_expiry_minutes": self.confirmed_expiry_minutes,
            "confirmed_max_expiry_minutes": self.confirmed_max_expiry_minutes,
            "signals_db_file": self.signals_db_file,
            "enable_news_filter": self.enable_news_filter,
            "news_window_minutes": self.news_window_minutes,
            "default_max_spread_points": self.default_max_spread_points,
            "max_spread_points_map": self.max_spread_points_map,
            "schedule_interval_minutes": self.schedule_interval_minutes,
            "poll_interval_seconds": self.poll_interval_seconds,
            "cooldown_minutes": self.cooldown_minutes,
            "cooldown_state_file": self.cooldown_state_file,
            "control_state_file": self.control_state_file,
            "enable_telegram_commands": self.enable_telegram_commands,
            "send_only_valid_signals": self.send_only_valid_signals,
            "data_source": self.data_source,
            "csv_fallback_dir": self.csv_fallback_dir,
            "force_csv_fallback": self.force_csv_fallback,
            "log_file": self.log_file,
            "log_level": self.log_level,
        }

    def get_max_spread_points(self, pair: str) -> float:
        """Mengambil batas maksimum spread (points) untuk pair tertentu."""
        return float(
            self.max_spread_points_map.get(
                pair.strip().upper(), self.default_max_spread_points
            )
        )

    def validate(self, require_live_credentials: bool = True) -> None:
        """Memvalidasi konsistensi seluruh parameter konfigurasi.

        Args:
            require_live_credentials: Jika True, wajibkan kredensial Gemini dan
                Telegram terisi valid (bukan teks placeholder).
        """
        errors: list[str] = []

        if not self.pairs:
            errors.append("TRADING_PAIRS tidak boleh kosong.")

        if not self.timeframes:
            errors.append("TIMEFRAMES tidak boleh kosong.")
        else:
            invalid_tfs = [tf for tf in self.timeframes if tf not in VALID_TIMEFRAMES]
            if invalid_tfs:
                errors.append(
                    f"Timeframe tidak valid: {invalid_tfs}. "
                    f"Pilihan valid: {sorted(VALID_TIMEFRAMES)}"
                )

        if not self.trend_timeframes:
            errors.append("TREND_TIMEFRAMES tidak boleh kosong.")
        else:
            invalid_trend = [
                tf for tf in self.trend_timeframes if tf not in VALID_TIMEFRAMES
            ]
            if invalid_trend:
                errors.append(
                    f"TREND_TIMEFRAMES tidak valid: {invalid_trend}. "
                    f"Pilihan valid: {sorted(VALID_TIMEFRAMES)}"
                )

        if self.entry_timeframe not in VALID_TIMEFRAMES:
            errors.append(
                f"ENTRY_TIMEFRAME tidak valid: {self.entry_timeframe!r}. "
                f"Pilihan valid: {sorted(VALID_TIMEFRAMES)}"
            )

        if self.min_tp1_pips <= 0:
            errors.append("MIN_TP1_PIPS harus lebih besar dari 0.")
        if self.max_safe_tp_pips < self.min_tp1_pips:
            errors.append(
                "MAX_SAFE_TP_PIPS harus lebih besar atau sama dengan MIN_TP1_PIPS."
            )
        if self.max_sl_pips <= 0:
            errors.append("MAX_SL_PIPS harus lebih besar dari 0.")
        if self.recommended_lot_size <= 0:
            errors.append("RECOMMENDED_LOT_SIZE harus lebih besar dari 0.")

        if self.candle_count < 50:
            errors.append(
                f"CANDLE_COUNT minimal 50 candle untuk perhitungan indikator (diterima: {self.candle_count})."
            )
        elif self.candle_count < 200:
            logger.warning(
                "CANDLE_COUNT (%d) kurang dari 200; akurasi EMA 200 mungkin berkurang.",
                self.candle_count,
            )

        if not (0 <= self.min_confidence_score <= 100):
            errors.append(
                f"MIN_CONFIDENCE_SCORE harus di antara 0-100 (diterima: {self.min_confidence_score})."
            )

        if not (0.0 <= self.gemini_temperature <= 2.0):
            errors.append(
                f"GEMINI_TEMPERATURE harus di antara 0.0-2.0 (diterima: {self.gemini_temperature})."
            )

        if self.schedule_interval_minutes < 1:
            errors.append("SCHEDULE_INTERVAL_MINUTES minimal 1 menit.")
        if self.poll_interval_seconds < 5:
            errors.append("POLL_INTERVAL_SECONDS minimal 5 detik agar aman dari rate limit.")

        if self.cooldown_minutes < 0:
            errors.append("COOLDOWN_MINUTES tidak boleh negatif.")

        if self.data_source not in VALID_DATA_SOURCES:
            errors.append(
                f"DATA_SOURCE tidak valid: {self.data_source!r}. "
                f"Pilihan valid: {sorted(VALID_DATA_SOURCES)}"
            )

        if self.engine_mode not in VALID_ENGINE_MODES:
            errors.append(
                f"ENGINE_MODE tidak valid: {self.engine_mode!r}. "
                f"Pilihan valid: {sorted(VALID_ENGINE_MODES)}"
            )

        if self.min_rr_ratio < 1.0:
            errors.append("MIN_RR_RATIO minimal 1.0 (disarankan 2.0 untuk 1:2).")

        if self.confirmed_expiry_minutes < 5:
            errors.append("CONFIRMED_EXPIRY_MINUTES minimal 5 menit.")
        if self.confirmed_max_expiry_minutes < self.confirmed_expiry_minutes:
            errors.append(
                "CONFIRMED_MAX_EXPIRY_MINUTES harus >= CONFIRMED_EXPIRY_MINUTES."
            )

        if self.default_max_spread_points <= 0:
            errors.append("DEFAULT_MAX_SPREAD_POINTS harus lebih besar dari 0.")

        for pair_key, limit_val in self.max_spread_points_map.items():
            if limit_val <= 0:
                errors.append(
                    f"Batas spread untuk pair '{pair_key}' harus lebih besar dari 0."
                )

        if require_live_credentials:
            if self.engine_mode == "gemini" and _is_placeholder(self.gemini_api_key):
                errors.append(
                    "GEMINI_API_KEY belum diisi atau masih berupa placeholder."
                )
            if _is_placeholder(self.telegram_bot_token):
                errors.append(
                    "TELEGRAM_BOT_TOKEN belum diisi atau masih berupa placeholder."
                )
            if not self.telegram_chat_ids:
                errors.append(
                    "TELEGRAM_CHAT_ID belum diisi atau masih berupa placeholder."
                )
            else:
                for cid in self.telegram_chat_ids:
                    if _is_placeholder(cid):
                        errors.append(
                            f"TELEGRAM_CHAT_ID '{cid}' masih berupa placeholder."
                        )
                    elif not _is_valid_chat_id(cid):
                        errors.append(
                            f"TELEGRAM_CHAT_ID '{cid}' harus berupa angka bulat "
                            "(boleh diawali '-' untuk grup/channel)."
                        )

        if errors:
            joined = "\n - ".join(errors)
            raise ConfigValidationError(f"Konfigurasi tidak valid:\n - {joined}")


def load_config(
    env_path: str | Path | None = None,
    require_live_credentials: bool = False,
) -> AppConfig:
    """Memuat file `.env`, membangun `AppConfig`, dan memvalidasinya."""
    _load_env_file(env_path)

    raw_mt5_login = os.getenv("MT5_LOGIN", "").strip()
    mt5_login: int | None = None
    if raw_mt5_login:
        try:
            mt5_login = int(raw_mt5_login)
        except ValueError:
            logger.warning(
                "MT5_LOGIN bukan angka valid (%r); login numerik akan diabaikan.",
                raw_mt5_login,
            )

    raw_chat_ids = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not raw_chat_ids:
        raw_chat_ids = os.getenv("TELEGRAM_CHAT_IDS", "").strip()
    parsed_chat_ids = _parse_chat_ids(raw_chat_ids)

    config = AppConfig(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        or "gemini-2.5-flash",
        gemini_temperature=_parse_float(
            "GEMINI_TEMPERATURE", os.getenv("GEMINI_TEMPERATURE"), 0.2
        ),
        mt5_login=mt5_login,
        mt5_password=os.getenv("MT5_PASSWORD", "").strip(),
        mt5_server=os.getenv("MT5_SERVER", "").strip(),
        mt5_path=os.getenv("MT5_PATH", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=",".join(parsed_chat_ids),
        telegram_chat_ids=parsed_chat_ids,
        pairs=_parse_list(os.getenv("TRADING_PAIRS"), ["XAUUSD", "BTCUSD"]),
        timeframes=_parse_list(os.getenv("TIMEFRAMES"), ["H4", "H1", "M5"]),
        trend_timeframes=_parse_list(os.getenv("TREND_TIMEFRAMES"), ["H4", "H1"]),
        entry_timeframe=(
            os.getenv("ENTRY_TIMEFRAME", "M5").strip().upper() or "M5"
        ),
        candle_count=_parse_int("CANDLE_COUNT", os.getenv("CANDLE_COUNT"), 200),
        min_confidence_score=_parse_int(
            "MIN_CONFIDENCE_SCORE", os.getenv("MIN_CONFIDENCE_SCORE"), 65
        ),
        min_tp1_pips=_parse_float("MIN_TP1_PIPS", os.getenv("MIN_TP1_PIPS"), 100.0),
        max_safe_tp_pips=_parse_float(
            "MAX_SAFE_TP_PIPS", os.getenv("MAX_SAFE_TP_PIPS"), 300.0
        ),
        max_sl_pips=_parse_float("MAX_SL_PIPS", os.getenv("MAX_SL_PIPS"), 100.0),
        recommended_lot_size=_parse_float(
            "RECOMMENDED_LOT_SIZE", os.getenv("RECOMMENDED_LOT_SIZE"), 0.10
        ),
        default_max_spread_points=_parse_float(
            "DEFAULT_MAX_SPREAD_POINTS", os.getenv("DEFAULT_MAX_SPREAD_POINTS"), 30.0
        ),
        max_spread_points_map=_parse_spread_map(os.getenv("MAX_SPREAD_POINTS_JSON")),
        engine_mode=os.getenv("ENGINE_MODE", "smc").strip().lower() or "smc",
        min_rr_ratio=_parse_float("MIN_RR_RATIO", os.getenv("MIN_RR_RATIO"), 2.0),
        proximity_atr_multiplier=_parse_float(
            "PROXIMITY_ATR_MULTIPLIER", os.getenv("PROXIMITY_ATR_MULTIPLIER"), 2.5
        ),
        sl_atr_buffer_multiplier=_parse_float(
            "SL_ATR_BUFFER_MULTIPLIER", os.getenv("SL_ATR_BUFFER_MULTIPLIER"), 0.35
        ),
        max_entry_drift_atr=_parse_float(
            "MAX_ENTRY_DRIFT_ATR", os.getenv("MAX_ENTRY_DRIFT_ATR"), 2.0
        ),
        max_sl_pips_btc=_parse_float(
            "MAX_SL_PIPS_BTC", os.getenv("MAX_SL_PIPS_BTC"), 600.0
        ),
        warning_expiry_minutes=_parse_int(
            "WARNING_EXPIRY_MINUTES", os.getenv("WARNING_EXPIRY_MINUTES"), 180
        ),
        confirmed_expiry_minutes=_parse_int(
            "CONFIRMED_EXPIRY_MINUTES", os.getenv("CONFIRMED_EXPIRY_MINUTES"), 15
        ),
        confirmed_max_expiry_minutes=_parse_int(
            "CONFIRMED_MAX_EXPIRY_MINUTES", os.getenv("CONFIRMED_MAX_EXPIRY_MINUTES"), 30
        ),
        signals_db_file=os.getenv("SIGNALS_DB_FILE", "logs/signals_history.db").strip()
        or "logs/signals_history.db",
        enable_news_filter=_parse_bool(os.getenv("ENABLE_NEWS_FILTER"), True),
        news_window_minutes=_parse_int(
            "NEWS_WINDOW_MINUTES", os.getenv("NEWS_WINDOW_MINUTES"), 30
        ),
        news_cache_file=os.getenv(
            "NEWS_CACHE_FILE", "logs/economic_news_cache.json"
        ).strip()
        or "logs/economic_news_cache.json",
        apply_news_filter_to_btc=_parse_bool(
            os.getenv("APPLY_NEWS_FILTER_TO_BTC"), False
        ),
        schedule_interval_minutes=_parse_int(
            "SCHEDULE_INTERVAL_MINUTES", os.getenv("SCHEDULE_INTERVAL_MINUTES"), 5
        ),
        poll_interval_seconds=_parse_int(
            "POLL_INTERVAL_SECONDS", os.getenv("POLL_INTERVAL_SECONDS"), 30
        ),
        cooldown_minutes=_parse_int(
            "COOLDOWN_MINUTES", os.getenv("COOLDOWN_MINUTES"), 15
        ),
        cooldown_state_file=os.getenv(
            "COOLDOWN_STATE_FILE", "logs/sent_signals_state.json"
        ).strip()
        or "logs/sent_signals_state.json",
        control_state_file=os.getenv(
            "CONTROL_STATE_FILE", "logs/bot_control_state.json"
        ).strip()
        or "logs/bot_control_state.json",
        enable_telegram_commands=_parse_bool(
            os.getenv("ENABLE_TELEGRAM_COMMANDS"), True
        ),
        send_only_valid_signals=_parse_bool(
            os.getenv("SEND_ONLY_VALID_SIGNALS"), True
        ),
        data_source=os.getenv("DATA_SOURCE", "auto").strip().lower() or "auto",
        csv_fallback_dir=os.getenv("CSV_FALLBACK_DIR", "data").strip() or "data",
        force_csv_fallback=_parse_bool(os.getenv("FORCE_CSV_FALLBACK"), False),
        log_file=os.getenv("LOG_FILE", "logs/analyst.log").strip()
        or "logs/analyst.log",
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )

    config.validate(require_live_credentials=require_live_credentials)
    return config
