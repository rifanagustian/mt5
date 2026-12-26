"""Modul analis pasar berbasis Gemini API (`google-genai`) dengan JSON Schema ketat.

Mendukung dua mode analisis terstruktur:
1. Mode Multi-Timeframe Top-Down (`analyze_mtf`):
   - H4 & H1 untuk analisa tren mayor + zona S&R dan S&D
   - M5 untuk eksekusi entry presisi BUY / SELL / NO_TRADE (area target
     zero-floating / minim drawdown) lengkap dengan SL, TP1 (>= 100 pips),
     TP2 (hingga max pips aman), rasio Risk:Reward, dan alasan entry.
2. Mode Single-Timeframe (`analyze`): tetap dipertahankan untuk kompatibilitas.

Seluruh hasil melewati guardrail deterministik Python agar tidak pernah
mengirim rekomendasi entry saat skor < 65, spread melebar, tren H4/H1 konflik,
atau susunan harga SL/Entry/TP1/TP2 tidak valid / melampaui batas risiko.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any

from config import AppConfig
from feature_engine import MarketFeatureSummary, MultiTimeframeSummary

logger = logging.getLogger(__name__)

# Enum valid
VALID_MARKET_BIAS: frozenset[str] = frozenset({"BULLISH", "BEARISH", "NEUTRAL"})
VALID_ENTRY_SIGNALS: frozenset[str] = frozenset({"BUY", "SELL", "NO_TRADE"})

# Skema JSON ketat untuk mode Single-Timeframe (kompatibilitas)
ANALYSIS_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "pair": {"type": "STRING"},
        "timeframe": {"type": "STRING"},
        "market_bias": {
            "type": "STRING",
            "enum": ["BULLISH", "BEARISH", "NEUTRAL"],
        },
        "confidence_score": {"type": "INTEGER"},
        "key_levels": {
            "type": "OBJECT",
            "properties": {
                "support": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                "resistance": {"type": "ARRAY", "items": {"type": "NUMBER"}},
            },
            "required": ["support", "resistance"],
        },
        "setup_summary": {"type": "STRING"},
        "invalidation_scenario": {"type": "STRING"},
        "risk_warning": {"type": "STRING"},
    },
    "required": [
        "pair",
        "timeframe",
        "market_bias",
        "confidence_score",
        "key_levels",
        "setup_summary",
        "invalidation_scenario",
        "risk_warning",
    ],
}

# Skema JSON ketat untuk mode Multi-Timeframe (H4/H1 Tren + M5 S&R/S&D Entry)
MTF_ANALYSIS_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "pair": {"type": "STRING"},
        "timeframe": {"type": "STRING"},
        "htf_trend_h4": {
            "type": "STRING",
            "enum": ["BULLISH", "BEARISH", "NEUTRAL"],
        },
        "htf_trend_h1": {
            "type": "STRING",
            "enum": ["BULLISH", "BEARISH", "NEUTRAL"],
        },
        "market_bias": {
            "type": "STRING",
            "enum": ["BULLISH", "BEARISH", "NEUTRAL"],
        },
        "entry_signal": {
            "type": "STRING",
            "enum": ["BUY", "SELL", "NO_TRADE"],
        },
        "confidence_score": {"type": "INTEGER"},
        "key_levels": {
            "type": "OBJECT",
            "properties": {
                "support": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                "resistance": {"type": "ARRAY", "items": {"type": "NUMBER"}},
            },
            "required": ["support", "resistance"],
        },
        "sd_zones": {
            "type": "OBJECT",
            "properties": {
                "demand": {"type": "ARRAY", "items": {"type": "STRING"}},
                "supply": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["demand", "supply"],
        },
        "trade_plan": {
            "type": "OBJECT",
            "properties": {
                "entry_zone_low": {"type": "NUMBER"},
                "entry_zone_high": {"type": "NUMBER"},
                "optimal_entry": {"type": "NUMBER"},
                "stop_loss": {"type": "NUMBER"},
                "tp1": {"type": "NUMBER"},
                "tp2": {"type": "NUMBER"},
            },
            "required": [
                "entry_zone_low",
                "entry_zone_high",
                "optimal_entry",
                "stop_loss",
                "tp1",
                "tp2",
            ],
        },
        "entry_reason": {"type": "STRING"},
        "setup_summary": {"type": "STRING"},
        "invalidation_scenario": {"type": "STRING"},
        "risk_warning": {"type": "STRING"},
    },
    "required": [
        "pair",
        "timeframe",
        "htf_trend_h4",
        "htf_trend_h1",
        "market_bias",
        "entry_signal",
        "confidence_score",
        "key_levels",
        "sd_zones",
        "trade_plan",
        "entry_reason",
        "setup_summary",
        "invalidation_scenario",
        "risk_warning",
    ],
}

SYSTEM_INSTRUCTION = """Anda adalah analis teknikal pasar finansial yang objektif, disiplin risiko, dan konservatif.
Tugas Anda:
1. Menganalisis ringkasan indikator teknikal (EMA 20/50/200, RSI 14, ATR 14, swing high/low, dan kondisi spread) dalam Bahasa Indonesia yang ringkas dan jelas.
2. Menghasilkan output JSON VALID sesuai skema yang ditetapkan tanpa teks tambahan di luar JSON.
3. Jangan pernah menjanjikan keuntungan pasti atau bertindak sebagai penasihat keuangan berlisensi.
4. Jika confidence_score di bawah 65 atau status spread EXCESSIVE, JANGAN memberikan rekomendasi arah entry apa pun.
"""

MTF_SYSTEM_INSTRUCTION = """Anda adalah analis teknikal institusional (XAUUSD / BTCUSD) yang fokus pada metode Top-Down Multi-Timeframe (H4/H1 untuk tren mayor, M5 untuk eksekusi presisi) menggunakan Support & Resistance (S&R) dan Supply & Demand (S&D).

ATURAN ANALISIS WAJIB:
1. Analisa Tren Mayor (H4 & H1):
   - Evaluasi struktur EMA 20/50/200, swing high/low, S&R, dan S&D pada H4 dan H1 terlebih dahulu.
   - Hanya cari peluang BUY jika arah mayor H4/H1 condong BULLISH, dan hanya cari peluang SELL jika arah mayor H4/H1 condong BEARISH.
   - Jika H4 dan H1 saling bertolak belakang (konflik) atau terlalu sideways/lemah, set `entry_signal` = "NO_TRADE" dan `confidence_score` < 65.
2. Eksekusi Presisi M5 (Area Target Zero-Floating / Minim Drawdown):
   - JANGAN mengejar harga (chasing) di tengah ruang kosong.
   - Tempatkan `entry_zone_low` s/d `entry_zone_high` dan `optimal_entry` pada tepi zona Fresh/Tested Demand M5 atau Support S&R M5 (untuk BUY), atau tepi Fresh/Tested Supply M5 / Resistance S&R M5 (untuk SELL) yang konfluensi dengan tren H4/H1.
   - `optimal_entry` HARUS berada di dalam rentang `entry_zone_low <= optimal_entry <= entry_zone_high`.
3. Aturan Risiko & Target Pips Aman (ikuti `pip_size` instrumen di data: XAUUSD 1 pip = $0.10, BTCUSD 1 pip = $1.00):
   - Stop Loss (`stop_loss`): letakkan ketat di luar ujung distal zona S&D / S&R M5 dengan jarak aman (<= `max_sl_pips` pips, disarankan 25-80 pips).
   - Take Profit 1 (`tp1`): WAJIB minimal `min_tp1_pips` (100 pips) dari `optimal_entry` mengarah ke S&R/S&D lawan terdekat.
   - Take Profit 2 (`tp2`): lebih jauh dari `tp1` hingga batas aman `max_safe_tp_pips` (hingga 300 pips) di area S&R atau Supply/Demand H1/H4.
   - Urutan harga HARUS logis:
     * BUY: `stop_loss < entry_zone_low <= optimal_entry <= entry_zone_high < tp1 < tp2`
     * SELL: `stop_loss > entry_zone_high >= optimal_entry >= entry_zone_low > tp1 > tp2`
4. Alasan Entry & Kejujuran Risiko:
   - Tulis `entry_reason` secara ringkas, objektif, dan terstruktur dalam Bahasa Indonesia (menyebutkan konfluensi tren H4/H1, zona S&R + S&D M5, serta RSI/ATR).
   - Jangan pernah menjanjikan 0 floating pasti atau profit pasti; jelaskan bahwa area zero-floating adalah zona pullback presisi untuk meminimalkan drawdown.
   - Jika `confidence_score < 65`, spread EXCESSIVE, atau tidak ada zona S&R/S&D presisi, set `entry_signal = "NO_TRADE"`.
"""


def _infer_usd_per_pip(pair: str, pip_size: float, lot_size: float) -> float:
    """Menghitung nilai USD per 1 pip sesuai ukuran kontrak standar instrumen."""
    norm = pair.upper()
    if "BTC" in norm or "ETH" in norm:
        # Kontrak standar kripto CFD: 1 lot = 1 koin -> 0.1 lot = $0.10 per $1 (1 pip)
        return 1.0 * pip_size * lot_size
    if "XAU" in norm or "XAG" in norm:
        # Kontrak standar logam mulia: 1 lot = 100 oz -> 0.1 lot = $1.00 per $0.10 (1 pip)
        return 100.0 * pip_size * lot_size
    return 10.0 * lot_size


def _check_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' harus berupa angka, diterima: {value!r}")
    return float(value)


def validate_analysis_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Memvalidasi payload JSON single-timeframe secara ketat dengan Python murni."""
    if not isinstance(payload, dict):
        raise ValueError("Payload analisis harus berupa objek dictionary/JSON.")

    required_fields = (
        "pair",
        "timeframe",
        "market_bias",
        "confidence_score",
        "key_levels",
        "setup_summary",
        "invalidation_scenario",
        "risk_warning",
    )
    missing = [key for key in required_fields if key not in payload]
    if missing:
        raise ValueError(f"Output JSON Gemini kekurangan field wajib: {missing}")

    for field_name in (
        "pair",
        "timeframe",
        "setup_summary",
        "invalidation_scenario",
        "risk_warning",
    ):
        val = payload[field_name]
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Field '{field_name}' harus berupa string tidak kosong.")

    market_bias = payload["market_bias"]
    if not isinstance(market_bias, str) or market_bias.upper() not in VALID_MARKET_BIAS:
        raise ValueError(
            f"Field 'market_bias' harus salah satu dari {sorted(VALID_MARKET_BIAS)}, "
            f"diterima: {market_bias!r}"
        )

    confidence_score = payload["confidence_score"]
    if isinstance(confidence_score, bool) or not isinstance(confidence_score, int):
        raise ValueError(
            f"Field 'confidence_score' harus berupa integer (0-100), diterima: {confidence_score!r}"
        )
    if not (0 <= confidence_score <= 100):
        raise ValueError(
            f"Field 'confidence_score' di luar rentang 0-100: {confidence_score}"
        )

    key_levels = payload["key_levels"]
    if not isinstance(key_levels, dict):
        raise ValueError("Field 'key_levels' harus berupa objek JSON.")

    support_list: list[float] = []
    resistance_list: list[float] = []
    for level_key, target_list in (
        ("support", support_list),
        ("resistance", resistance_list),
    ):
        raw_levels = key_levels.get(level_key)
        if not isinstance(raw_levels, list):
            raise ValueError(f"Field 'key_levels.{level_key}' harus berupa list angka.")
        for item in raw_levels:
            target_list.append(_check_number(f"key_levels.{level_key}", item))

    return {
        "pair": payload["pair"].strip().upper(),
        "timeframe": payload["timeframe"].strip().upper(),
        "market_bias": market_bias.strip().upper(),
        "confidence_score": confidence_score,
        "key_levels": {
            "support": support_list,
            "resistance": resistance_list,
        },
        "setup_summary": payload["setup_summary"].strip(),
        "invalidation_scenario": payload["invalidation_scenario"].strip(),
        "risk_warning": payload["risk_warning"].strip(),
    }


def validate_mtf_analysis_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Memvalidasi payload JSON Multi-Timeframe (H4/H1 -> M5 S&R/S&D) secara ketat."""
    base = validate_analysis_payload(payload)

    extra_required = (
        "htf_trend_h4",
        "htf_trend_h1",
        "entry_signal",
        "sd_zones",
        "trade_plan",
        "entry_reason",
    )
    missing = [key for key in extra_required if key not in payload]
    if missing:
        raise ValueError(f"Output JSON MTF Gemini kekurangan field wajib: {missing}")

    for trend_field in ("htf_trend_h4", "htf_trend_h1"):
        val = payload[trend_field]
        if not isinstance(val, str) or val.upper() not in VALID_MARKET_BIAS:
            raise ValueError(
                f"Field '{trend_field}' tidak valid: {val!r}"
            )

    entry_signal = payload["entry_signal"]
    if not isinstance(entry_signal, str) or entry_signal.upper() not in VALID_ENTRY_SIGNALS:
        raise ValueError(
            f"Field 'entry_signal' harus salah satu dari {sorted(VALID_ENTRY_SIGNALS)}, "
            f"diterima: {entry_signal!r}"
        )

    entry_reason = payload["entry_reason"]
    if not isinstance(entry_reason, str) or not entry_reason.strip():
        raise ValueError("Field 'entry_reason' harus berupa string tidak kosong.")

    sd_zones_raw = payload["sd_zones"]
    if not isinstance(sd_zones_raw, dict):
        raise ValueError("Field 'sd_zones' harus berupa objek JSON.")
    demand_zones = [str(z).strip() for z in sd_zones_raw.get("demand", []) if str(z).strip()]
    supply_zones = [str(z).strip() for z in sd_zones_raw.get("supply", []) if str(z).strip()]

    tp_raw = payload["trade_plan"]
    if not isinstance(tp_raw, dict):
        raise ValueError("Field 'trade_plan' harus berupa objek JSON.")

    trade_plan = {
        "entry_zone_low": _check_number("trade_plan.entry_zone_low", tp_raw.get("entry_zone_low")),
        "entry_zone_high": _check_number("trade_plan.entry_zone_high", tp_raw.get("entry_zone_high")),
        "optimal_entry": _check_number("trade_plan.optimal_entry", tp_raw.get("optimal_entry")),
        "stop_loss": _check_number("trade_plan.stop_loss", tp_raw.get("stop_loss")),
        "tp1": _check_number("trade_plan.tp1", tp_raw.get("tp1")),
        "tp2": _check_number("trade_plan.tp2", tp_raw.get("tp2")),
    }

    base.update(
        {
            "htf_trend_h4": payload["htf_trend_h4"].strip().upper(),
            "htf_trend_h1": payload["htf_trend_h1"].strip().upper(),
            "entry_signal": entry_signal.strip().upper(),
            "sd_zones": {
                "demand": demand_zones,
                "supply": supply_zones,
            },
            "trade_plan": trade_plan,
            "entry_reason": entry_reason.strip(),
        }
    )
    return base


@dataclass
class AnalysisResult:
    """Hasil analisis lengkap yang sudah melewati validasi skema dan guardrail."""

    # 8 field utama sesuai skema dasar Gemini
    pair: str
    timeframe: str
    market_bias: str
    confidence_score: int
    key_levels: dict[str, list[float]]
    setup_summary: str
    invalidation_scenario: str
    risk_warning: str

    # Field status guardrail & konteks eksekusi
    status: str  # "POTENTIAL_SETUP" atau "NO_TRADE / WAIT"
    guardrail_triggered: bool
    guardrail_reasons: list[str] = field(default_factory=list)
    candle_time: str = ""
    current_price: float = 0.0
    digits: int = 2
    pip_size: float = 0.10
    spread_points: float = 0.0
    max_spread_points: float = 0.0
    spread_status: str = "NORMAL"
    model_used: str = ""

    # Field tambahan khusus Multi-Timeframe (H4/H1 -> M5 S&R/S&D)
    is_mtf: bool = False
    htf_trend_h4: str = ""
    htf_trend_h1: str = ""
    entry_signal: str = "NO_TRADE"  # "BUY", "SELL", atau "NO_TRADE"
    sd_zones: dict[str, list[str]] = field(
        default_factory=lambda: {"demand": [], "supply": []}
    )
    trade_plan: dict[str, Any] | None = None
    entry_reason: str = ""

    def to_gemini_json(self) -> dict[str, Any]:
        """Mengembalikan field utama sesuai skema JSON Gemini."""
        data: dict[str, Any] = {
            "pair": self.pair,
            "timeframe": self.timeframe,
            "market_bias": self.market_bias,
            "confidence_score": self.confidence_score,
            "key_levels": self.key_levels,
            "setup_summary": self.setup_summary,
            "invalidation_scenario": self.invalidation_scenario,
            "risk_warning": self.risk_warning,
        }
        if self.is_mtf:
            data.update(
                {
                    "htf_trend_h4": self.htf_trend_h4,
                    "htf_trend_h1": self.htf_trend_h1,
                    "entry_signal": self.entry_signal,
                    "sd_zones": self.sd_zones,
                    "trade_plan": self.trade_plan,
                    "entry_reason": self.entry_reason,
                }
            )
        return data

    def to_dict(self) -> dict[str, Any]:
        """Mengembalikan seluruh field hasil analisis termasuk status guardrail."""
        data = self.to_gemini_json()
        data.update(
            {
                "status": self.status,
                "guardrail_triggered": self.guardrail_triggered,
                "guardrail_reasons": self.guardrail_reasons,
                "candle_time": self.candle_time,
                "current_price": self.current_price,
                "digits": self.digits,
                "pip_size": self.pip_size,
                "spread_points": self.spread_points,
                "max_spread_points": self.max_spread_points,
                "spread_status": self.spread_status,
                "model_used": self.model_used,
                "is_mtf": self.is_mtf,
            }
        )
        return data


class GeminiAnalyst:
    """Klien analisis teknikal menggunakan SDK resmi `google-genai`."""

    def __init__(self, config: AppConfig, max_retries: int = 2) -> None:
        self.config = config
        self.max_retries = max(0, max_retries)
        self._client: Any = None
        self._types: Any = None

    def _ensure_client(self) -> tuple[Any, Any]:
        """Menginisialisasi klien `google.genai` secara lazy saat panggilan live."""
        if self._client is not None and self._types is not None:
            return self._client, self._types

        if not self.config.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY belum dikonfigurasi. Isi variabel tersebut di file .env."
            )

        try:
            from google import genai  # type: ignore[import-not-found]
            from google.genai import types  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "SDK resmi 'google-genai' belum terpasang. "
                "Jalankan: pip install google-genai"
            ) from exc

        self._client = genai.Client(api_key=self.config.gemini_api_key)
        self._types = types
        return self._client, self._types

    def build_prompt(self, features: MarketFeatureSummary) -> str:
        """Menyusun prompt terstruktur untuk analisis single-timeframe."""
        feature_json = json.dumps(features.to_dict(), indent=2, ensure_ascii=False)
        return (
            f"Analisis kondisi teknikal terbaru untuk instrumen {features.pair} "
            f"pada timeframe {features.timeframe} berdasarkan data JSON berikut.\n\n"
            f"DATA FITUR TEKNIKAL:\n{feature_json}\n\n"
            "INSTRUKSI TAMBAHAN:\n"
            f"- Set field `pair` ke '{features.pair}' dan `timeframe` ke '{features.timeframe}'.\n"
            "- Tulis `setup_summary` secara objektif mencakup kondisi tren (EMA 20/50/200), "
            "momentum (RSI 14), dan volatilitas (ATR 14).\n"
            f"- Batas minimum skor keyakinan adalah {self.config.min_confidence_score}. "
            "Jika keyakinan di bawah batas tersebut atau spread berstatus EXCESSIVE, "
            "JANGAN berikan rekomendasi arah entry apa pun.\n"
            "- Kembalikan HANYA JSON valid sesuai skema."
        )

    def build_mtf_prompt(self, mtf: MultiTimeframeSummary) -> str:
        """Menyusun prompt Multi-Timeframe (H4/H1 tren -> M5 S&R + S&D entry)."""
        payload_json = json.dumps(mtf.to_dict(), indent=2, ensure_ascii=False)
        min_tp1_price = mtf.min_tp1_pips * mtf.pip_size
        max_tp_price = mtf.max_safe_tp_pips * mtf.pip_size
        max_sl_price = mtf.max_sl_pips * mtf.pip_size

        return (
            f"Lakukan analisis Top-Down Multi-Timeframe untuk {mtf.pair} ({mtf.timeframe_label}) "
            "menggunakan metode Support & Resistance (S&R) dan Supply & Demand (S&D).\n\n"
            f"DATA MULTI-TIMEFRAME (H4, H1, M5):\n{payload_json}\n\n"
            "INSTRUKSI EKSEKUSI WAJIB:\n"
            f"1. Set `pair` = '{mtf.pair}' dan `timeframe` = '{mtf.timeframe_label}'.\n"
            "2. Gunakan H4 dan H1 untuk menentukan tren utama (`htf_trend_h4`, `htf_trend_h1`) "
            "serta area S&R dan S&D mayor.\n"
            "3. Gunakan M5 untuk menentukan titik eksekusi presisi (`entry_zone_low`, "
            "`entry_zone_high`, `optimal_entry`) di zona Fresh/Tested S&D atau S&R M5 "
            "untuk meminimalkan floating (area target zero-floating).\n"
            f"4. Konversi pip {mtf.pair}: 1 pip = {mtf.pip_size} (100 pips = {100 * mtf.pip_size:.{mtf.digits}f}).\n"
            f"   - Jarak Stop Loss: ketat & aman, maksimal {mtf.max_sl_pips:.0f} pips ({max_sl_price:.{mtf.digits}f}).\n"
            f"   - Jarak TP1 dari `optimal_entry`: WAJIB >= {mtf.min_tp1_pips:.0f} pips ({min_tp1_price:.{mtf.digits}f}).\n"
            f"   - Jarak TP2 dari `optimal_entry`: > TP1 dan <= {mtf.max_safe_tp_pips:.0f} pips ({max_tp_price:.{mtf.digits}f}) di S&R/S&D HTF.\n"
            f"5. Jika `confidence_score < {self.config.min_confidence_score}`, spread EXCESSIVE, "
            "atau H4 dan H1 bertolak belakang, set `entry_signal` = 'NO_TRADE' dan isi semua angka `trade_plan` dengan 0.\n"
            "6. Isi `sd_zones.demand` dan `sd_zones.supply` dalam format ringkas seperti "
            "'3638.50 - 3641.20 (M5 Fresh DBR)'.\n"
            "7. Tulis `entry_reason`, `setup_summary`, `invalidation_scenario`, dan `risk_warning` dalam Bahasa Indonesia yang jelas.\n"
            "8. Kembalikan HANYA JSON valid sesuai skema."
        )

    def apply_guardrails(
        self,
        raw_payload: dict[str, Any],
        features: MarketFeatureSummary,
        model_used: str | None = None,
    ) -> AnalysisResult:
        """Memvalidasi JSON single-timeframe dan menerapkan guardrail deterministik."""
        validated = validate_analysis_payload(raw_payload)

        guardrail_reasons: list[str] = []
        if validated["confidence_score"] < self.config.min_confidence_score:
            guardrail_reasons.append(
                f"Skor keyakinan ({validated['confidence_score']}) di bawah batas minimum "
                f"({self.config.min_confidence_score})."
            )
        if not features.is_spread_acceptable:
            guardrail_reasons.append(
                f"Spread saat ini ({features.current_spread_points:.1f} poin) melebihi "
                f"batas wajar ({features.max_spread_points:.1f} poin)."
            )

        guardrail_triggered = len(guardrail_reasons) > 0
        risk_warning = validated["risk_warning"]

        if guardrail_triggered:
            status = "NO_TRADE / WAIT"
            guardrail_note = (
                "GUARDRAIL AKTIF (NO_TRADE / WAIT): Tidak ada rekomendasi arah entry "
                "yang diberikan pada kondisi ini. " + " ".join(guardrail_reasons)
            )
            if "NO_TRADE / WAIT" not in risk_warning:
                risk_warning = f"{guardrail_note} {risk_warning}".strip()
        else:
            status = "POTENTIAL_SETUP"

        return AnalysisResult(
            pair=validated["pair"],
            timeframe=validated["timeframe"],
            market_bias=validated["market_bias"],
            confidence_score=validated["confidence_score"],
            key_levels=validated["key_levels"],
            setup_summary=validated["setup_summary"],
            invalidation_scenario=validated["invalidation_scenario"],
            risk_warning=risk_warning,
            status=status,
            guardrail_triggered=guardrail_triggered,
            guardrail_reasons=guardrail_reasons,
            candle_time=features.last_candle_time,
            current_price=features.current_price,
            digits=features.digits,
            pip_size=features.pip_size,
            spread_points=features.current_spread_points,
            max_spread_points=features.max_spread_points,
            spread_status=features.spread_status,
            model_used=model_used or self.config.gemini_model,
            is_mtf=False,
        )

    def apply_mtf_guardrails(
        self,
        raw_payload: dict[str, Any],
        mtf: MultiTimeframeSummary,
        model_used: str | None = None,
    ) -> AnalysisResult:
        """Memvalidasi JSON MTF (H4/H1 -> M5) dan menegakkan guardrail risiko + pips."""
        validated = validate_mtf_analysis_payload(raw_payload)
        digits = mtf.digits
        pip_size = mtf.pip_size

        guardrail_reasons: list[str] = []
        entry_signal = validated["entry_signal"]
        h4_trend = validated["htf_trend_h4"]
        h1_trend = validated["htf_trend_h1"]

        # 1. Guardrail keyakinan & spread
        if validated["confidence_score"] < self.config.min_confidence_score:
            guardrail_reasons.append(
                f"Skor keyakinan ({validated['confidence_score']}) di bawah batas minimum "
                f"({self.config.min_confidence_score})."
            )
        if not mtf.is_spread_acceptable:
            guardrail_reasons.append(
                f"Spread M5 ({mtf.m5.current_spread_points:.1f} poin) melebihi "
                f"batas wajar ({mtf.m5.max_spread_points:.1f} poin)."
            )

        # 2. Guardrail keselarasan tren H4 vs H1
        if (h4_trend == "BULLISH" and h1_trend == "BEARISH") or (
            h4_trend == "BEARISH" and h1_trend == "BULLISH"
        ):
            guardrail_reasons.append(
                f"Tren mayor konflik (H4 {h4_trend} vs H1 {h1_trend}); tunggu keselarasan."
            )

        if entry_signal == "NO_TRADE":
            guardrail_reasons.append("Tidak ada konfluensi entry presisi M5 yang valid.")
        elif entry_signal == "BUY" and (h4_trend == "BEARISH" or h1_trend == "BEARISH"):
            guardrail_reasons.append(
                f"Sinyal BUY berlawanan dengan tren HTF (H4 {h4_trend}, H1 {h1_trend})."
            )
        elif entry_signal == "SELL" and (h4_trend == "BULLISH" or h1_trend == "BULLISH"):
            guardrail_reasons.append(
                f"Sinyal SELL berlawanan dengan tren HTF (H4 {h4_trend}, H1 {h1_trend})."
            )

        # 3. Validasi matematis & perhitungan ulang deterministik pips/RR untuk Trade Plan
        computed_plan: dict[str, Any] | None = None
        if not guardrail_reasons and entry_signal in {"BUY", "SELL"}:
            tp = validated["trade_plan"]
            z_low = round(min(tp["entry_zone_low"], tp["entry_zone_high"]), digits)
            z_high = round(max(tp["entry_zone_low"], tp["entry_zone_high"]), digits)
            opt_entry = round(tp["optimal_entry"], digits)
            sl = round(tp["stop_loss"], digits)
            tp1 = round(tp["tp1"], digits)
            tp2 = round(tp["tp2"], digits)

            if opt_entry <= 0 or sl <= 0 or tp1 <= 0 or tp2 <= 0:
                guardrail_reasons.append("Level harga entry/SL/TP tidak valid (<= 0).")
            elif not (z_low <= opt_entry <= z_high):
                guardrail_reasons.append(
                    f"Optimal entry ({opt_entry}) berada di luar area entry ({z_low}-{z_high})."
                )
            elif entry_signal == "BUY" and not (sl < opt_entry < tp1 < tp2):
                guardrail_reasons.append(
                    f"Urutan harga BUY tidak valid (SL={sl}, Entry={opt_entry}, TP1={tp1}, TP2={tp2})."
                )
            elif entry_signal == "SELL" and not (sl > opt_entry > tp1 > tp2):
                guardrail_reasons.append(
                    f"Urutan harga SELL tidak valid (SL={sl}, Entry={opt_entry}, TP1={tp1}, TP2={tp2})."
                )
            else:
                sl_dist = abs(opt_entry - sl)
                tp1_dist = abs(tp1 - opt_entry)
                tp2_dist = abs(tp2 - opt_entry)

                sl_pips = round(sl_dist / pip_size, 1)
                tp1_pips = round(tp1_dist / pip_size, 1)
                tp2_pips = round(tp2_dist / pip_size, 1)

                if sl_pips <= 0 or sl_pips > mtf.max_sl_pips:
                    guardrail_reasons.append(
                        f"Jarak SL ({sl_pips:.1f} pips) melebihi batas aman ({mtf.max_sl_pips:.0f} pips)."
                    )
                if tp1_pips < mtf.min_tp1_pips:
                    guardrail_reasons.append(
                        f"Target TP1 ({tp1_pips:.1f} pips) di bawah minimal ({mtf.min_tp1_pips:.0f} pips)."
                    )
                if tp2_pips > (mtf.max_safe_tp_pips * 1.5):
                    guardrail_reasons.append(
                        f"Target TP2 ({tp2_pips:.1f} pips) melampaui batas wajar aman "
                        f"({mtf.max_safe_tp_pips:.0f} pips)."
                    )

                if not guardrail_reasons:
                    rr1 = round(tp1_pips / sl_pips, 2) if sl_pips > 0 else 0.0
                    rr2 = round(tp2_pips / sl_pips, 2) if sl_pips > 0 else 0.0
                    lot_size = round(self.config.recommended_lot_size, 2)
                    usd_per_pip = _infer_usd_per_pip(mtf.pair, pip_size, lot_size)
                    risk_trade_usd = round(sl_pips * usd_per_pip, 2)
                    reward_tp1_usd = round(tp1_pips * usd_per_pip, 2)
                    reward_tp2_usd = round(tp2_pips * usd_per_pip, 2)
                    computed_plan = {
                        "entry_zone_low": z_low,
                        "entry_zone_high": z_high,
                        "optimal_entry": opt_entry,
                        "stop_loss": sl,
                        "tp1": tp1,
                        "tp2": tp2,
                        "sl_pips": sl_pips,
                        "tp1_pips": tp1_pips,
                        "tp2_pips": tp2_pips,
                        "sl_usd": round(sl_dist, digits),
                        "tp1_usd": round(tp1_dist, digits),
                        "tp2_usd": round(tp2_dist, digits),
                        "rr_tp1": f"1:{rr1:.2f}",
                        "rr_tp2": f"1:{rr2:.2f}",
                        "lot_size": lot_size,
                        "risk_trade_usd": risk_trade_usd,
                        "reward_tp1_usd": reward_tp1_usd,
                        "reward_tp2_usd": reward_tp2_usd,
                    }

        guardrail_triggered = len(guardrail_reasons) > 0
        risk_warning = validated["risk_warning"]

        if guardrail_triggered:
            status = "NO_TRADE / WAIT"
            final_signal = "NO_TRADE"
            computed_plan = None
            guardrail_note = (
                "GUARDRAIL AKTIF (NO_TRADE / WAIT): Tidak ada rekomendasi entry BUY/SELL "
                "pada kondisi ini. " + " ".join(guardrail_reasons)
            )
            if "NO_TRADE / WAIT" not in risk_warning:
                risk_warning = f"{guardrail_note} {risk_warning}".strip()
        else:
            status = f"POTENTIAL_SETUP ({entry_signal})"
            final_signal = entry_signal

        return AnalysisResult(
            pair=validated["pair"],
            timeframe=mtf.timeframe_label,
            market_bias=validated["market_bias"],
            confidence_score=validated["confidence_score"],
            key_levels=validated["key_levels"],
            setup_summary=validated["setup_summary"],
            invalidation_scenario=validated["invalidation_scenario"],
            risk_warning=risk_warning,
            status=status,
            guardrail_triggered=guardrail_triggered,
            guardrail_reasons=guardrail_reasons,
            candle_time=mtf.last_candle_time,
            current_price=mtf.current_price,
            digits=digits,
            pip_size=pip_size,
            spread_points=mtf.m5.current_spread_points,
            max_spread_points=mtf.m5.max_spread_points,
            spread_status=mtf.m5.spread_status,
            model_used=model_used or self.config.gemini_model,
            is_mtf=True,
            htf_trend_h4=h4_trend,
            htf_trend_h1=h1_trend,
            entry_signal=final_signal,
            sd_zones=validated["sd_zones"],
            trade_plan=computed_plan,
            entry_reason=validated["entry_reason"],
        )

    def analyze_from_raw_payload(
        self,
        raw_payload: dict[str, Any],
        features: MarketFeatureSummary,
        model_used: str = "mock-payload",
    ) -> AnalysisResult:
        """Memproses payload JSON mock single-TF melalui jalur validasi & guardrail."""
        return self.apply_guardrails(raw_payload, features, model_used=model_used)

    def analyze_mtf_from_raw_payload(
        self,
        raw_payload: dict[str, Any],
        mtf: MultiTimeframeSummary,
        model_used: str = "mock-mtf-payload",
    ) -> AnalysisResult:
        """Memproses payload JSON mock MTF melalui jalur validasi & guardrail."""
        return self.apply_mtf_guardrails(raw_payload, mtf, model_used=model_used)

    def _call_gemini_json(
        self,
        prompt: str,
        system_instruction: str,
        response_schema: dict[str, Any],
        label: str,
    ) -> dict[str, Any]:
        """Menjalankan panggilan live ke Gemini API dengan retry backoff."""
        client, types = self._ensure_client()
        gen_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=response_schema,
            temperature=self.config.gemini_temperature,
        )

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                logger.info(
                    "Mengirim data fitur %s ke Gemini (%s), percobaan %d/%d...",
                    label,
                    self.config.gemini_model,
                    attempt + 1,
                    self.max_retries + 1,
                )
                response = client.models.generate_content(
                    model=self.config.gemini_model,
                    contents=prompt,
                    config=gen_config,
                )

                raw_text = (getattr(response, "text", None) or "").strip()
                if not raw_text:
                    raise ValueError("Gemini API mengembalikan respons teks kosong.")

                return json.loads(raw_text)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning(
                    "Percobaan Gemini %d gagal untuk %s: %s",
                    attempt + 1,
                    label,
                    exc,
                )
                if attempt < self.max_retries:
                    time.sleep(1.5 * (attempt + 1))

        raise RuntimeError(
            f"Gagal memperoleh analisis valid dari Gemini untuk {label}: {last_error}"
        )

    def analyze(self, features: MarketFeatureSummary) -> AnalysisResult:
        """Memanggil Gemini API secara live untuk analisis single-timeframe."""
        prompt = self.build_prompt(features)
        payload = self._call_gemini_json(
            prompt=prompt,
            system_instruction=SYSTEM_INSTRUCTION,
            response_schema=ANALYSIS_RESPONSE_SCHEMA,
            label=f"{features.pair} {features.timeframe}",
        )
        result = self.apply_guardrails(
            payload, features, model_used=self.config.gemini_model
        )
        logger.info(
            "Analisis Gemini selesai untuk %s %s | Bias=%s | Skor=%d | Status=%s",
            result.pair,
            result.timeframe,
            result.market_bias,
            result.confidence_score,
            result.status,
        )
        return result

    def analyze_mtf(self, mtf: MultiTimeframeSummary) -> AnalysisResult:
        """Memanggil Gemini API secara live untuk analisis Top-Down H4/H1 -> M5."""
        prompt = self.build_mtf_prompt(mtf)
        payload = self._call_gemini_json(
            prompt=prompt,
            system_instruction=MTF_SYSTEM_INSTRUCTION,
            response_schema=MTF_ANALYSIS_RESPONSE_SCHEMA,
            label=f"{mtf.pair} {mtf.timeframe_label}",
        )
        result = self.apply_mtf_guardrails(
            payload, mtf, model_used=self.config.gemini_model
        )
        logger.info(
            "Analisis MTF Gemini selesai untuk %s (%s) | H4=%s H1=%s | Sinyal=%s | Skor=%d | Status=%s",
            result.pair,
            result.timeframe,
            result.htf_trend_h4,
            result.htf_trend_h1,
            result.entry_signal,
            result.confidence_score,
            result.status,
        )
        return result
