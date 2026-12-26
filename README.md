# mt5-gemini-telegram-analyst

Proyek Python modular untuk menganalisis data pasar **MetaTrader 5 (MT5)** secara **READ-ONLY** menggunakan **Gemini API (`google-genai`)** dengan *Structured Outputs* JSON Schema ketat, lalu mengirim laporan analisis terstruktur ke **Telegram Bot**.

> **Catatan Keamanan:** Konektor MT5 (`mt5_fetcher.py`) bersifat **strictly READ-ONLY** — tidak memiliki fungsi transaksi maupun eksekusi order apa pun.

## Struktur Proyek

```text
mt5-gemini-telegram-analyst/
├── config.py              # Loader .env & validasi konfigurasi
├── mt5_fetcher.py         # Konektor MT5 read-only + yfinance (Linux) + fallback CSV lokal
├── feature_engine.py      # Kalkulator EMA 20/50/200, RSI 14, ATR 14, Swing H/L, Spread
├── gemini_analyst.py      # Integrasi Gemini API (JSON Schema + guardrail risiko)
├── telegram_notifier.py   # Format pesan HTML aman & anti-spam cooldown Telegram
├── main.py                # Orkestrator utama dengan scheduler & rotating file log
├── test_pipeline.py       # Script pengujian dummy offline & opsi --live
├── requirements.txt       # Daftar dependensi Python
├── .env.example           # Contoh konfigurasi kredensial
└── .gitignore             # Melindungi .env, logs/, dan file sementara
```

## Instalasi

```powershell
cd d:\mt5\mt5-gemini-telegram-analyst
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Isi kredensial berikut di dalam file `.env`:
- `GEMINI_API_KEY`
- `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` (opsional jika terminal MT5 sudah login manual)
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID` (mendukung banyak Chat ID sekaligus, pisahkan dengan koma, contoh: `123456789,987654321`)

## Pengujian dengan Data Dummy

1. **Pengujian Offline (tanpa API key & tanpa MT5):**
   ```powershell
   python test_pipeline.py
   ```
2. **Pengujian Live Gemini API -> Telegram Bot memakai data dummy OHLCV:**
   ```powershell
   python test_pipeline.py --live
   ```
   (Bisa juga dijalankan terpisah: `--live-gemini` atau `--live-telegram`.)

## Menjalankan Aplikasi Utama

- **Satu kali jalan (dry-run tanpa kirim ke Telegram):**
  ```powershell
  python main.py --once --dry-run --csv-fallback
  ```
- **Satu kali jalan live (MT5 -> Gemini -> Telegram):**
  ```powershell
  python main.py --once
  ```
- **Mode scheduler otomatis (default tiap 15 menit sesuai `.env`):**
  ```powershell
  python main.py
  # atau override interval:
  python main.py --interval 30
  ```

## Guardrail Risiko

Laporan otomatis ditandai sebagai **`NO_TRADE / WAIT`** (tanpa rekomendasi arah entry) apabila:
- `confidence_score < MIN_CONFIDENCE_SCORE` (default `65`), **atau**
- Spread aktual melebihi batas wajar per pair (`MAX_SPREAD_POINTS_JSON` / `DEFAULT_MAX_SPREAD_POINTS`), **atau**
- Tren `H4` dan `H1` saling konflik, atau target `TP1 < 100 pips` / `SL > 100 pips`.

## Deploy 24/7 Gratis di GitHub Actions

Proyek ini sudah dilengkapi workflow [.github/workflows/xauusd_analyst.yml](.github/workflows/xauusd_analyst.yml) untuk berjalan **otomatis 24/7 gratis** (setiap 5 menit pada Senin–Jumat saat pasar emas buka, dengan cache anti-spam otomatis):

1. Buat repositori baru di GitHub (**disarankan Public** agar kuota GitHub Actions **100% gratis tanpa batas**; kredensial tetap aman karena `.env` masuk `.gitignore` dan seluruh rahasia disimpan terenkripsi di GitHub Secrets).
2. Push proyek dari PC Anda (pastikan `.env` tidak ikut terunggah):
   ```powershell
   cd d:\mt5\mt5-gemini-telegram-analyst
   git init
   git branch -M main
   git add .
   git status   # pastikan .env TIDAK muncul di daftar!
   git commit -m "Initial commit: XAUUSD MTF analyst"
   git remote add origin https://github.com/<USERNAME>/<NAMA-REPO>.git
   git push -u origin main
   ```
3. Buka repositori di GitHub → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**, lalu tambahkan 3 secret berikut:
   - `GEMINI_API_KEY` — API key Gemini Anda
   - `TELEGRAM_BOT_TOKEN` — Token bot Telegram Anda
   - `TELEGRAM_CHAT_ID` — satu atau banyak Chat ID dipisahkan koma (contoh: `123456789,987654321`)
4. Buka tab **Actions** → klik **XAUUSD Analyst 24/7 (H4/H1 -> M5 S&R + S&D)** → klik **Run workflow** (pilih `force: true` untuk tes kirim langsung pertama kali).

