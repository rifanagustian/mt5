"""Konektor data pasar MetaTrader 5 (MT5) dalam mode READ-ONLY ketat.

Modul ini HANYA diizinkan membaca data historis OHLCV dan informasi simbol
melalui fungsi baca: `initialize()`, `symbol_info()`, `symbol_info_tick()`,
dan `copy_rates_from_pos()` (serta utilitas `shutdown()` dan `last_error()`).
Modul ini tidak menyediakan fungsi transaksi atau eksekusi pesanan apa pun.

Mendukung tiga sumber data read-only sesuai `DATA_SOURCE`:
- `mt5`: terminal MetaTrader 5 Windows (`MT5_LIVE`)
- `yfinance`: feed pasar real lintas OS melalui Yahoo Finance (`YFINANCE_LIVE`)
- `csv`: file CSV lokal untuk pengujian offline (`CSV_FALLBACK`)
- `auto`: memilih MT5 di Windows bila tersedia, lalu `yfinance` di Linux/non-Windows,
  atau CSV fallback apabila keduanya tidak tersedia.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import logging
from pathlib import Path
import platform
from typing import Any

import pandas as pd

from config import AppConfig

logger = logging.getLogger(__name__)

# Kolom wajib yang harus ada pada dataset OHLCV
REQUIRED_OHLCV_COLUMNS: tuple[str, ...] = ("time", "open", "high", "low", "close")
OPTIONAL_OHLCV_COLUMNS: tuple[str, ...] = ("tick_volume", "spread", "real_volume")

# Pemetaan simbol trading umum ke ticker Yahoo Finance (`yfinance`)
_YFINANCE_SYMBOL_MAP: dict[str, str] = {
    "XAUUSD": "GC=F",
    "XAGUSD": "SI=F",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "AUDUSD": "AUDUSD=X",
    "USDCAD": "USDCAD=X",
    "USDCHF": "USDCHF=X",
    "NZDUSD": "NZDUSD=X",
    "BTCUSD": "BTC-USD",
    "ETHUSD": "ETH-USD",
}

# Konfigurasi interval dan periode pengambilan data `yfinance` per timeframe
_YFINANCE_TIMEFRAME_MAP: dict[str, tuple[str, str, str | None]] = {
    "M1": ("1m", "5d", None),
    "M5": ("5m", "10d", None),
    "M15": ("15m", "1mo", None),
    "M30": ("30m", "1mo", None),
    "H1": ("60m", "60d", None),
    "H4": ("60m", "120d", "4h"),
    "D1": ("1d", "2y", None),
    "W1": ("1wk", "5y", None),
    "MN1": ("1mo", "max", None),
}


def _infer_point_and_digits(pair: str) -> tuple[float, int]:
    """Memperkirakan ukuran `point` dan jumlah `digits` berdasarkan nama pair."""
    normalized = pair.upper()
    if "XAU" in normalized or "XAG" in normalized:
        return 0.01, 2
    if "JPY" in normalized:
        return 0.001, 3
    if any(token in normalized for token in ("BTC", "ETH", "US30", "NAS100")):
        return 0.01, 2
    return 0.00001, 5


def _resolve_yfinance_symbol(pair: str) -> str:
    """Mengonversi nama simbol MT5 menjadi ticker valid untuk `yfinance`."""
    normalized = pair.strip().upper()
    if normalized in _YFINANCE_SYMBOL_MAP:
        return _YFINANCE_SYMBOL_MAP[normalized]
    if len(normalized) == 6 and normalized.isalpha():
        return f"{normalized}=X"
    return normalized


@dataclass
class SymbolMarketData:
    """Wadah terstruktur untuk data pasar OHLCV dan harga tick terbaru."""

    pair: str
    timeframe: str
    ohlcv: pd.DataFrame
    bid: float
    ask: float
    point: float
    digits: int
    current_spread_points: float
    source: str  # "MT5_LIVE", "YFINANCE_LIVE", atau "CSV_FALLBACK"


class MT5Fetcher:
    """Pengambil data pasar read-only (MT5 / yfinance / CSV fallback)."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._mt5: Any = None
        self._connected: bool = False
        self._mode: str = "CSV_FALLBACK"
        self._timeframe_map: dict[str, int] = {}

        is_windows = platform.system() == "Windows"
        requested_source = (config.data_source or "auto").strip().lower()
        has_yfinance = importlib.util.find_spec("yfinance") is not None

        # Tentukan sumber data aktif sesuai konfigurasi dan ketersediaan pustaka
        if config.force_csv_fallback or requested_source == "csv":
            self._mode = "CSV_FALLBACK"
            logger.info("Mode CSV fallback aktif melalui konfigurasi.")
        elif requested_source == "yfinance":
            if has_yfinance:
                self._mode = "YFINANCE_LIVE"
                logger.info("Mode YFINANCE_LIVE aktif (native lintas OS).")
            else:
                self._mode = "CSV_FALLBACK"
                logger.warning(
                    "Pustaka 'yfinance' tidak ditemukan. Beralih ke mode CSV fallback."
                )
        elif requested_source == "mt5":
            if is_windows and self._load_mt5_module():
                self._mode = "MT5_LIVE"
            else:
                self._mode = "CSV_FALLBACK"
                logger.warning(
                    "Mode MT5 tidak tersedia di OS '%s'. Beralih ke CSV fallback.",
                    platform.system(),
                )
        else:
            # Mode "auto": utamakan MT5 di Windows, lalu yfinance di Linux/non-Windows
            if is_windows and self._load_mt5_module():
                self._mode = "MT5_LIVE"
            elif has_yfinance:
                self._mode = "YFINANCE_LIVE"
                logger.info(
                    "MT5 tidak tersedia di OS '%s'; otomatis memakai YFINANCE_LIVE.",
                    platform.system(),
                )
            else:
                self._mode = "CSV_FALLBACK"
                logger.info(
                    "MT5 dan yfinance tidak tersedia di OS '%s'; memakai CSV fallback.",
                    platform.system(),
                )

    def _load_mt5_module(self) -> bool:
        """Memuat pustaka `MetaTrader5` secara dinamis di Windows."""
        try:
            import MetaTrader5 as mt5  # type: ignore[import-not-found]
        except ImportError:
            logger.warning("Pustaka 'MetaTrader5' tidak ditemukan.")
            return False

        self._mt5 = mt5
        self._timeframe_map = {
            "M1": mt5.TIMEFRAME_M1,
            "M5": mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
            "W1": mt5.TIMEFRAME_W1,
            "MN1": mt5.TIMEFRAME_MN1,
        }
        return True

    @property
    def active_source(self) -> str:
        """Mengembalikan sumber data aktif: MT5_LIVE, YFINANCE_LIVE, atau CSV_FALLBACK."""
        return self._mode

    @property
    def is_csv_fallback(self) -> bool:
        """Mengembalikan True apabila fetcher saat ini memakai sumber CSV lokal."""
        return self._mode == "CSV_FALLBACK"

    def __enter__(self) -> MT5Fetcher:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.disconnect()

    def connect(self, max_retries: int = 3) -> bool:
        """Membuka koneksi read-only ke terminal MT5 dengan koneksi ulang otomatis."""
        if self._mode != "MT5_LIVE" or self._mt5 is None:
            logger.info("Melewati koneksi MT5 live (sumber aktif: %s).", self._mode)
            return False

        if self._connected:
            return True

        init_kwargs: dict[str, Any] = {}
        if self.config.mt5_path:
            init_kwargs["path"] = self.config.mt5_path
        if self.config.mt5_login and self.config.mt5_password and self.config.mt5_server:
            init_kwargs["login"] = self.config.mt5_login
            init_kwargs["password"] = self.config.mt5_password
            init_kwargs["server"] = self.config.mt5_server

        for attempt in range(1, max(1, max_retries) + 1):
            initialized = self._mt5.initialize(**init_kwargs)
            if initialized:
                self._connected = True
                logger.info("Koneksi MT5 read-only berhasil dibuka (percobaan %d).", attempt)
                return True
            err = self._mt5.last_error()
            logger.warning(
                "Gagal menginisialisasi terminal MT5 (percobaan %d/%d): %s",
                attempt,
                max_retries,
                err,
            )
            try:
                self._mt5.shutdown()
            except Exception:  # noqa: BLE001
                pass
            if attempt < max_retries:
                import time as _time
                _time.sleep(1.5 * attempt)

        logger.error("Koneksi MT5 gagal setelah %d percobaan.", max_retries)
        return False

    def ensure_connected(self, probe_pair: str | None = None) -> bool:
        """Memastikan koneksi MT5 tetap hidup; otomatis menyambung ulang jika terputus."""
        if self._mode != "MT5_LIVE" or self._mt5 is None:
            return False
        if not self._connected:
            return self.connect()
        # Uji kesehatan koneksi secara read-only via symbol_info_tick
        if probe_pair:
            tick = self._mt5.symbol_info_tick(probe_pair)
            if tick is not None:
                return True
            logger.warning(
                "Koneksi MT5 tampak terputus saat memeriksa tick %s; mencoba koneksi ulang...",
                probe_pair,
            )
            self.disconnect()
            return self.connect()
        return True

    def disconnect(self) -> None:
        """Menutup koneksi ke terminal MT5 secara rapi."""
        if self._connected and self._mt5 is not None:
            self._mt5.shutdown()
            logger.info("Koneksi MT5 telah ditutup.")
        self._connected = False

    def fetch_ohlcv(
        self,
        pair: str,
        timeframe: str,
        count: int | None = None,
    ) -> SymbolMarketData:
        """Mengambil data candle OHLCV dan harga tick terbaru untuk satu pair/timeframe."""
        norm_pair = pair.strip().upper()
        norm_tf = timeframe.strip().upper()
        candle_count = int(count if count is not None else self.config.candle_count)

        if self._mode == "YFINANCE_LIVE":
            return self._fetch_from_yfinance(norm_pair, norm_tf, candle_count)
        if self._mode == "CSV_FALLBACK" or self._mt5 is None:
            return self.load_from_csv(norm_pair, norm_tf, candle_count)
        return self._fetch_from_mt5(norm_pair, norm_tf, candle_count)

    def _fetch_from_yfinance(
        self,
        pair: str,
        timeframe: str,
        count: int,
    ) -> SymbolMarketData:
        """Mengambil data OHLCV pasar real melalui `yfinance` (native Linux/Windows)."""
        try:
            import yfinance as yf  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Pustaka 'yfinance' belum terpasang. Jalankan: pip install yfinance"
            ) from exc

        tf_spec = _YFINANCE_TIMEFRAME_MAP.get(timeframe)
        if tf_spec is None:
            raise ValueError(f"Timeframe yfinance tidak didukung: {timeframe}")

        interval, period, resample_rule = tf_spec
        ticker_symbol = _resolve_yfinance_symbol(pair)

        logger.info(
            "Mengambil data %s (%s) timeframe %s via yfinance (interval=%s, period=%s)...",
            pair,
            ticker_symbol,
            timeframe,
            interval,
            period,
        )

        raw_df = yf.Ticker(ticker_symbol).history(
            period=period,
            interval=interval,
            auto_adjust=False,
        )

        if raw_df is None or raw_df.empty:
            raise RuntimeError(
                f"Data yfinance kosong untuk {pair} ({ticker_symbol}) timeframe {timeframe}."
            )

        df = raw_df.copy()
        # Ratakan MultiIndex column jika dikembalikan oleh versi yfinance tertentu
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [str(col[0]).strip().lower() for col in df.columns]
        else:
            df.columns = [str(col).strip().lower() for col in df.columns]

        if "volume" in df.columns and "tick_volume" not in df.columns:
            df = df.rename(columns={"volume": "tick_volume"})

        # Pastikan indeks waktu selalu dalam zona UTC sebelum resampling
        if df.index.tz is None:
            df.index = pd.to_datetime(df.index, utc=True)
        else:
            df.index = pd.to_datetime(df.index).tz_convert("UTC")

        for col in ("open", "high", "low", "close"):
            if col not in df.columns:
                raise RuntimeError(
                    f"Kolom wajib '{col}' tidak ditemukan pada respons yfinance {ticker_symbol}."
                )
            df[col] = pd.to_numeric(df[col], errors="coerce")

        if "tick_volume" not in df.columns:
            df["tick_volume"] = 0
        else:
            df["tick_volume"] = pd.to_numeric(df["tick_volume"], errors="coerce").fillna(0)

        df = df.dropna(subset=["open", "high", "low", "close"]).sort_index()

        # Bentuk candle H4 dari data H1 jika dibutuhkan
        if resample_rule is not None:
            df = (
                df.resample(resample_rule, label="left", closed="left")
                .agg(
                    {
                        "open": "first",
                        "high": "max",
                        "low": "min",
                        "close": "last",
                        "tick_volume": "sum",
                    }
                )
                .dropna(subset=["open", "high", "low", "close"])
            )

        df = df.tail(count).reset_index()
        # Pastikan kolom timestamp bernama `time`
        time_col = df.columns[0]
        if time_col != "time":
            df = df.rename(columns={time_col: "time"})
        df["time"] = pd.to_datetime(df["time"], utc=True)

        # Hitung spread nominal (Yahoo Finance tidak menyediakan live bid/ask FX broker)
        point, digits = _infer_point_and_digits(pair)
        spread_points = 18.0 if "XAU" in pair else 12.0
        df["spread"] = spread_points
        df["real_volume"] = 0

        last_close = float(df["close"].iloc[-1])
        half_spread = (spread_points * point) / 2.0
        bid = round(last_close - half_spread, digits)
        ask = round(last_close + half_spread, digits)

        # Simpan hanya kolom standar OHLCV yang rapi
        keep_cols = ["time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
        df = df[keep_cols]

        logger.info(
            "Berhasil mengambil %d candle %s %s dari yfinance (harga terakhir=%s).",
            len(df),
            pair,
            timeframe,
            f"{last_close:.{digits}f}",
        )

        return SymbolMarketData(
            pair=pair,
            timeframe=timeframe,
            ohlcv=df,
            bid=bid,
            ask=ask,
            point=point,
            digits=digits,
            current_spread_points=spread_points,
            source="YFINANCE_LIVE",
        )

    def _fetch_from_mt5(
        self,
        pair: str,
        timeframe: str,
        count: int,
    ) -> SymbolMarketData:
        """Mengambil data langsung dari terminal MT5 secara strictly read-only."""
        if not self.ensure_connected(probe_pair=pair):
            raise RuntimeError(
                f"Tidak dapat terhubung ke MT5 untuk mengambil data {pair} {timeframe}."
            )

        tf_constant = self._timeframe_map.get(timeframe)
        if tf_constant is None:
            raise ValueError(f"Timeframe MT5 tidak didukung: {timeframe}")

        # 1. Baca metadata simbol (read-only)
        info = self._mt5.symbol_info(pair)
        if info is None:
            err = self._mt5.last_error()
            raise RuntimeError(
                f"Simbol '{pair}' tidak ditemukan di Market Watch MT5. Error: {err}"
            )

        # 2. Baca harga tick terbaru (read-only)
        tick = self._mt5.symbol_info_tick(pair)
        if tick is None:
            err = self._mt5.last_error()
            raise RuntimeError(
                f"Gagal membaca tick terbaru untuk '{pair}'. Error: {err}"
            )

        # 3. Ambil candle historis terbaru dari posisi 0 (read-only)
        rates = self._mt5.copy_rates_from_pos(pair, tf_constant, 0, count)
        if rates is None or len(rates) == 0:
            err = self._mt5.last_error()
            raise RuntimeError(
                f"Data historis kosong untuk {pair} {timeframe}. Error: {err}"
            )

        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df = df.sort_values("time").reset_index(drop=True)

        # Pastikan semua kolom opsional tersedia
        for col in OPTIONAL_OHLCV_COLUMNS:
            if col not in df.columns:
                df[col] = 0

        point = float(info.point) if getattr(info, "point", 0) else _infer_point_and_digits(pair)[0]
        digits = int(info.digits) if hasattr(info, "digits") else _infer_point_and_digits(pair)[1]
        bid = float(tick.bid)
        ask = float(tick.ask)

        # Hitung spread aktual dalam satuan points; fallback ke info.spread jika tick anomali
        if point > 0 and ask >= bid:
            spread_points = round((ask - bid) / point, 2)
        else:
            spread_points = float(getattr(info, "spread", 0.0))

        return SymbolMarketData(
            pair=pair,
            timeframe=timeframe,
            ohlcv=df,
            bid=bid,
            ask=ask,
            point=point,
            digits=digits,
            current_spread_points=spread_points,
            source="MT5_LIVE",
        )

    def load_from_csv(
        self,
        pair: str,
        timeframe: str,
        count: int | None = None,
        csv_path: str | Path | None = None,
    ) -> SymbolMarketData:
        """Membaca data OHLCV dari file CSV lokal sebagai fallback offline.

        Lokasi file default: `{csv_fallback_dir}/{PAIR}_{TIMEFRAME}.csv`.
        """
        norm_pair = pair.strip().upper()
        norm_tf = timeframe.strip().upper()
        candle_count = int(count if count is not None else self.config.candle_count)

        target_path = (
            Path(csv_path)
            if csv_path is not None
            else Path(self.config.csv_fallback_dir) / f"{norm_pair}_{norm_tf}.csv"
        )

        if not target_path.exists():
            raise FileNotFoundError(
                f"File CSV fallback tidak ditemukan: {target_path}. "
                f"Pastikan file '{norm_pair}_{norm_tf}.csv' tersedia."
            )

        df = pd.read_csv(target_path)
        df.columns = [str(col).strip().lower() for col in df.columns]

        missing_cols = [col for col in REQUIRED_OHLCV_COLUMNS if col not in df.columns]
        if missing_cols:
            raise ValueError(
                f"File CSV '{target_path}' kekurangan kolom wajib: {missing_cols}"
            )

        # Konversi kolom waktu (dukung epoch detik maupun string ISO timestamp)
        if pd.api.types.is_numeric_dtype(df["time"]):
            df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        else:
            df["time"] = pd.to_datetime(df["time"], utc=True)

        # Konversi kolom harga menjadi numerik
        for col in ("open", "high", "low", "close"):
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["time", "open", "high", "low", "close"])
        df = df.sort_values("time").tail(candle_count).reset_index(drop=True)

        if df.empty:
            raise ValueError(f"File CSV '{target_path}' tidak memiliki baris OHLCV valid.")

        for col in OPTIONAL_OHLCV_COLUMNS:
            if col not in df.columns:
                df[col] = 0
            else:
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

        point, digits = _infer_point_and_digits(norm_pair)
        last_close = float(df["close"].iloc[-1])
        last_spread = float(df["spread"].iloc[-1])

        # Gunakan kolom spread CSV jika positif, selain itu asumsikan spread tipikal
        if last_spread > 0:
            spread_points = round(last_spread, 2)
        else:
            spread_points = 18.0 if "XAU" in norm_pair else 12.0

        half_spread = (spread_points * point) / 2.0
        bid = round(last_close - half_spread, digits)
        ask = round(last_close + half_spread, digits)

        logger.info(
            "Berhasil memuat %d candle %s %s dari CSV fallback: %s",
            len(df),
            norm_pair,
            norm_tf,
            target_path,
        )

        return SymbolMarketData(
            pair=norm_pair,
            timeframe=norm_tf,
            ohlcv=df,
            bid=bid,
            ask=ask,
            point=point,
            digits=digits,
            current_spread_points=spread_points,
            source="CSV_FALLBACK",
        )

    def fetch_all(self) -> dict[tuple[str, str], SymbolMarketData]:
        """Mengambil data untuk seluruh kombinasi pair dan timeframe pada konfigurasi.

        Kesalahan pada satu pair/timeframe dicatat dan tidak menghentikan proses
        pengambilan data simbol lainnya.
        """
        results: dict[tuple[str, str], SymbolMarketData] = {}

        for pair in self.config.pairs:
            for timeframe in self.config.timeframes:
                try:
                    data = self.fetch_ohlcv(pair, timeframe, self.config.candle_count)
                    results[(pair, timeframe)] = data
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "Gagal mengambil data pasar %s %s: %s",
                        pair,
                        timeframe,
                        exc,
                    )

        return results
