"""Script pengujian end-to-end `mt5-gemini-telegram-analyst` (MTF H4/H1 -> M5 S&R/S&D).

Secara default berjalan 100% OFFLINE untuk memverifikasi:
1. Audit statis mode READ-ONLY ketat pada `mt5_fetcher.py`
2. Pembacaan CSV fallback 200 candle untuk XAUUSD H4, H1, dan M5
3. Perhitungan indikator + clustering S&R + deteksi S&D + `MultiTimeframeSummary`
4. Validasi skema JSON MTF + 4 skenario guardrail:
   - Setup BUY valid (TP1 >= 100 pips, TP2 <= 250 pips, SL <= 80 pips) -> POTENTIAL_SETUP
   - Skor < 65 -> NO_TRADE / WAIT
   - Spread M5 > batas wajar -> NO_TRADE / WAIT
   - TP1 < 100 pips atau urutan SL/Entry/TP terbalik -> NO_TRADE / WAIT
5. Format HTML Telegram MTF (Area Entry Zero-Floating, SL, TP1, TP2, RR, S&R, S&D,
   Alasan Entry), HTML escaping, anti-spam pra-LLM, & broadcast multi-Chat ID

Untuk menguji integrasi live dengan data dummy:
    python test_pipeline.py --live-gemini
    python test_pipeline.py --live-telegram
    python test_pipeline.py --live
"""

from __future__ import annotations

import argparse
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import requests

from config import AppConfig, load_config
from feature_engine import FeatureEngine, infer_pip_size
from gemini_analyst import GeminiAnalyst, validate_mtf_analysis_payload
from mt5_fetcher import MT5Fetcher
from telegram_bot_controller import TelegramCommandListener
from telegram_notifier import TELEGRAM_MAX_MESSAGE_LENGTH, TelegramNotifier


def generate_dummy_ohlcv(
    pair: str,
    timeframe: str,
    count: int = 220,
    seed: int = 42,
    spread_points: float = 20.0,
) -> pd.DataFrame:
    """Membuat data OHLCV dummy realistis dengan base + impuls untuk S&R dan S&D."""
    rng = np.random.default_rng(seed)

    tf = timeframe.upper()
    if tf == "H4":
        freq, vol, drift = "4h", 6.5, 0.45
    elif tf == "H1":
        freq, vol, drift = "1h", 3.5, 0.25
    else:
        freq, vol, drift = "5min", 1.4, 0.08

    start_price = 3600.0
    digits = 2

    end_time = pd.Timestamp("2026-12-25 12:00:00", tz="UTC")
    timestamps = pd.date_range(end=end_time, periods=count, freq=freq)

    t = np.linspace(0, 8 * np.pi, count)
    wave = np.sin(t) * vol * 2.2
    noise = rng.normal(0.0, vol, count)
    closes = start_price + np.cumsum(drift + noise * 0.45) + wave

    # Sisipkan beberapa pola base + impulse agar S&D zones pasti terdeteksi
    for impulse_idx in (120, 165, 195):
        if impulse_idx + 2 < count:
            closes[impulse_idx] = closes[impulse_idx - 1] + vol * 0.15
            closes[impulse_idx + 1] = closes[impulse_idx] + vol * 2.4
            closes[impulse_idx + 2 :] += vol * 2.2

    opens = np.roll(closes, 1)
    opens[0] = start_price

    body_high = np.maximum(opens, closes)
    body_low = np.minimum(opens, closes)
    upper_wick = rng.uniform(0.15, 0.75, count) * vol
    lower_wick = rng.uniform(0.15, 0.75, count) * vol

    highs = body_high + upper_wick
    lows = body_low - lower_wick
    volumes = rng.integers(800, 3500, size=count)

    return pd.DataFrame(
        {
            "time": timestamps.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": np.round(opens, digits),
            "high": np.round(highs, digits),
            "low": np.round(lows, digits),
            "close": np.round(closes, digits),
            "tick_volume": volumes,
            "spread": np.full(count, spread_points),
            "real_volume": np.zeros(count, dtype=int),
        }
    )


def verify_read_only_safety() -> None:
    """Audit statis untuk memastikan tidak ada fungsi eksekusi order di `mt5_fetcher.py`."""
    fetcher_path = Path(__file__).resolve().parent / "mt5_fetcher.py"
    source = fetcher_path.read_text(encoding="utf-8")
    forbidden_tokens = ("order_send", "order_check", "positions_close")
    for token in forbidden_tokens:
        assert token not in source, (
            f"Pelanggaran keamanan! Token terlarang '{token}' ditemukan di {fetcher_path.name}"
        )


def _diagnose_telegram_bot(bot_token: str) -> dict[str, object]:
    """Mengambil info username bot (`getMe`) & chat terbaru (`getUpdates`) tanpa mencetak token."""
    diag: dict[str, object] = {"bot_username": None, "recent_chats": [], "error": None}
    if not bot_token:
        diag["error"] = "TELEGRAM_BOT_TOKEN kosong."
        return diag

    base_url = f"https://api.telegram.org/bot{bot_token}"
    try:
        me_resp = requests.get(f"{base_url}/getMe", timeout=10)
        me_json = me_resp.json()
        if me_resp.ok and me_json.get("ok"):
            diag["bot_username"] = me_json.get("result", {}).get("username")
    except Exception as exc:  # noqa: BLE001
        diag["error"] = str(exc).replace(bot_token, "***")

    try:
        upd_resp = requests.get(f"{base_url}/getUpdates", timeout=10)
        upd_json = upd_resp.json()
        if upd_resp.ok and upd_json.get("ok"):
            seen: dict[str, str] = {}
            for item in upd_json.get("result", []):
                msg = (
                    item.get("message")
                    or item.get("edited_message")
                    or item.get("channel_post")
                    or (item.get("my_chat_member") or {})
                )
                chat = msg.get("chat") if isinstance(msg, dict) else None
                if not isinstance(chat, dict) or "id" not in chat:
                    continue
                cid = str(chat["id"])
                label_parts = [
                    str(chat.get("first_name", "")).strip(),
                    str(chat.get("last_name", "")).strip(),
                ]
                name = " ".join(p for p in label_parts if p) or str(chat.get("title", "")).strip()
                username = str(chat.get("username", "")).strip()
                desc = name or "-"
                if username:
                    desc = f"{desc} (@{username})"
                seen[cid] = desc
            diag["recent_chats"] = list(seen.items())
    except Exception as exc:  # noqa: BLE001
        if not diag["error"]:
            diag["error"] = str(exc).replace(bot_token, "***")

    return diag


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pengujian pipeline MTF XAUUSD (H4/H1 -> M5 S&R+S&D)."
    )
    parser.add_argument(
        "--live-gemini",
        action="store_true",
        help="Uji pemanggilan Gemini API live menggunakan data dummy MTF.",
    )
    parser.add_argument(
        "--live-telegram",
        action="store_true",
        help="Uji pengiriman pesan Telegram live menggunakan hasil analisis MTF.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Uji alur live penuh: Data Dummy MTF -> Gemini API -> Telegram Bot.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    run_live_gemini = args.live or args.live_gemini
    run_live_telegram = args.live or args.live_telegram

    print("=" * 72)
    print("PENGUJIAN PIPELINE MTF (H4/H1 -> M5 S&R + S&D) — XAUUSD")
    print("=" * 72)

    # 1. Audit keamanan read-only
    verify_read_only_safety()
    print("[PASS] 1. Audit READ-ONLY mt5_fetcher.py bersih (bebas eksekusi order).")

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        csv_dir = tmp_path / "data"
        csv_dir.mkdir(parents=True, exist_ok=True)
        state_file = tmp_path / "sent_signals_state.json"

        # 2. Buat dataset dummy H4, H1, dan M5 (spread normal & spread lebar)
        generate_dummy_ohlcv("XAUUSD", "H4", count=220, seed=11, spread_points=22.0).to_csv(
            csv_dir / "XAUUSD_H4.csv", index=False
        )
        generate_dummy_ohlcv("XAUUSD", "H1", count=220, seed=17, spread_points=20.0).to_csv(
            csv_dir / "XAUUSD_H1.csv", index=False
        )
        generate_dummy_ohlcv("XAUUSD", "M5", count=220, seed=23, spread_points=18.0).to_csv(
            csv_dir / "XAUUSD_M5.csv", index=False
        )

        config = AppConfig(
            pairs=["XAUUSD"],
            timeframes=["H4", "H1", "M5"],
            trend_timeframes=["H4", "H1"],
            entry_timeframe="M5",
            candle_count=200,
            min_confidence_score=65,
            min_tp1_pips=100.0,
            max_safe_tp_pips=250.0,
            max_sl_pips=80.0,
            max_spread_points_map={"XAUUSD": 50.0},
            cooldown_minutes=15,
            cooldown_state_file=str(state_file),
            csv_fallback_dir=str(csv_dir),
            force_csv_fallback=True,
        )
        config.validate(require_live_credentials=False)

        # 3. Uji MT5Fetcher CSV fallback (H4, H1, M5)
        fetcher = MT5Fetcher(config)
        h4_data = fetcher.fetch_ohlcv("XAUUSD", "H4")
        h1_data = fetcher.fetch_ohlcv("XAUUSD", "H1")
        m5_data = fetcher.fetch_ohlcv("XAUUSD", "M5")

        assert len(h4_data.ohlcv) == 200
        assert len(h1_data.ohlcv) == 200
        assert len(m5_data.ohlcv) == 200
        print("[PASS] 2. MT5Fetcher CSV fallback OK (XAUUSD H4, H1, M5 masing-masing 200 candle).")

        # 4. Uji FeatureEngine: S&R, S&D, dan MultiTimeframeSummary
        engine = FeatureEngine()
        max_sp = config.get_max_spread_points("XAUUSD")
        h4_feat = engine.compute(h4_data, max_spread_points=max_sp)
        h1_feat = engine.compute(h1_data, max_spread_points=max_sp)
        m5_feat = engine.compute(m5_data, max_spread_points=max_sp)
        mtf = engine.build_mtf_summary(
            h4=h4_feat,
            h1=h1_feat,
            m5=m5_feat,
            min_tp1_pips=config.min_tp1_pips,
            max_safe_tp_pips=config.max_safe_tp_pips,
            max_sl_pips=config.max_sl_pips,
        )

        assert mtf.pip_size == 0.10
        assert infer_pip_size("BTCUSD", 0.01, 2) == 1.0
        assert len(m5_feat.support_zones) + len(m5_feat.resistance_zones) >= 1
        assert len(m5_feat.demand_zones) + len(m5_feat.supply_zones) >= 1
        print(
            f"[PASS] 3. FeatureEngine MTF OK | Alignment={mtf.htf_alignment} | "
            f"M5 Price={m5_feat.current_price} | S&R={len(m5_feat.support_zones)}S/{len(m5_feat.resistance_zones)}R | "
            f"S&D={len(m5_feat.demand_zones)}D/{len(m5_feat.supply_zones)}S."
        )

        # 5. Uji validasi skema JSON MTF + 4 skenario guardrail
        analyst = GeminiAnalyst(config)

        try:
            validate_mtf_analysis_payload({"pair": "XAUUSD"})
            raise AssertionError("Validator MTF seharusnya menolak payload tidak lengkap!")
        except ValueError:
            pass

        entry_opt = round(m5_feat.current_price - 1.50, 2)
        valid_buy_payload = {
            "pair": "XAUUSD",
            "timeframe": "H4/H1 -> M5",
            "htf_trend_h4": "BULLISH",
            "htf_trend_h1": "BULLISH",
            "market_bias": "BULLISH",
            "entry_signal": "BUY",
            "confidence_score": 80,
            "key_levels": {
                "support": [round(entry_opt - 1.0, 2), round(entry_opt - 6.0, 2)],
                "resistance": [round(entry_opt + 12.0, 2), round(entry_opt + 22.0, 2)],
            },
            "sd_zones": {
                "demand": [f"{entry_opt - 1.5:.2f} - {entry_opt + 0.5:.2f} (M5 Fresh DBR)"],
                "supply": [f"{entry_opt + 19.0:.2f} - {entry_opt + 23.0:.2f} (H1 Fresh RBD)"],
            },
            "trade_plan": {
                "entry_zone_low": round(entry_opt - 1.5, 2),
                "entry_zone_high": round(entry_opt + 0.5, 2),
                "optimal_entry": entry_opt,
                "stop_loss": round(entry_opt - 4.5, 2),   # 45 pips SL
                "tp1": round(entry_opt + 12.0, 2),        # 120 pips TP1 (>= 100 pips)
                "tp2": round(entry_opt + 21.0, 2),        # 210 pips TP2 (<= 250 pips)
            },
            "entry_reason": (
                "Konfluensi kuat: tren H4 & H1 BULLISH, harga pullback menuju zona "
                "M5 Fresh Demand (DBR) bertepatan dengan Support S&R & EMA 50 <test>."
            ),
            "setup_summary": "H4/H1 uptrend terjaga, RSI M5 sehat di atas 50, ATR normal.",
            "invalidation_scenario": f"Batal jika candle M5 tutup di bawah {entry_opt - 4.5:.2f}.",
            "risk_warning": "Waspadai berita high-impact USD yang bisa memicu slippage.",
        }

        # Skenario A: Valid BUY (TP1=120 pips, TP2=210 pips, SL=45 pips)
        res_valid = analyst.analyze_mtf_from_raw_payload(valid_buy_payload, mtf)
        assert res_valid.guardrail_triggered is False
        assert res_valid.entry_signal == "BUY"
        assert res_valid.trade_plan is not None
        assert res_valid.trade_plan["sl_pips"] == 45.0
        assert res_valid.trade_plan["tp1_pips"] == 120.0
        assert res_valid.trade_plan["tp2_pips"] == 210.0

        # Skenario B: Skor < 65 -> NO_TRADE / WAIT
        low_conf = dict(valid_buy_payload, confidence_score=58)
        res_low = analyst.analyze_mtf_from_raw_payload(low_conf, mtf)
        assert res_low.guardrail_triggered is True
        assert res_low.status == "NO_TRADE / WAIT"
        assert res_low.entry_signal == "NO_TRADE"
        assert res_low.trade_plan is None

        # Skenario C: Spread M5 > 50 pts -> NO_TRADE / WAIT
        m5_wide_data = fetcher.fetch_ohlcv("XAUUSD", "M5")
        m5_wide_data.current_spread_points = 65.0
        m5_wide_feat = engine.compute(m5_wide_data, max_spread_points=max_sp)
        mtf_wide = engine.build_mtf_summary(h4=h4_feat, h1=h1_feat, m5=m5_wide_feat)
        res_wide = analyst.analyze_mtf_from_raw_payload(valid_buy_payload, mtf_wide)
        assert res_wide.guardrail_triggered is True
        assert res_wide.status == "NO_TRADE / WAIT"
        assert res_wide.trade_plan is None

        # Skenario D: TP1 < 100 pips -> diblokir guardrail
        small_tp_payload = dict(valid_buy_payload)
        small_tp_payload["trade_plan"] = dict(
            valid_buy_payload["trade_plan"],
            tp1=round(entry_opt + 5.0, 2),  # Hanya 50 pips (< 100 pips)
        )
        res_small_tp = analyst.analyze_mtf_from_raw_payload(small_tp_payload, mtf)
        assert res_small_tp.guardrail_triggered is True
        assert res_small_tp.status == "NO_TRADE / WAIT"
        assert any("TP1" in r for r in res_small_tp.guardrail_reasons)

        print(
            "[PASS] 4. GeminiAnalyst MTF schema & 4 guardrail OK "
            "(Valid BUY 120/210 pips, Skor<65, Spread>50, TP1<100 pips)."
        )

        # 6. Uji TelegramNotifier MTF formatting, HTML escaping, anti-spam & multi-ID
        notifier = TelegramNotifier(config)
        msg_valid = notifier.format_message(res_valid)
        assert "XAU/USD – BUY LIMIT" in msg_valid
        assert "Area Entry" in msg_valid
        assert "Stop Loss:" in msg_valid and "(~45 pip)" in msg_valid
        assert "TP 1:" in msg_valid and "(~120 pip)" in msg_valid
        assert "TP 2:" in msg_valid and "(~210 pip)" in msg_valid
        assert "Risk Reward:" in msg_valid
        assert "Lot Size (rekomendasi):</b> 0.1 lot" in msg_valid
        assert "Risk per Trade:" in msg_valid and "~$45" in msg_valid
        assert "Reward Target:" in msg_valid and "~$120" in msg_valid and "~$210" in msg_valid
        assert "Alasan Entry" in msg_valid
        assert "&lt;test&gt;" in msg_valid and "&amp;" in msg_valid
        assert len(msg_valid) <= TELEGRAM_MAX_MESSAGE_LENGTH

        send1 = notifier.send_analysis(res_valid, dry_run=True)
        assert send1["dry_run"] is True and send1["skipped"] is False

        allowed_pre, _ = notifier.should_process_candle(
            "XAUUSD", mtf.timeframe_label, mtf.last_candle_time
        )
        assert allowed_pre is False, "Anti-spam pra-LLM harus memblokir candle M5 yang sama."

        # Broadcast mock 2 penerima + isolasi gagal sebagian
        multi_cfg = AppConfig(
            telegram_bot_token="dummy_token",
            telegram_chat_id="111111111, 222222222",
            cooldown_state_file=str(tmp_path / "multi_state.json"),
        )
        multi_notifier = TelegramNotifier(multi_cfg)
        ok_resp = MagicMock(ok=True, status_code=200)
        ok_resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        with patch("telegram_notifier.requests.post", return_value=ok_resp) as mock_post:
            all_sent = multi_notifier.send_analysis(res_valid, dry_run=False, force=True)
            assert all_sent["sent"] is True
            assert all_sent["delivered_chat_ids"] == ["111111111", "222222222"]
            assert mock_post.call_count == 2

        print(
            "[PASS] 5. TelegramNotifier MTF HTML, escaping, anti-spam pra-LLM, & broadcast 2 ID OK."
        )

        # 6. Uji TelegramCommandListener (/start, /on, /off, /analisa, /status, whitelist)
        ctrl_cfg = AppConfig(
            telegram_bot_token="dummy_token",
            telegram_chat_id="111111111,222222222",
            control_state_file=str(tmp_path / "bot_control_state.json"),
            cooldown_state_file=str(tmp_path / "ctrl_cooldown_state.json"),
        )
        ctrl_notifier = TelegramNotifier(ctrl_cfg)
        triggered_calls: list[str] = []
        sent_texts: list[tuple[str, str]] = []

        with patch.object(
            ctrl_notifier,
            "send_text_with_id",
            side_effect=lambda cid, txt: sent_texts.append((cid, txt)) or 777,
        ), patch.object(
            ctrl_notifier,
            "send_text",
            side_effect=lambda cid, txt: sent_texts.append((cid, txt)) or True,
        ), patch.object(
            ctrl_notifier,
            "delete_message",
            return_value=True,
        ) as mock_del:
            listener = TelegramCommandListener(
                config=ctrl_cfg,
                notifier=ctrl_notifier,
                on_analyze_now=lambda cid: triggered_calls.append(cid),
                get_status_info=lambda: {
                    "source": "YFINANCE_LIVE",
                    "last_candle_time": "2026-12-25T12:00:00Z",
                },
            )
            assert listener.is_enabled is True
            # Chat ID asing wajib ditolak
            assert listener.handle_incoming_message("999999999", "/start") == "UNAUTHORIZED"
            assert len(triggered_calls) == 0

            # /off menjeda otomatis
            assert listener.handle_incoming_message("111111111", "/off") == "OFF"
            assert listener.is_enabled is False

            # /start mengaktifkan lagi + langsung trigger analisa + hapus loading otomatis
            assert listener.handle_incoming_message("111111111", "/start") == "ON_AND_ANALYZE"
            assert listener.is_enabled is True
            assert triggered_calls == ["111111111"]
            assert mock_del.call_count == 1

            # 'on' tanpa garis miring juga didukung
            assert listener.handle_incoming_message("222222222", "on") == "ON_AND_ANALYZE"
            assert triggered_calls == ["111111111", "222222222"]
            assert mock_del.call_count == 2

            # /analisa langsung trigger analisa on-demand + hapus loading otomatis
            assert listener.handle_incoming_message("111111111", "/analisa") == "ANALYZE_NOW"
            assert len(triggered_calls) == 3
            assert mock_del.call_count == 3

            # /status hanya kirim ringkasan status
            assert listener.handle_incoming_message("222222222", "/status") == "STATUS"
            assert len(triggered_calls) == 3
            assert any("STATUS SISTEM ANALISIS PASAR" in txt for _, txt in sent_texts)

            # Uji delete_message TelegramNotifier secara langsung
            del_ok_resp = MagicMock(ok=True, status_code=200)
            del_ok_resp.json.return_value = {"ok": True, "result": True}
            with patch("telegram_notifier.requests.post", return_value=del_ok_resp) as mock_del_http:
                assert multi_notifier.delete_message("111111111", "9876") is True
                assert mock_del_http.call_args.kwargs["json"] == {
                    "chat_id": "111111111",
                    "message_id": 9876,
                }

            # Uji poll_once (mode GitHub Actions): deduplikasi & persistensi offset
            poll_triggered: list[str] = []
            poll_state_file = tmp_path / "poll_once_state.json"
            poll_cfg = AppConfig(
                telegram_bot_token="dummy_token",
                telegram_chat_id="111111111,222222222",
                control_state_file=str(poll_state_file),
                cooldown_state_file=str(tmp_path / "poll_cooldown.json"),
            )
            poll_notifier = TelegramNotifier(poll_cfg)
            poll_listener = TelegramCommandListener(
                config=poll_cfg,
                notifier=poll_notifier,
                on_analyze_now=lambda cid: poll_triggered.append(cid),
            )
            fake_updates_resp = MagicMock(ok=True, status_code=200)
            fake_now = int(pd.Timestamp.now(tz="UTC").timestamp())
            fake_updates_resp.json.return_value = {
                "ok": True,
                "result": [
                    {
                        "update_id": 5001,
                        "message": {
                            "date": fake_now,
                            "chat": {"id": 999999999},
                            "text": "/start",
                        },
                    },
                    {
                        "update_id": 5002,
                        "message": {
                            "date": fake_now,
                            "chat": {"id": 111111111},
                            "text": "/start",
                        },
                    },
                    {
                        "update_id": 5003,
                        "message": {
                            "date": fake_now,
                            "chat": {"id": 111111111},
                            "text": "/analisa",
                        },
                    },
                ],
            }
            with patch.object(poll_notifier, "send_text_with_id", return_value=888), patch.object(
                poll_notifier, "delete_message", return_value=True
            ), patch(
                "telegram_bot_controller.requests.get", return_value=fake_updates_resp
            ):
                actions = poll_listener.poll_once()
            assert actions == ["UNAUTHORIZED", "ON_AND_ANALYZE", "DEDUP_SKIPPED"]
            assert poll_triggered == ["111111111"]

            # Pastikan offset tersimpan & terbaca ulang pada instance baru (stateless runner)
            reloaded_listener = TelegramCommandListener(
                config=poll_cfg,
                notifier=poll_notifier,
                on_analyze_now=lambda cid: None,
            )
            assert reloaded_listener._offset == 5004

        print(
            "[PASS] 6. TelegramCommandListener (/start, /on, /off, /analisa, /status, poll_once, & whitelist) OK."
        )

        print("\n--- CONTOH PESAN TELEGRAM MTF (Skenario BUY VALID) ---")
        print(msg_valid)
        print("\n--- CONTOH PESAN TELEGRAM MTF (Skenario NO_TRADE / WAIT) ---")
        print(notifier.format_message(res_small_tp))

        # 7. Pengujian opsional LIVE
        if run_live_gemini or run_live_telegram:
            print("\n" + "=" * 72)
            print("MEMULAI PENGUJIAN MODE LIVE MTF")
            print("=" * 72)
            live_config = load_config(require_live_credentials=False)
            live_config.cooldown_state_file = str(state_file)
            live_result = res_valid

            if run_live_gemini:
                live_analyst = GeminiAnalyst(live_config)
                live_result = live_analyst.analyze_mtf(mtf)
                print(
                    f"[PASS] Live Gemini MTF OK | Sinyal={live_result.entry_signal} | "
                    f"Status={live_result.status} | Skor={live_result.confidence_score}"
                )

            if run_live_telegram:
                live_notifier = TelegramNotifier(live_config)
                print(f"[INFO] Target TELEGRAM_CHAT_ID: {live_config.telegram_chat_ids}")
                delivered: list[str] = []
                failed: dict[str, str] = {}
                try:
                    live_send = live_notifier.send_analysis(
                        live_result, dry_run=False, force=True
                    )
                    delivered = list(live_send.get("delivered_chat_ids", []))
                    failed = dict(live_send.get("failed_chat_ids", {}))
                except RuntimeError as exc:
                    print(
                        f"[FAIL] Live Telegram gagal: "
                        f"{str(exc).replace(live_config.telegram_bot_token, '***')}"
                    )
                    failed = {cid: str(exc) for cid in live_config.telegram_chat_ids}

                if delivered:
                    print(f"[PASS] Terkirim ke Chat ID: {delivered}")
                if failed:
                    print("[FAIL] Gagal terkirim ke Chat ID berikut:")
                    for cid, err in failed.items():
                        print(f"       - {cid}: {err.replace(live_config.telegram_bot_token, '***')}")
                    diag = _diagnose_telegram_bot(live_config.telegram_bot_token)
                    if diag.get("bot_username"):
                        print(f"[DIAG] Bot aktif: @{diag['bot_username']}")
                    return 1
                print("[PASS] Live Telegram MTF OK | Terkirim ke semua penerima.")

    print("\n" + "=" * 72)
    print("SEMUA PENGUJIAN PIPELINE MTF BERHASIL (EXIT CODE 0)")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
