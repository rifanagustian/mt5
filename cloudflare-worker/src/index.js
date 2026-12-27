/**
 * Cloudflare Worker — Gateway 24/7 Gratis untuk Bot Analisis Pasar
 *
 * Fitur Utama:
 * 1. Telegram Webhook (`POST /webhook`):
 *    - MT5 / Spot (`XAU/USD` & `BTC/USD`, H4/H1 -> M5 S&R + S&D) untuk seluruh `TELEGRAM_CHAT_ID`:
 *      `/start`, `/on`, `/off`, `/analisa`, `/status` -> memicu GitHub Actions (`workflow_dispatch`)
 *      dengan pesan loading sementara yang terhapus otomatis saat laporan terkirim.
 *    - Mode Khusus Stockity Super Cepat (~2-4 detik, langsung di Cloudflare Worker tanpa tunggu GitHub):
 *      `/stockity` (atau `stockity` / `btc`) -> KHUSUS hanya untuk `STOCKITY_CHAT_ID` (privat),
 *      mengambil candle live BTC/USD (M15, M5, M1), menghitung EMA/RSI/ATR + Area Support/Resistance
 *      + S&D, lalu memanggil Gemini API langsung & menghapus loading otomatis.
 * 2. Cron Trigger (setiap 5 menit, diatur di wrangler.toml):
 *    - Mengecek status workflow GitHub (`active`), lalu memicu analisa terjadwal (`force: "false"`).
 *
 * Variables (Plaintext):
 *   GITHUB_OWNER, GITHUB_REPO, GITHUB_WORKFLOW_FILE, GITHUB_REF, GEMINI_MODEL (opsional)
 *
 * Secrets (Encrypt):
 *   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GITHUB_TOKEN,
 *   GEMINI_API_KEY (wajib untuk /stockity super cepat),
 *   STOCKITY_CHAT_ID (khusus Chat ID pemilik untuk /stockity),
 *   TELEGRAM_WEBHOOK_SECRET (opsional)
 */

const TELEGRAM_API_BASE = "https://api.telegram.org";
const GITHUB_API_BASE = "https://api.github.com";
const GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1/models";

const STOCKITY_RESPONSE_SCHEMA = {
  type: "OBJECT",
  properties: {
    signal: { type: "STRING", enum: ["NAIK", "TURUN", "WAIT"] },
    confidence_score: { type: "INTEGER" },
    expiry_minutes: { type: "INTEGER" },
    entry_zone: { type: "STRING" },
    support_areas: { type: "ARRAY", items: { type: "STRING" } },
    resistance_areas: { type: "ARRAY", items: { type: "STRING" } },
    entry_reason: { type: "STRING" },
    risk_warning: { type: "STRING" },
  },
  required: [
    "signal",
    "confidence_score",
    "expiry_minutes",
    "entry_zone",
    "support_areas",
    "resistance_areas",
    "entry_reason",
    "risk_warning",
  ],
};

const STOCKITY_SYSTEM_INSTRUCTION = `Anda adalah analis teknikal cepat BTC/USD untuk gaya Fixed-Time Trade (Stockity) berbasis Support & Resistance (S&R) dan Supply & Demand (S&D) multi-timeframe (M15, M5, M1).

ATURAN WAJIB:
1. Fokus utama pada AREA SUPPORT dan AREA RESISTANCE terdekat (M15, M5, M1) serta zona Demand/Supply fresh.
2. Evaluasi arah tren M15 & M5, lalu gunakan M1 (RSI, EMA 9/21/50, dan rejection wick 5 candle terakhir) untuk timing presisi.
3. Rekomendasikan expiry_minutes antara 3 sampai 5 menit (jangan 1 menit kecuali momentum sangat bersih).
4. Jika confidence_score < 65, harga berada di tengah-tengah jauh dari S&R/S&D, atau M15 & M5 saling konflik kuat, WAJIB set signal = "WAIT" (jangan memaksakan NAIK/TURUN).
5. Tetap isi support_areas dan resistance_areas secara akurat dan ringkas berdasarkan angka nyata pada data (format contoh: "49150.00 - 49180.00 (M5 Demand)").
6. Tulis entry_zone, entry_reason, dan risk_warning dalam Bahasa Indonesia yang ringkas, jelas, objektif, dan tidak menjanjikan profit pasti.`;

function parseIdSet(raw) {
  if (!raw) return new Set();
  return new Set(
    String(raw)
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
  );
}

function normalizeCommand(rawText) {
  const cleaned = String(rawText || "").trim().toLowerCase();
  if (!cleaned) return "";
  let first = cleaned.split(/\s+/)[0];
  if (first.includes("@")) {
    first = first.split("@")[0];
  }
  return first.replace(/^\/+/, "");
}

function escapeHtml(text) {
  return String(text || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function round2(num) {
  return Math.round(Number(num) * 100) / 100;
}

function getRepoConfig(env) {
  return {
    owner: env.GITHUB_OWNER || "rifanagustian",
    repo: env.GITHUB_REPO || "mt5",
    workflowFile: env.GITHUB_WORKFLOW_FILE || "xauusd_analyst.yml",
    ref: env.GITHUB_REF || "main",
  };
}

function githubHeaders(env) {
  return {
    Authorization: `Bearer ${env.GITHUB_TOKEN}`,
    Accept: "application/vnd.github+json",
    "User-Agent": "xauusd-cloudflare-worker",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
  };
}

async function sendTelegramMessage(env, chatId, htmlText) {
  const url = `${TELEGRAM_API_BASE}/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`;
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: String(chatId),
      text: String(htmlText).slice(0, 4096),
      parse_mode: "HTML",
      disable_web_page_preview: true,
    }),
  });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok || !data || !data.ok) {
    console.error("Telegram sendMessage failed:", resp.status);
    return null;
  }
  return data.result && data.result.message_id ? data.result.message_id : null;
}

async function sendTypingAction(env, chatId) {
  const url = `${TELEGRAM_API_BASE}/bot${env.TELEGRAM_BOT_TOKEN}/sendChatAction`;
  try {
    await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: String(chatId), action: "typing" }),
    });
  } catch {
    // Abaikan error minor indikator mengetik
  }
}

async function deleteTelegramMessage(env, chatId, messageId) {
  if (!chatId || !messageId) return false;
  const url = `${TELEGRAM_API_BASE}/bot${env.TELEGRAM_BOT_TOKEN}/deleteMessage`;
  try {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: String(chatId),
        message_id: Number(messageId),
      }),
    });
    return resp.ok;
  } catch {
    return false;
  }
}

async function getWorkflowState(env) {
  const { owner, repo, workflowFile } = getRepoConfig(env);
  const url = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${workflowFile}`;
  const resp = await fetch(url, { headers: githubHeaders(env) });
  if (!resp.ok) {
    throw new Error(`GitHub getWorkflow HTTP ${resp.status}`);
  }
  return await resp.json();
}

async function getLatestRun(env) {
  const { owner, repo, workflowFile } = getRepoConfig(env);
  const url = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${workflowFile}/runs?per_page=1`;
  const resp = await fetch(url, { headers: githubHeaders(env) });
  if (!resp.ok) return null;
  const data = await resp.json();
  return (data.workflow_runs && data.workflow_runs[0]) || null;
}

async function setWorkflowEnabled(env, enable) {
  const { owner, repo, workflowFile } = getRepoConfig(env);
  const action = enable ? "enable" : "disable";
  const url = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${workflowFile}/${action}`;
  const resp = await fetch(url, {
    method: "PUT",
    headers: githubHeaders(env),
  });
  if (!resp.ok && resp.status !== 204) {
    const errText = await resp.text();
    throw new Error(`GitHub ${action} workflow HTTP ${resp.status}: ${errText.slice(0, 150)}`);
  }
  return true;
}

async function dispatchWorkflow(env, force = false, loadingChatId = "", loadingMessageId = "") {
  const { owner, repo, workflowFile, ref } = getRepoConfig(env);
  const url = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${workflowFile}/dispatches`;
  const inputs = {
    force: force ? "true" : "false",
  };
  if (loadingChatId && loadingMessageId) {
    inputs.loading_chat_id = String(loadingChatId);
    inputs.loading_message_id = String(loadingMessageId);
  }
  const resp = await fetch(url, {
    method: "POST",
    headers: githubHeaders(env),
    body: JSON.stringify({ ref, inputs }),
  });
  if (!resp.ok && resp.status !== 204) {
    const errText = await resp.text();
    throw new Error(`GitHub dispatch HTTP ${resp.status}: ${errText.slice(0, 150)}`);
  }
  return true;
}

// ============================================================================
// ENGINE SUPER CEPAT STOCKITY BTC/USD (Real-Time langsung di Cloudflare Edge)
// ============================================================================

async function fetchBtcKlines(interval, limit = 100) {
  // 1. Primary: Binance Vision (global, real-time, <150ms)
  try {
    const url = `https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=${interval}&limit=${limit}`;
    const resp = await fetch(url, { headers: { "User-Agent": "xauusd-stockity-worker" } });
    if (resp.ok) {
      const rows = await resp.json();
      if (Array.isArray(rows) && rows.length >= 30) {
        return {
          source: "Binance Real-Time (BTCUSDT)",
          candles: rows.map((r) => ({
            time: new Date(Number(r[0])).toISOString(),
            open: Number(r[1]),
            high: Number(r[2]),
            low: Number(r[3]),
            close: Number(r[4]),
            volume: Number(r[5]),
          })),
        };
      }
    }
  } catch (err) {
    console.warn("Binance Vision fetch failed:", err && err.message ? err.message : err);
  }

  // 2. Fallback 1: Kraken Spot USD (global)
  try {
    const krakenInterval = interval === "15m" ? 15 : interval === "5m" ? 5 : 1;
    const url = `https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=${krakenInterval}`;
    const resp = await fetch(url, { headers: { "User-Agent": "xauusd-stockity-worker" } });
    if (resp.ok) {
      const data = await resp.json();
      const pairKey = data.result && Object.keys(data.result).find((k) => k !== "last");
      const rows = pairKey ? data.result[pairKey] : [];
      if (Array.isArray(rows) && rows.length >= 30) {
        return {
          source: "Kraken Real-Time (BTC/USD)",
          candles: rows.slice(-limit).map((r) => ({
            time: new Date(Number(r[0]) * 1000).toISOString(),
            open: Number(r[1]),
            high: Number(r[2]),
            low: Number(r[3]),
            close: Number(r[4]),
            volume: Number(r[6]),
          })),
        };
      }
    }
  } catch (err) {
    console.warn("Kraken fetch failed:", err && err.message ? err.message : err);
  }

  // 3. Fallback 2: Yahoo Finance Chart API
  const range = interval === "1m" ? "1d" : "5d";
  const yfUrl = `https://query1.finance.yahoo.com/v8/finance/chart/BTC-USD?interval=${interval}&range=${range}`;
  const yfResp = await fetch(yfUrl, { headers: { "User-Agent": "Mozilla/5.0" } });
  if (!yfResp.ok) {
    throw new Error(`Semua feed BTC/USD gagal (Yahoo HTTP ${yfResp.status})`);
  }
  const yfJson = await yfResp.json();
  const res = yfJson.chart && yfJson.chart.result && yfJson.chart.result[0];
  const timestamps = (res && res.timestamp) || [];
  const quote = (res && res.indicators && res.indicators.quote && res.indicators.quote[0]) || {};
  const candles = [];
  for (let i = 0; i < timestamps.length; i++) {
    const o = quote.open[i];
    const h = quote.high[i];
    const l = quote.low[i];
    const c = quote.close[i];
    if (o != null && h != null && l != null && c != null) {
      candles.push({
        time: new Date(timestamps[i] * 1000).toISOString(),
        open: Number(o),
        high: Number(h),
        low: Number(l),
        close: Number(c),
        volume: Number(quote.volume[i] || 0),
      });
    }
  }
  if (candles.length < 30) {
    throw new Error(`Data candle BTC/USD ${interval} terlalu sedikit (${candles.length}).`);
  }
  return { source: "Yahoo Finance (BTC-USD)", candles: candles.slice(-limit) };
}

function calcEma(values, period) {
  const k = 2 / (period + 1);
  let ema = values[0];
  for (let i = 1; i < values.length; i++) {
    ema = values[i] * k + ema * (1 - k);
  }
  return ema;
}

function calcRsi14(closes, period = 14) {
  if (closes.length <= period) return 50;
  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i <= period; i++) {
    const diff = closes[i] - closes[i - 1];
    if (diff > 0) avgGain += diff;
    else avgLoss += -diff;
  }
  avgGain /= period;
  avgLoss /= period;
  for (let i = period + 1; i < closes.length; i++) {
    const diff = closes[i] - closes[i - 1];
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
  }
  if (avgLoss === 0 && avgGain === 0) return 50;
  if (avgLoss === 0) return 100;
  const rs = avgGain / avgLoss;
  return 100 - 100 / (1 + rs);
}

function calcAtrSeries(candles, period = 14) {
  const trs = candles.map((c, idx) => {
    if (idx === 0) return c.high - c.low;
    const prevClose = candles[idx - 1].close;
    return Math.max(
      c.high - c.low,
      Math.abs(c.high - prevClose),
      Math.abs(c.low - prevClose)
    );
  });
  const atrs = new Array(trs.length).fill(trs[0]);
  let atr = trs[0];
  const alpha = 1 / period;
  for (let i = 1; i < trs.length; i++) {
    atr = alpha * trs[i] + (1 - alpha) * atr;
    atrs[i] = atr;
  }
  return atrs;
}

function clusterPriceLevels(levels, tolerance) {
  if (!levels.length) return [];
  const sorted = [...levels].sort((a, b) => a - b);
  const groups = [[sorted[0]]];
  for (let i = 1; i < sorted.length; i++) {
    const lastGroup = groups[groups.length - 1];
    if (Math.abs(sorted[i] - lastGroup[lastGroup.length - 1]) <= tolerance) {
      lastGroup.push(sorted[i]);
    } else {
      groups.push([sorted[i]]);
    }
  }
  return groups.map((g) => ({
    zone_low: round2(Math.min(...g)),
    zone_high: round2(Math.max(...g)),
    mid: round2(g.reduce((a, b) => a + b, 0) / g.length),
    touches: g.length,
  }));
}

export function analyzeTimeframeCandles(tfLabel, candles) {
  const closes = candles.map((c) => c.close);
  const last = candles[candles.length - 1];
  const price = round2(last.close);
  const ema9 = round2(calcEma(closes, 9));
  const ema21 = round2(calcEma(closes, 21));
  const ema50 = round2(calcEma(closes, 50));
  const rsi14 = round2(calcRsi14(closes, 14));
  const atrSeries = calcAtrSeries(candles, 14);
  const atr14 = round2(atrSeries[atrSeries.length - 1]);

  let trend = "SIDEWAYS";
  if (price > ema9 && ema9 > ema21 && ema21 > ema50) trend = "STRONG_UPTREND";
  else if (price > ema21 && ema9 > ema21) trend = "UPTREND";
  else if (price < ema9 && ema9 < ema21 && ema21 < ema50) trend = "STRONG_DOWNTREND";
  else if (price < ema21 && ema9 < ema21) trend = "DOWNTREND";

  // Deteksi swing high/low fraktal (window 2) untuk clustering S&R cepat
  const w = 2;
  const pivots = [];
  for (let i = w; i < candles.length - w; i++) {
    let isHigh = true;
    let isLow = true;
    for (let j = i - w; j <= i + w; j++) {
      if (j === i) continue;
      if (candles[j].high >= candles[i].high) isHigh = false;
      if (candles[j].low <= candles[i].low) isLow = false;
    }
    if (isHigh) pivots.push(candles[i].high);
    if (isLow) pivots.push(candles[i].low);
  }
  const tolerance = Math.max(atr14 * 0.65, 10);
  const clustered = clusterPriceLevels(pivots, tolerance);
  const supports = clustered
    .filter((z) => z.mid <= price)
    .sort((a, b) => price - a.mid - (price - b.mid))
    .slice(0, 3);
  const resistances = clustered
    .filter((z) => z.mid > price)
    .sort((a, b) => a.mid - price - (b.mid - price))
    .slice(0, 3);

  // Deteksi zona Fresh/Tested Supply & Demand (base + impuls >= 1.25 ATR)
  const demandZones = [];
  const supplyZones = [];
  for (let i = 1; i < candles.length - 2; i++) {
    const a = atrSeries[i];
    if (a <= 0) continue;
    const base = candles[i];
    const next1 = candles[i + 1];
    const next2 = candles[i + 2];
    const body = Math.abs(base.close - base.open);
    if (body > a * 0.85) continue;

    const bullMove = Math.max(next1.close - next1.open, next2.close - next1.open);
    if (bullMove >= a * 1.25 && next1.close > base.high) {
      const zLow = round2(base.low);
      const zHigh = round2(Math.max(base.open, base.close));
      const future = candles.slice(i + 2);
      if (!future.some((fc) => fc.close < zLow) && zLow <= price) {
        const tested = future.some((fc) => fc.low <= zHigh);
        demandZones.push({
          zone_low: zLow,
          zone_high: zHigh > zLow ? zHigh : round2(base.high),
          status: tested ? "TESTED" : "FRESH",
          tf: tfLabel,
        });
      }
    }

    const bearMove = Math.max(next1.open - next1.close, next1.open - next2.close);
    if (bearMove >= a * 1.25 && next1.close < base.low) {
      const zHigh = round2(base.high);
      const zLow = round2(Math.min(base.open, base.close));
      const future = candles.slice(i + 2);
      if (!future.some((fc) => fc.close > zHigh) && zHigh >= price) {
        const tested = future.some((fc) => fc.high >= zLow);
        supplyZones.push({
          zone_low: zLow < zHigh ? zLow : round2(base.low),
          zone_high: zHigh,
          status: tested ? "TESTED" : "FRESH",
          tf: tfLabel,
        });
      }
    }
  }

  demandZones.sort(
    (a, b) =>
      (a.status === "FRESH" ? 0 : 1) - (b.status === "FRESH" ? 0 : 1) ||
      Math.abs(price - a.zone_high) - Math.abs(price - b.zone_high)
  );
  supplyZones.sort(
    (a, b) =>
      (a.status === "FRESH" ? 0 : 1) - (b.status === "FRESH" ? 0 : 1) ||
      Math.abs(a.zone_low - price) - Math.abs(b.zone_low - price)
  );

  return {
    timeframe: tfLabel,
    last_candle_time: last.time,
    current_price: price,
    ema_9: ema9,
    ema_21: ema21,
    ema_50: ema50,
    trend,
    rsi_14: rsi14,
    atr_14: atr14,
    support_zones: supports,
    resistance_zones: resistances,
    demand_zones: demandZones.slice(0, 2),
    supply_zones: supplyZones.slice(0, 2),
    recent_5_candles: candles.slice(-5).map((c) => ({
      o: round2(c.open),
      h: round2(c.high),
      l: round2(c.low),
      c: round2(c.close),
    })),
  };
}

async function callGeminiStockity(env, summaryObj) {
  const model = env.GEMINI_MODEL || "gemini-3.5-flash-lite";
  const url = `${GEMINI_API_BASE}/${model}:generateContent?key=${encodeURIComponent(
    env.GEMINI_API_KEY
  )}`;
  const prompt =
    "Analisis cepat BTC/USD untuk Stockity (Fixed-Time Trade 3-5 menit) fokus pada AREA SUPPORT & RESISTANCE + S&D berikut:\n\n" +
    JSON.stringify(summaryObj) +
    "\n\nKembalikan HANYA JSON valid sesuai skema.";

  const body = {
    system_instruction: { parts: [{ text: STOCKITY_SYSTEM_INSTRUCTION }] },
    contents: [{ role: "user", parts: [{ text: prompt }] }],
    generationConfig: {
      temperature: 0.2,
      responseMimeType: "application/json",
      responseSchema: STOCKITY_RESPONSE_SCHEMA,
    },
  };

  let lastErr = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (resp.ok) {
      const json = await resp.json();
      const rawText =
        json.candidates &&
        json.candidates[0] &&
        json.candidates[0].content &&
        json.candidates[0].content.parts &&
        json.candidates[0].content.parts[0] &&
        json.candidates[0].content.parts[0].text;
      if (!rawText) throw new Error("Gemini mengembalikan respons kosong.");
      return JSON.parse(rawText);
    }
    const errText = await resp.text();
    lastErr = `Gemini HTTP ${resp.status}: ${errText.slice(0, 150)}`;
    if (resp.status !== 503 && resp.status !== 429) break;
  }
  throw new Error(lastErr || "Gagal menghubungi Gemini API.");
}

export function formatStockityMessage(analysis, m15, m5, m1, feedSource, elapsedSec) {
  const score = Math.max(0, Math.min(100, Number(analysis.confidence_score || 0)));
  let signal = String(analysis.signal || "WAIT").toUpperCase();
  if (!["NAIK", "TURUN", "WAIT"].includes(signal) || score < 65) {
    signal = "WAIT";
  }

  const expiry = Math.max(1, Math.min(15, Number(analysis.expiry_minutes || 3)));
  let signalLine = "⛔ <b>SINYAL: WAIT (Tunggu Area Support/Resistance)</b>";
  if (signal === "NAIK") {
    signalLine = `🟢 <b>SINYAL: NAIK (CALL) — Expiry ${expiry} Menit</b>`;
  } else if (signal === "TURUN") {
    signalLine = `🔴 <b>SINYAL: TURUN (PUT) — Expiry ${expiry} Menit</b>`;
  }

  // Fallback support/resistance langsung dari kalkulator jika array LLM kosong
  const supportList =
    Array.isArray(analysis.support_areas) && analysis.support_areas.length
      ? analysis.support_areas
      : [
          ...m5.support_zones.map((z) => `${z.zone_low.toFixed(2)} – ${z.zone_high.toFixed(2)} (M5 S&R)`),
          ...m15.support_zones.map((z) => `${z.zone_low.toFixed(2)} – ${z.zone_high.toFixed(2)} (M15 S&R)`),
        ].slice(0, 3);

  const resistanceList =
    Array.isArray(analysis.resistance_areas) && analysis.resistance_areas.length
      ? analysis.resistance_areas
      : [
          ...m5.resistance_zones.map((z) => `${z.zone_low.toFixed(2)} – ${z.zone_high.toFixed(2)} (M5 S&R)`),
          ...m15.resistance_zones.map((z) => `${z.zone_low.toFixed(2)} – ${z.zone_high.toFixed(2)} (M15 S&R)`),
        ].slice(0, 3);

  const formatBullet = (items) =>
    items.length ? items.slice(0, 3).map((x) => `• <code>${escapeHtml(x)}</code>`).join("\n") : "• -";

  return (
    `⚡ <b>STOCKITY — BTC/USD (M15/M5 → M1)</b>\n` +
    `--------------------------\n\n` +
    `${signalLine}\n\n` +
    `💵 <b>Harga Live:</b> <code>${m1.current_price.toFixed(2)}</code> | <b>Skor:</b> ${score}/100\n` +
    `🧭 <b>Tren:</b> M15 <b>${escapeHtml(m15.trend)}</b> | M5 <b>${escapeHtml(m5.trend)}</b> | RSI M1: <code>${m1.rsi_14}</code>\n\n` +
    `📍 <b>Area Entry / Pantulan:</b>\n<code>${escapeHtml(analysis.entry_zone || "-")}</code>\n\n` +
    `🧱 <b>Area Support Kuat (S&amp;R + Demand):</b>\n${formatBullet(supportList)}\n\n` +
    `🚧 <b>Area Resistance Kuat (S&amp;R + Supply):</b>\n${formatBullet(resistanceList)}\n\n` +
    `💡 <b>Alasan:</b>\n${escapeHtml(analysis.entry_reason || "-")}\n\n` +
    `⚠️ <i>${escapeHtml(analysis.risk_warning || "Risiko FTT tinggi.")} Feed: ${escapeHtml(feedSource)} (bukan OTC). Selesai dalam ${elapsedSec.toFixed(1)}s.</i>`
  );
}

async function handleStockityCommand(chatId, env) {
  const startedAt = Date.now();
  await sendTypingAction(env, chatId);
  const loadingMsgId = await sendTelegramMessage(
    env,
    chatId,
    "⚡ <b>Loading Stockity BTC/USD...</b>\n" +
      "Mengambil data real-time M15/M5/M1 &amp; menghitung Area Support/Resistance..."
  );

  try {
    if (!env.GEMINI_API_KEY) {
      throw new Error("Secret GEMINI_API_KEY belum dipasang di Cloudflare Worker.");
    }

    const [raw15, raw5, raw1] = await Promise.all([
      fetchBtcKlines("15m", 100),
      fetchBtcKlines("5m", 100),
      fetchBtcKlines("1m", 100),
    ]);

    const m15 = analyzeTimeframeCandles("M15", raw15.candles);
    const m5 = analyzeTimeframeCandles("M5", raw5.candles);
    const m1 = analyzeTimeframeCandles("M1", raw1.candles);

    const payloadForGemini = {
      pair: "BTC/USD",
      platform: "Stockity (Fixed-Time Trade 3-5m, Real Market)",
      current_price: m1.current_price,
      timeframes: { M15: m15, M5: m5, M1: m1 },
    };

    const analysis = await callGeminiStockity(env, payloadForGemini);
    const elapsedSec = (Date.now() - startedAt) / 1000;
    const msg = formatStockityMessage(analysis, m15, m5, m1, raw1.source, elapsedSec);

    // Kirim HANYA ke chatId pemilik Stockity, lalu langsung hapus pesan loading
    await sendTelegramMessage(env, chatId, msg);
  } catch (err) {
    console.error("Stockity command error:", err && err.message ? err.message : err);
    await sendTelegramMessage(
      env,
      chatId,
      "⚠️ <b>Gagal menjalankan analisa Stockity BTC/USD.</b>\n" +
        `Detail: <code>${escapeHtml(err && err.message ? err.message : "Error tidak diketahui")}</code>`
    );
  } finally {
    if (loadingMsgId) {
      await deleteTelegramMessage(env, chatId, loadingMsgId);
    }
  }
}

async function handleTelegramUpdate(update, env) {
  const msg = update && update.message;
  if (!msg || !msg.chat || msg.chat.id === undefined || !msg.text) {
    return;
  }

  const chatId = String(msg.chat.id).trim();
  const allowed = parseIdSet(env.TELEGRAM_CHAT_ID);
  const stockityAllowed = parseIdSet(env.STOCKITY_CHAT_ID);

  if (!allowed.has(chatId) && !stockityAllowed.has(chatId)) {
    console.warn("Unauthorized Telegram chat_id ignored:", chatId);
    return;
  }

  const cmd = normalizeCommand(msg.text);
  if (!cmd) return;

  // Perintah khusus Stockity BTC/USD (privat, hanya untuk STOCKITY_CHAT_ID)
  if (["stockity", "btc", "btcusd", "support"].includes(cmd)) {
    if (!stockityAllowed.has(chatId)) {
      console.warn("Stockity command ignored for non-owner chat_id:", chatId);
      return;
    }
    await handleStockityCommand(chatId, env);
    return;
  }

  if (!allowed.has(chatId)) {
    return;
  }

  let loadingMsgId = null;
  try {
    if (cmd === "start" || cmd === "on") {
      await sendTypingAction(env, chatId);
      loadingMsgId = await sendTelegramMessage(
        env,
        chatId,
        "⏳ <b>Loading...</b>\n" +
          "✅ Sistem <b>XAU/USD &amp; BTC/USD</b> AKTIF (ON 24/7).\n" +
          "Sedang menganalisis <b>H4/H1 → M5 (S&amp;R + S&amp;D)</b>...\n" +
          "<i>Pesan loading ini akan otomatis terhapus saat sinyal terkirim.</i>"
      );
      await setWorkflowEnabled(env, true);
      await dispatchWorkflow(env, true, chatId, loadingMsgId ? String(loadingMsgId) : "");
      return;
    }

    if (["analisa", "analisis", "now", "scan", "cek"].includes(cmd)) {
      await sendTypingAction(env, chatId);
      loadingMsgId = await sendTelegramMessage(
        env,
        chatId,
        "⏳ <b>Loading...</b>\n" +
          "Sedang menganalisis <b>XAU/USD &amp; BTC/USD (H4/H1 → M5 S&amp;R + S&amp;D)</b>...\n" +
          "<i>Pesan loading ini akan otomatis terhapus saat sinyal terkirim.</i>"
      );
      await dispatchWorkflow(env, true, chatId, loadingMsgId ? String(loadingMsgId) : "");
      return;
    }

    if (["off", "stop", "pause"].includes(cmd)) {
      await setWorkflowEnabled(env, false);
      await sendTelegramMessage(
        env,
        chatId,
        "⏸️ <b>Analisis otomatis dijeda (OFF).</b>\n" +
          "Bot tetap siaga 24/7 di Cloudflare. Kirim <code>/on</code> atau <code>/start</code> " +
          "kapan saja untuk mengaktifkan kembali &amp; langsung menerima analisis terbaru."
      );
      return;
    }

    if (["status", "help", "menu"].includes(cmd)) {
      const [wf, lastRun] = await Promise.all([
        getWorkflowState(env),
        getLatestRun(env),
      ]);
      const isActive = wf.state === "active";
      const badge = isActive ? "🟢 ON (Aktif 24/7)" : "⏸️ OFF (Dijeda)";
      const runInfo = lastRun
        ? `#${lastRun.run_number} (${lastRun.conclusion || lastRun.status}) — ${lastRun.created_at}`
        : "Belum ada run";

      const stockityHelp = stockityAllowed.has(chatId)
        ? "\n• <code>/stockity</code> (atau <code>/btc</code>) — Analisa super cepat BTC/USD + Area Support (khusus Anda)"
        : "";

      await sendTelegramMessage(
        env,
        chatId,
        "🤖 <b>STATUS BOT ANALISIS (Cloudflare + GitHub 24/7)</b>\n" +
          "━━━━━━━━━━━━━━━━━━\n" +
          `⚡ <b>Status:</b> ${badge}\n` +
          "🥇 <b>Pair:</b> <code>XAU/USD, BTC/USD</code> (H4/H1 Tren → M5 S&amp;R + S&amp;D)\n" +
          "⏱️ <b>Jadwal Otomatis:</b> Setiap 5 menit (24/7 via Cloudflare Cron)\n" +
          `📊 <b>Run Terakhir:</b> <code>${escapeHtml(runInfo)}</code>\n\n` +
          "<b>Perintah Instan (&lt; 1 detik):</b>\n" +
          "• <code>/start</code> atau <code>/on</code> — Aktifkan 24/7 &amp; langsung analisa\n" +
          "• <code>/analisa</code> — Kirim analisa XAU/USD &amp; BTC/USD sekarang\n" +
          "• <code>/off</code> — Jeda analisa otomatis\n" +
          "• <code>/status</code> — Cek status sistem" +
          stockityHelp
      );
    }
  } catch (err) {
    console.error("Command handling error:", err && err.message ? err.message : err);
    if (loadingMsgId) {
      await deleteTelegramMessage(env, chatId, loadingMsgId);
    }
    await sendTelegramMessage(
      env,
      chatId,
      "⚠️ <b>Gagal memicu GitHub Actions.</b>\n" +
        "Pastikan secret <code>GITHUB_TOKEN</code> (izin <i>Actions: Read and write</i>) sudah terpasang benar di Cloudflare Worker."
    );
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return new Response(
        JSON.stringify({ ok: true, service: "xauusd-stockity-telegram-gateway" }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method === "POST" && url.pathname === "/webhook") {
      if (env.TELEGRAM_WEBHOOK_SECRET) {
        const incomingSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
        if (incomingSecret !== env.TELEGRAM_WEBHOOK_SECRET) {
          return new Response("Forbidden", { status: 403 });
        }
      }

      let update;
      try {
        update = await request.json();
      } catch {
        return new Response("Bad Request", { status: 400 });
      }

      ctx.waitUntil(handleTelegramUpdate(update, env));
      return new Response("OK", { status: 200 });
    }

    return new Response("Not Found", { status: 404 });
  },

  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      (async () => {
        try {
          const wf = await getWorkflowState(env);
          if (wf.state !== "active") {
            console.log("Workflow sedang OFF/disabled; melewati cron dispatch.");
            return;
          }
          await dispatchWorkflow(env, false);
          console.log("Cron Cloudflare berhasil memicu GitHub Actions (force=false).");
        } catch (err) {
          console.error("Scheduled cron error:", err && err.message ? err.message : err);
        }
      })()
    );
  },
};
