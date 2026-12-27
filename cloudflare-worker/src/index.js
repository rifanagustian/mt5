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
    signal: { type: "STRING", enum: ["BUY", "SELL", "WAIT"] },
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

const CRYPTO_PAIR_MAP = {
  btc: { display: "BTC/USD", binance: "BTCUSDT", kraken: "XBTUSD", yahoo: "BTC-USD", digits: 2 },
  btcusd: { display: "BTC/USD", binance: "BTCUSDT", kraken: "XBTUSD", yahoo: "BTC-USD", digits: 2 },
  eth: { display: "ETH/USD", binance: "ETHUSDT", kraken: "ETHUSD", yahoo: "ETH-USD", digits: 2 },
  ethusd: { display: "ETH/USD", binance: "ETHUSDT", kraken: "ETHUSD", yahoo: "ETH-USD", digits: 2 },
  sol: { display: "SOL/USD", binance: "SOLUSDT", kraken: "SOLUSD", yahoo: "SOL-USD", digits: 2 },
  solusd: { display: "SOL/USD", binance: "SOLUSDT", kraken: "SOLUSD", yahoo: "SOL-USD", digits: 2 },
  ltc: { display: "LTC/USD", binance: "LTCUSDT", kraken: "LTCUSD", yahoo: "LTC-USD", digits: 2 },
  ltcusd: { display: "LTC/USD", binance: "LTCUSDT", kraken: "LTCUSD", yahoo: "LTC-USD", digits: 2 },
  bnb: { display: "BNB/USD", binance: "BNBUSDT", kraken: null, yahoo: "BNB-USD", digits: 2 },
  bnbusd: { display: "BNB/USD", binance: "BNBUSDT", kraken: null, yahoo: "BNB-USD", digits: 2 },
  xrp: { display: "XRP/USD", binance: "XRPUSDT", kraken: "XRPUSD", yahoo: "XRP-USD", digits: 4 },
  xrpusd: { display: "XRP/USD", binance: "XRPUSDT", kraken: "XRPUSD", yahoo: "XRP-USD", digits: 4 },
  doge: { display: "DOGE/USD", binance: "DOGEUSDT", kraken: "XDGUSD", yahoo: "DOGE-USD", digits: 5 },
  dogeusd: { display: "DOGE/USD", binance: "DOGEUSDT", kraken: "XDGUSD", yahoo: "DOGE-USD", digits: 5 },
};

const STOCKITY_SYSTEM_INSTRUCTION = `Anda adalah analis cepat Crypto untuk Stockity (chart 1m, kedaluwarsa 5 menit) berbasis Area Support & Resistance (S&R) serta Supply & Demand (S&D) yang sangat disiplin menjaga modal agar menghindari kekalahan.

ATURAN WAJIB:
1. Jika harga dekat/menyentuh Area Support kuat + pantulan jelas + tren M5/M15 mendukung (tidak terjepit Resistance terlalu dekat) -> signal = "BUY" dengan confidence_score 65-90.
2. Jika harga dekat/menyentuh Area Resistance kuat + penolakan jelas + tren M5/M15 mendukung (tidak terjepit Support terlalu dekat) -> signal = "SELL" dengan confidence_score 65-90.
3. Jika pasar sideways/choppy, harga terjepit sempit antara Support dan Resistance, tren M15/M5 konflik, atau sinyal lemah/jelek -> WAJIB set signal = "WAIT" dan confidence_score di bawah 65 (misal 40-62) agar pengguna TIDAK entry dan menghindari kekalahan.
4. Set expiry_minutes = 5 (sesuai kedaluwarsa 5 menit di Stockity).
5. Tulis entry_reason SANGAT SINGKAT (1-2 kalimat padat dalam Bahasa Indonesia), jelaskan dengan jujur alasan Support/Resistance atau kenapa kondisi masih berisiko.`;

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

function roundPrice(num, digits = 2) {
  const factor = Math.pow(10, digits);
  return Math.round(Number(num) * factor) / factor;
}

function resolveCryptoAsset(cmd, rawText) {
  if (CRYPTO_PAIR_MAP[cmd]) {
    return CRYPTO_PAIR_MAP[cmd];
  }
  const parts = String(rawText || "").trim().toLowerCase().split(/\s+/);
  if (parts.length >= 2) {
    const arg = parts[1].replace(/[^a-z0-9]/g, "");
    if (CRYPTO_PAIR_MAP[arg]) {
      return CRYPTO_PAIR_MAP[arg];
    }
  }
  return CRYPTO_PAIR_MAP.btc;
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
// ENGINE SUPER CEPAT STOCKITY CRYPTO (Real-Time langsung di Cloudflare Edge)
// ============================================================================

async function fetchCryptoKlines(asset, interval, limit = 100) {
  // 1. Primary: Binance Vision (global, real-time, <150ms)
  try {
    const url = `https://data-api.binance.vision/api/v3/klines?symbol=${asset.binance}&interval=${interval}&limit=${limit}`;
    const resp = await fetch(url, { headers: { "User-Agent": "xauusd-stockity-worker" } });
    if (resp.ok) {
      const rows = await resp.json();
      if (Array.isArray(rows) && rows.length >= 30) {
        return {
          source: `Binance Real-Time (${asset.binance})`,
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
  if (asset.kraken) {
    try {
      const krakenInterval = interval === "15m" ? 15 : interval === "5m" ? 5 : 1;
      const url = `https://api.kraken.com/0/public/OHLC?pair=${asset.kraken}&interval=${krakenInterval}`;
      const resp = await fetch(url, { headers: { "User-Agent": "xauusd-stockity-worker" } });
      if (resp.ok) {
        const data = await resp.json();
        const pairKey = data.result && Object.keys(data.result).find((k) => k !== "last");
        const rows = pairKey ? data.result[pairKey] : [];
        if (Array.isArray(rows) && rows.length >= 30) {
          return {
            source: `Kraken Real-Time (${asset.display})`,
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
  }

  // 3. Fallback 2: Yahoo Finance Chart API
  const range = interval === "1m" ? "1d" : "5d";
  const yfUrl = `https://query1.finance.yahoo.com/v8/finance/chart/${asset.yahoo}?interval=${interval}&range=${range}`;
  const yfResp = await fetch(yfUrl, { headers: { "User-Agent": "Mozilla/5.0" } });
  if (!yfResp.ok) {
    throw new Error(`Semua feed ${asset.display} gagal (Yahoo HTTP ${yfResp.status})`);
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
    throw new Error(`Data candle ${asset.display} ${interval} terlalu sedikit (${candles.length}).`);
  }
  return { source: `Yahoo Finance (${asset.yahoo})`, candles: candles.slice(-limit) };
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

function clusterPriceLevels(levels, tolerance, digits = 2) {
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
    zone_low: roundPrice(Math.min(...g), digits),
    zone_high: roundPrice(Math.max(...g), digits),
    mid: roundPrice(g.reduce((a, b) => a + b, 0) / g.length, digits),
    touches: g.length,
  }));
}

export function analyzeTimeframeCandles(tfLabel, candles, digits = 2) {
  const closes = candles.map((c) => c.close);
  const last = candles[candles.length - 1];
  const price = roundPrice(last.close, digits);
  const ema9 = roundPrice(calcEma(closes, 9), digits);
  const ema21 = roundPrice(calcEma(closes, 21), digits);
  const ema50 = roundPrice(calcEma(closes, 50), digits);
  const rsi14 = roundPrice(calcRsi14(closes, 14), 2);
  const atrSeries = calcAtrSeries(candles, 14);
  const atr14 = roundPrice(atrSeries[atrSeries.length - 1], digits + 1);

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
  const minTol = Math.pow(10, -digits) * 5;
  const tolerance = Math.max(atr14 * 0.65, minTol);
  const clustered = clusterPriceLevels(pivots, tolerance, digits);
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
      const zLow = roundPrice(base.low, digits);
      const zHigh = roundPrice(Math.max(base.open, base.close), digits);
      const future = candles.slice(i + 2);
      if (!future.some((fc) => fc.close < zLow) && zLow <= price) {
        const tested = future.some((fc) => fc.low <= zHigh);
        demandZones.push({
          zone_low: zLow,
          zone_high: zHigh > zLow ? zHigh : roundPrice(base.high, digits),
          status: tested ? "TESTED" : "FRESH",
          tf: tfLabel,
        });
      }
    }

    const bearMove = Math.max(next1.open - next1.close, next1.open - next2.close);
    if (bearMove >= a * 1.25 && next1.close < base.low) {
      const zHigh = roundPrice(base.high, digits);
      const zLow = roundPrice(Math.min(base.open, base.close), digits);
      const future = candles.slice(i + 2);
      if (!future.some((fc) => fc.close > zHigh) && zHigh >= price) {
        const tested = future.some((fc) => fc.high >= zLow);
        supplyZones.push({
          zone_low: zLow < zHigh ? zLow : roundPrice(base.low, digits),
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
      o: roundPrice(c.open, digits),
      h: roundPrice(c.high, digits),
      l: roundPrice(c.low, digits),
      c: roundPrice(c.close, digits),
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

const STOCKITY_MIN_SAFE_SCORE = 65;
const STOCKITY_COOLDOWN_MINUTES = 10;
const STOCKITY_WATCH_TTL_MINUTES = 60;
const STOCKITY_WATCH_KV_KEY = "stockity_auto_watch";

function formatWibTime(dateObj) {
  // Konversi ke WIB (UTC+7) -> "HH:MM WIB"
  const wib = new Date(dateObj.getTime() + 7 * 60 * 60 * 1000);
  const hh = String(wib.getUTCHours()).padStart(2, "0");
  const mm = String(wib.getUTCMinutes()).padStart(2, "0");
  return `${hh}:${mm} WIB`;
}

export function isStockitySignalSafe(analysis) {
  const score = Math.max(0, Math.min(100, Number((analysis && analysis.confidence_score) || 0)));
  const rawSig = String((analysis && analysis.signal) || "WAIT").toUpperCase();
  return score >= STOCKITY_MIN_SAFE_SCORE && (rawSig === "BUY" || rawSig === "NAIK" || rawSig === "SELL" || rawSig === "TURUN");
}

export function formatStockityMessage(
  analysis,
  m15,
  m5,
  m1,
  feedSource,
  elapsedSec,
  asset = CRYPTO_PAIR_MAP.btc,
  options = {}
) {
  const digits = asset.digits || 2;
  const pairLabel = asset.display || "BTC/USD";
  const score = Math.max(0, Math.min(100, Number(analysis.confidence_score || 0)));
  const rawSig = String(analysis.signal || "WAIT").toUpperCase();
  const isSafe = isStockitySignalSafe(analysis);
  const isAutoAlert = Boolean(options.isAutoAlert);
  const hasAutoWatch = Boolean(options.hasAutoWatch);

  const expiry = 5;
  const now = options.now ? new Date(options.now) : new Date();
  const nextMinute = new Date(Math.ceil(now.getTime() / 60000) * 60000);
  const entryTimeWib = formatWibTime(nextMinute);
  const waitUntilWib = formatWibTime(
    new Date(now.getTime() + STOCKITY_COOLDOWN_MINUTES * 60 * 1000)
  );

  const supportList =
    Array.isArray(analysis.support_areas) && analysis.support_areas.length
      ? analysis.support_areas
      : [
          ...m1.support_zones.map((z) => `${z.zone_low.toFixed(digits)} – ${z.zone_high.toFixed(digits)}`),
          ...m5.support_zones.map((z) => `${z.zone_low.toFixed(digits)} – ${z.zone_high.toFixed(digits)}`),
        ].slice(0, 2);

  const resistanceList =
    Array.isArray(analysis.resistance_areas) && analysis.resistance_areas.length
      ? analysis.resistance_areas
      : [
          ...m1.resistance_zones.map((z) => `${z.zone_low.toFixed(digits)} – ${z.zone_high.toFixed(digits)}`),
          ...m5.resistance_zones.map((z) => `${z.zone_low.toFixed(digits)} – ${z.zone_high.toFixed(digits)}`),
        ].slice(0, 2);

  const supStr = supportList.length ? supportList.slice(0, 2).join(" | ") : "-";
  const resStr = resistanceList.length ? resistanceList.slice(0, 2).join(" | ") : "-";

  // Skenario 1: Sinyal JELEK / LEMAH (< 65 atau WAIT) -> Larang BUY/SELL + tahan 10 menit!
  if (!isSafe) {
    const autoWatchNote = hasAutoWatch
      ? `\n\n🔔 <b>Auto-Pantau AKTIF:</b> Bot akan otomatis cek ulang setelah <code>${waitUntilWib}</code> dan langsung mengirim sinyal BUY/SELL ketika kondisi sudah <b>AMAN (skor ≥ ${STOCKITY_MIN_SAFE_SCORE})</b>.`
      : `\n\nℹ️ <i>Aktifkan KV <code>STOCKITY_STATE</code> di Cloudflare agar bot otomatis mengirim sinyal begitu kondisi sudah aman setelah ${waitUntilWib}.</i>`;

    return (
      `⚡ <b>STOCKITY CRYPTO — ${escapeHtml(pairLabel)} (1m | Exp ${expiry} mnt)</b>\n` +
      `--------------------------\n\n` +
      `⛔ <b>JANGAN BUY MAUPUN SELL!</b>\n` +
      `⏳ <b>Tahan Entry Sampai:</b> <code>${waitUntilWib}</code> (${STOCKITY_COOLDOWN_MINUTES} menit ke depan)\n` +
      `⚠️ <b>Kondisi Sinyal:</b> JELEK / BERISIKO (Skor ${score}/100 — minimal aman ${STOCKITY_MIN_SAFE_SCORE})\n\n` +
      `💵 <b>Harga:</b> <code>${m1.current_price.toFixed(digits)}</code>\n` +
      `🧱 <b>Area Support:</b> <code>${escapeHtml(supStr)}</code>\n` +
      `🚧 <b>Area Resistance:</b> <code>${escapeHtml(resStr)}</code>\n\n` +
      `💡 <b>Alasan:</b> ${escapeHtml(analysis.entry_reason || "Kondisi pasar belum aman / masih rawan false signal.")}` +
      `${autoWatchNote}\n\n` +
      `<i>⚠️ Edukasi/read-only (aset crypto real ${escapeHtml(pairLabel)}, bukan Crypto IDX). ${elapsedSec.toFixed(1)}s.</i>`
    );
  }

  // Skenario 2: Sinyal AMAN & KUAT (skor >= 65) -> Tampilkan BUY/SELL + Jam Entry WIB
  const signal = rawSig === "SELL" || rawSig === "TURUN" ? "SELL" : "BUY";
  const signalLine =
    signal === "BUY"
      ? `🟢 <b>PILIHAN: BUY (NAIK)</b> — <b>${expiry} mnt</b>`
      : `🔴 <b>PILIHAN: SELL (TURUN)</b> — <b>${expiry} mnt</b>`;
  const autoHeader = isAutoAlert
    ? "🔔 <b>KONDISI SUDAH AMAN — SINYAL OTOMATIS!</b>\n"
    : "";

  return (
    `${autoHeader}` +
    `⚡ <b>STOCKITY CRYPTO — ${escapeHtml(pairLabel)} (1m | Exp ${expiry} mnt)</b>\n` +
    `--------------------------\n\n` +
    `🕐 <b>Jam Entry:</b> <code>${entryTimeWib}</code>\n` +
    `${signalLine}\n` +
    `✅ <b>Kekuatan:</b> AMAN &amp; KUAT (${score}/100)\n\n` +
    `💵 <b>Harga:</b> <code>${m1.current_price.toFixed(digits)}</code>\n` +
    `🧱 <b>Area Support:</b> <code>${escapeHtml(supStr)}</code>\n` +
    `🚧 <b>Area Resistance:</b> <code>${escapeHtml(resStr)}</code>\n\n` +
    `💡 <b>Alasan:</b> ${escapeHtml(analysis.entry_reason || "-")}\n\n` +
    `<i>⚠️ Edukasi/read-only (aset crypto real ${escapeHtml(pairLabel)}, bukan Crypto IDX). ${elapsedSec.toFixed(1)}s.</i>`
  );
}

async function runStockityAnalysis(env, asset) {
  const startedAt = Date.now();
  if (!env.GEMINI_API_KEY) {
    throw new Error("Secret GEMINI_API_KEY belum dipasang di Cloudflare Worker.");
  }

  const [raw15, raw5, raw1] = await Promise.all([
    fetchCryptoKlines(asset, "15m", 100),
    fetchCryptoKlines(asset, "5m", 100),
    fetchCryptoKlines(asset, "1m", 100),
  ]);

  const m15 = analyzeTimeframeCandles("M15", raw15.candles, asset.digits);
  const m5 = analyzeTimeframeCandles("M5", raw5.candles, asset.digits);
  const m1 = analyzeTimeframeCandles("M1", raw1.candles, asset.digits);

  const payloadForGemini = {
    pair: asset.display,
    platform: "Stockity Crypto (1m chart, expiry 5 menit, Real Market)",
    current_price: m1.current_price,
    timeframes: { M15: m15, M5: m5, M1: m1 },
  };

  const analysis = await callGeminiStockity(env, payloadForGemini);
  const elapsedSec = (Date.now() - startedAt) / 1000;
  return { analysis, m15, m5, m1, feedSource: raw1.source, elapsedSec };
}

async function saveStockityWatch(env, chatId, assetKey) {
  if (!env.STOCKITY_STATE) return false;
  const nowMs = Date.now();
  const payload = {
    active: true,
    chatId: String(chatId),
    assetKey: String(assetKey || "btc"),
    createdAtMs: nowMs,
    resumeAfterMs: nowMs + STOCKITY_COOLDOWN_MINUTES * 60 * 1000,
    expiresAtMs: nowMs + STOCKITY_WATCH_TTL_MINUTES * 60 * 1000,
  };
  await env.STOCKITY_STATE.put(STOCKITY_WATCH_KV_KEY, JSON.stringify(payload), {
    expirationTtl: STOCKITY_WATCH_TTL_MINUTES * 60 + 300,
  });
  return true;
}

async function clearStockityWatch(env) {
  if (!env.STOCKITY_STATE) return;
  try {
    await env.STOCKITY_STATE.delete(STOCKITY_WATCH_KV_KEY);
  } catch {
    // Abaikan jika kunci sudah terhapus
  }
}

async function checkStockityAutoWatch(env) {
  if (!env.STOCKITY_STATE || !env.GEMINI_API_KEY) return;
  const raw = await env.STOCKITY_STATE.get(STOCKITY_WATCH_KV_KEY);
  if (!raw) return;

  let watch;
  try {
    watch = JSON.parse(raw);
  } catch {
    await clearStockityWatch(env);
    return;
  }

  if (!watch || !watch.active || !watch.chatId) return;

  const nowMs = Date.now();
  // Kedaluwarsa setelah 60 menit jika pasar tetap tidak aman
  if (watch.expiresAtMs && nowMs > watch.expiresAtMs) {
    await clearStockityWatch(env);
    console.log("Stockity auto-watch berakhir setelah 60 menit tanpa sinyal aman.");
    return;
  }

  // Wajib tunggu minimal 10 menit sejak peringatan JANGAN BUY/SELL
  if (watch.resumeAfterMs && nowMs < watch.resumeAfterMs) {
    console.log("Stockity auto-watch masih dalam masa jeda 10 menit.");
    return;
  }

  // Pastikan chatId masih terdaftar di STOCKITY_CHAT_ID
  const stockityAllowed = parseIdSet(env.STOCKITY_CHAT_ID);
  if (!stockityAllowed.has(String(watch.chatId))) {
    await clearStockityWatch(env);
    return;
  }

  const asset = CRYPTO_PAIR_MAP[watch.assetKey] || CRYPTO_PAIR_MAP.btc;
  const { analysis, m15, m5, m1, feedSource, elapsedSec } = await runStockityAnalysis(
    env,
    asset
  );

  if (isStockitySignalSafe(analysis)) {
    const msg = formatStockityMessage(
      analysis,
      m15,
      m5,
      m1,
      feedSource,
      elapsedSec,
      asset,
      { isAutoAlert: true, hasAutoWatch: true }
    );
    await sendTelegramMessage(env, watch.chatId, msg);
    await clearStockityWatch(env);
    console.log("Stockity auto-watch: sinyal AMAN terkirim otomatis ke", watch.chatId);
  } else {
    console.log(
      "Stockity auto-watch: kondisi masih lemah (skor=" +
        analysis.confidence_score +
        "), lanjut pantau diam-diam."
    );
  }
}

async function handleStockityCommand(chatId, env, asset, assetKey = "btc") {
  await sendTypingAction(env, chatId);
  const loadingMsgId = await sendTelegramMessage(
    env,
    chatId,
    `⚡ <b>Loading Stockity ${escapeHtml(asset.display)}...</b>\n` +
      "Mengambil data real-time 1m/5m/15m &amp; mengecek keamanan Area Support/Resistance..."
  );

  try {
    const { analysis, m15, m5, m1, feedSource, elapsedSec } = await runStockityAnalysis(
      env,
      asset
    );

    let hasAutoWatch = false;
    if (!isStockitySignalSafe(analysis)) {
      // Sinyal jelek -> aktifkan jeda 10 menit & pantauan otomatis jika KV terpasang
      hasAutoWatch = await saveStockityWatch(env, chatId, assetKey);
    } else {
      // Sinyal sudah aman -> bersihkan watch lama jika ada
      await clearStockityWatch(env);
    }

    const msg = formatStockityMessage(
      analysis,
      m15,
      m5,
      m1,
      feedSource,
      elapsedSec,
      asset,
      { isAutoAlert: false, hasAutoWatch }
    );

    // Kirim HANYA ke chatId pemilik Stockity, lalu langsung hapus pesan loading
    await sendTelegramMessage(env, chatId, msg);
  } catch (err) {
    console.error("Stockity command error:", err && err.message ? err.message : err);
    await sendTelegramMessage(
      env,
      chatId,
      `⚠️ <b>Gagal menjalankan analisa Stockity ${escapeHtml(asset.display)}.</b>\n` +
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

  // Perintah khusus Stockity Crypto (privat, hanya untuk STOCKITY_CHAT_ID)
  // Contoh: /stockity, /stockity eth, /crypto sol, /btc, /eth, /sol, /ltc, /xrp, /bnb, /doge
  const stockityTriggers = new Set([
    "stockity",
    "crypto",
    "support",
    ...Object.keys(CRYPTO_PAIR_MAP),
  ]);
  if (stockityTriggers.has(cmd)) {
    if (!stockityAllowed.has(chatId)) {
      console.warn("Stockity command ignored for non-owner chat_id:", chatId);
      return;
    }
    const asset = resolveCryptoAsset(cmd, msg.text);
    const assetKey = Object.keys(CRYPTO_PAIR_MAP).find((k) => CRYPTO_PAIR_MAP[k] === asset) || "btc";
    await handleStockityCommand(chatId, env, asset, assetKey);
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
      if (stockityAllowed.has(chatId)) {
        await clearStockityWatch(env);
      }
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
        ? "\n• <code>/stockity</code> (atau <code>/btc</code>, <code>/eth</code>, <code>/sol</code>, <code>/xrp</code>, <code>/ltc</code>) — Analisa super cepat Crypto + Area Support (khusus Anda)"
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
        // 1. Jalankan pemantauan otomatis Stockity (jika sebelumnya mendapat sinyal jelek & lewat 10 menit)
        try {
          await checkStockityAutoWatch(env);
        } catch (err) {
          console.error("Stockity auto-watch cron error:", err && err.message ? err.message : err);
        }

        // 2. Jalankan pemantauan MT5 (XAU/USD & BTC/USD) lewat GitHub Actions jika aktif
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
