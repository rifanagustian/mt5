# Cloudflare Worker Gateway (100% Gratis, 24/7, Respon `/start` < 1 Detik)

Worker ini menghubungkan **Telegram Bot** secara real-time (`< 1 detik`) dengan **GitHub Actions** (`rifanagustian/mt5`), sekaligus menjalankan **Cron Trigger tepat setiap 5 menit (Senin–Jumat)** yang jauh lebih andal dibanding cron bawaan GitHub.

## Cara Pasang (Tanpa Install Apa Pun — Langsung Lewat Dashboard Cloudflare)

### 1. Buat GitHub Fine-Grained Personal Access Token (`GITHUB_TOKEN`)
1. Buka **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. **Repository access:** pilih **Only select repositories** → pilih **`rifanagustian/mt5`**.
3. **Permissions → Repository permissions:**
   - **Actions:** pilih **Read and write**
   - *(Metadata otomatis Read-only)*
4. Klik **Generate token** lalu salin tokennya (simpan baik-baik).

### 2. Deploy Worker di Cloudflare (Gratis)
1. Login ke [dash.cloudflare.com](https://dash.cloudflare.com) → menu kiri pilih **Workers & Pages** → **Create** → **Create Worker**.
2. Beri nama misal `xauusd-telegram-bot` → klik **Deploy**.
3. Klik **Edit code**, hapus isi contohnya, lalu **salin seluruh isi file `src/index.js`** dan klik **Deploy**.

### 3. Tambahkan Environment Variables & Secrets di Cloudflare Worker
Buka Worker Anda → tab **Settings** → **Variables and Secrets** → tambahkan:

**Plaintext Variables:**
- `GITHUB_OWNER` = `rifanagustian`
- `GITHUB_REPO` = `mt5`
- `GITHUB_WORKFLOW_FILE` = `xauusd_analyst.yml`
- `GITHUB_REF` = `main`

**Secrets (klik Encrypt):**
- `TELEGRAM_BOT_TOKEN` = token `@mt5_trader_bot` Anda
- `TELEGRAM_CHAT_ID` = daftar Chat ID Anda dipisahkan koma (contoh: `123456789,987654321`)
- `GITHUB_TOKEN` = token GitHub dari Langkah 1
- `GEMINI_API_KEY` = API key Gemini Anda *(untuk mode super cepat `/stockity` BTC/USD 2–4 detik)*
- `STOCKITY_CHAT_ID` = Chat ID khusus pemilik untuk `/stockity` *(privat — tidak masuk ke penerima lain)*
- `TELEGRAM_WEBHOOK_SECRET` = opsional (kosongkan jika webhook didaftarkan tanpa secret token)

### 4. Pasang Cron Trigger & KV Namespace (Opsional untuk Auto-Pantau Stockity 10 Menit)
1. **Cron Trigger** (**Settings → Trigger Events → Cron Triggers → Add Cron Trigger**):
   - Isi: `*/5 * * * *` → klik **Add Trigger**.
2. **KV Namespace untuk Auto-Pantau Stockity (agar bot otomatis kirim sinyal begitu pasar aman setelah jeda 10 menit):**
   - Buka menu kiri Cloudflare: **Storage & Databases → Workers KV → Create a namespace** → beri nama `STOCKITY_STATE`.
   - Kembali ke Worker `xauusd-telegram-bot` → **Settings → Bindings → Add → KV Namespace**:
     - **Variable name:** `STOCKITY_STATE`
     - **KV namespace:** pilih `STOCKITY_STATE` → **Save & Deploy**.

### 5. Hubungkan Telegram Webhook ke URL Worker Anda
Buka PowerShell atau browser (ganti `<TOKEN_BOT>`, `<NAMA_WORKER>.<SUBDOMAIN>.workers.dev`, dan `<SECRET_WEBHOOK>`):

```powershell
curl.exe -4 "https://api.telegram.org/bot<TOKEN_BOT>/setWebhook?url=https://<NAMA_WORKER>.<SUBDOMAIN>.workers.dev/webhook&secret_token=<SECRET_WEBHOOK>"
```

Jika muncul `{"ok":true,"result":true,"description":"Webhook was set"}`, selesai!

---

## Cara Pakai di Telegram
Sekarang kirim **`/start`**, **`/on`**, **`/analisa`**, **`/off`**, atau **`/status`** ke `@mt5_trader_bot` — bot langsung membalas dalam **`< 1 detik`** dan hasil analisis Gemini masuk dalam ±20–40 detik!
