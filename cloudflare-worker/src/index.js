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

const STOCKITY_SYSTEM_INSTRUCTION = `Anda adalah analis cepat Crypto untuk Stockity (chart 1m, kedaluwarsa 5 menit) berbasis Area Support & Resistance (S&R), Supply & Demand (S&D), dan momentum tren M15/M5/M1.

ATURAN WAJIB (evaluasi secara objektif, jangan terlalu pasif saat ada tren/pantulan jelas, dan jangan memaksakan entry saat sideways mati):
1. SETUP BUY (NAIK) — set signal = "BUY" & confidence_score 65-90 jika SALAH SATU terpenuhi:
   a) Pantulan Support/Demand: Harga menyentuh/mendekati Area Support atau Demand M1/M5 + muncul tanda pantulan (wick bawah/candle M1 bullish atau RSI <= 38 mulai berbalik naik) dan tren M15/M5 tidak jatuh vertikal tajam.
   b) Ikuti Tren Naik (Bullish Continuation / Breakout): M15 dan M5 searah UPTREND/STRONG_UPTREND + harga memantul naik dari EMA 9/21 atau menembus Resistance dengan momentum naik jelas (RSI 48-75).
2. SETUP SELL (TURUN) — set signal = "SELL" & confidence_score 65-90 jika SALAH SATU terpenuhi:
   a) Penolakan Resistance/Supply: Harga menyentuh/mendekati Area Resistance atau Supply M1/M5 + muncul tanda penolakan (wick atas/candle M1 bearish atau RSI >= 62 mulai berbalik turun) dan tren M15/M5 tidak melonjak vertikal tajam.
   b) Ikuti Tren Turun (Bearish Continuation / Breakdown): M15 dan M5 searah DOWNTREND/STRONG_DOWNTREND + harga tertolak turun dari EMA 9/21 atau menembus Support dengan momentum turun jelas (RSI 25-52).
3. SETUP WAIT (JANGAN ENTRY) — set signal = "WAIT" & confidence_score 40-62 HANYA jika pasar benar-benar sideways/choppy tanpa arah, candle M1 doji bolak-balik, tren M15 vs M5 konflik tanpa pantulan S&R jelas, atau sinyal benar-benar berisiko tinggi.
4. Set expiry_minutes = 5 (sesuai kedaluwarsa 5 menit di Stockity).
5. Tulis entry_reason SANGAT SINGKAT (1-2 kalimat padat Bahasa Indonesia), jelaskan setup S&R / tren M5-M15 atau alasan kenapa masih berisiko.`;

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
    // Bandingkan terhadap titik awal (anchor) cluster agar tidak melebar berantai (chaining)
    if (Math.abs(sorted[i] - lastGroup[0]) <= tolerance) {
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
  // Gunakan candle tertutup untuk indikator & konfirmasi (hindari false wick candle berjalan),
  // sambil tetap membaca harga live terakhir dari candle berjalan.
  const liveLast = candles[candles.length - 1];
  const closed = candles.length > 25 ? candles.slice(0, -1) : candles;
  const lastClosed = closed[closed.length - 1];
  const prevClosed = closed[closed.length - 2] || lastClosed;

  const closes = closed.map((c) => c.close);
  const price = roundPrice(liveLast.close, digits);
  const ema9 = roundPrice(calcEma(closes, 9), digits);
  const ema21 = roundPrice(calcEma(closes, 21), digits);
  const ema50 = roundPrice(calcEma(closes, 50), digits);
  const rsi14 = roundPrice(calcRsi14(closes, 14), 2);
  const atrSeries = calcAtrSeries(closed, 14);
  const atr14 = roundPrice(atrSeries[atrSeries.length - 1], digits + 1);

  // Bollinger Bands (20, 2) pada candle tertutup
  const bbWindow = closes.slice(-20);
  const bbMid = bbWindow.reduce((a, b) => a + b, 0) / bbWindow.length;
  const bbVar = bbWindow.reduce((acc, v) => acc + Math.pow(v - bbMid, 2), 0) / bbWindow.length;
  const bbStd = Math.sqrt(bbVar);
  const bbUpper = roundPrice(bbMid + 2 * bbStd, digits);
  const bbLower = roundPrice(bbMid - 2 * bbStd, digits);

  // Rasio volume candle tertutup terakhir terhadap rata-rata 20 candle sebelumnya
  const volSlice = closed.slice(-21, -1).map((c) => Number(c.volume || 0));
  const avgVol = volSlice.length ? volSlice.reduce((a, b) => a + b, 0) / volSlice.length : 0;
  const lastVol = Number(lastClosed.volume || 0);
  const volumeRatio = avgVol > 0 ? roundPrice(lastVol / avgVol, 2) : 1.0;

  // Deteksi Anti-Spike (candle lonjakan ekstrem > 2.8x ATR pada candle tertutup / berjalan)
  const lastClosedRange = lastClosed.high - lastClosed.low;
  const prevClosedRange = prevClosed.high - prevClosed.low;
  const liveRange = liveLast.high - liveLast.low;
  const safeAtr = Math.max(atr14, Math.pow(10, -digits) * 5);
  const isSpike =
    lastClosedRange > safeAtr * 2.8 ||
    prevClosedRange > safeAtr * 3.0 ||
    liveRange > safeAtr * 2.8;

  let trend = "SIDEWAYS";
  if (price > ema9 && ema9 > ema21 && ema21 > ema50) trend = "STRONG_UPTREND";
  else if (price > ema21 && ema9 > ema21) trend = "UPTREND";
  else if (price < ema9 && ema9 < ema21 && ema21 < ema50) trend = "STRONG_DOWNTREND";
  else if (price < ema21 && ema9 < ema21) trend = "DOWNTREND";

  // Deteksi swing high/low fraktal (window 2) pada candle tertutup untuk clustering S&R
  const w = 2;
  const pivots = [];
  for (let i = w; i < closed.length - w; i++) {
    let isHigh = true;
    let isLow = true;
    for (let j = i - w; j <= i + w; j++) {
      if (j === i) continue;
      if (closed[j].high >= closed[i].high) isHigh = false;
      if (closed[j].low <= closed[i].low) isLow = false;
    }
    if (isHigh) pivots.push(closed[i].high);
    if (isLow) pivots.push(closed[i].low);
  }
  const minTol = Math.pow(10, -digits) * 5;
  const tolerance = Math.max(atr14 * 0.5, minTol);
  const clustered = clusterPriceLevels(pivots, tolerance, digits);
  const supports = clustered
    .filter((z) => z.mid <= price)
    .sort((a, b) => price - a.mid - (price - b.mid))
    .slice(0, 3);
  const resistances = clustered
    .filter((z) => z.mid > price)
    .sort((a, b) => a.mid - price - (b.mid - price))
    .slice(0, 3);

  // Deteksi zona Fresh/Tested Supply & Demand (base + impuls >= 1.25 ATR) pada candle tertutup
  const demandZones = [];
  const supplyZones = [];
  for (let i = 1; i < closed.length - 2; i++) {
    const a = atrSeries[i];
    if (a <= 0) continue;
    const base = closed[i];
    const next1 = closed[i + 1];
    const next2 = closed[i + 2];
    const body = Math.abs(base.close - base.open);
    if (body > a * 0.85) continue;

    const bullMove = Math.max(next1.close - next1.open, next2.close - next1.open);
    if (bullMove >= a * 1.25 && next1.close > base.high) {
      const zLow = roundPrice(base.low, digits);
      const zHigh = roundPrice(Math.max(base.open, base.close), digits);
      const future = closed.slice(i + 2);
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
      const future = closed.slice(i + 2);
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
    last_candle_time: lastClosed.time,
    current_price: price,
    ema_9: ema9,
    ema_21: ema21,
    ema_50: ema50,
    trend,
    rsi_14: rsi14,
    atr_14: atr14,
    bb_upper: bbUpper,
    bb_mid: roundPrice(bbMid, digits),
    bb_lower: bbLower,
    volume_ratio: volumeRatio,
    is_spike: isSpike,
    support_zones: supports,
    resistance_zones: resistances,
    demand_zones: demandZones.slice(0, 2),
    supply_zones: supplyZones.slice(0, 2),
    recent_5_candles: closed.slice(-5).map((c) => ({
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
  const pairName = (summaryObj && summaryObj.pair) || "BTC/USD";
  const prompt =
    `Analisis cepat ${pairName} untuk Stockity (chart 1m, kedaluwarsa 5 menit) fokus pada AREA SUPPORT & RESISTANCE + S&D berikut:\n\n` +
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
    // Jangan ulangi jika kuota habis (429) agar langsung fallback cepat ke mesin algoritmik
    if (resp.status !== 503) break;
  }
  throw new Error(lastErr || "Gagal menghubungi Gemini API.");
}

const USD_NEWS_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json";
const USD_NEWS_WINDOW_MIN = 30; // Tahan sinyal Stockity ±30 menit di sekitar berita merah USD

export function evaluateNewsEventsList(rawItems, nowMs = Date.now(), windowMinutes = USD_NEWS_WINDOW_MIN) {
  if (!Array.isArray(rawItems)) {
    return { safe: true, summary: "Aman (tidak ada rilis merah USD ±30 mnt)", blockingEvent: null, upcomingEvent: null };
  }
  const windowMs = windowMinutes * 60 * 1000;
  let blocking = null;
  let nearestUpcoming = null;
  let minFutureDiff = Infinity;

  for (const item of rawItems) {
    if (!item || typeof item !== "object") continue;
    const country = String(item.country || "").trim().toUpperCase();
    const impact = String(item.impact || "").trim().toLowerCase();
    if (country !== "USD" || impact !== "high") continue;
    const title = String(item.title || "").trim();
    const ts = Date.parse(String(item.date || ""));
    if (!title || !Number.isFinite(ts)) continue;

    const diffMs = ts - nowMs;
    if (Math.abs(diffMs) <= windowMs) {
      blocking = {
        title,
        timeMs: ts,
        timeWib: formatWibTime(new Date(ts)),
        diffMin: Math.round(diffMs / 60000),
      };
      break;
    }
    if (diffMs > windowMs && diffMs <= 6 * 60 * 60 * 1000 && diffMs < minFutureDiff) {
      minFutureDiff = diffMs;
      nearestUpcoming = {
        title,
        timeMs: ts,
        timeWib: formatWibTime(new Date(ts)),
        diffMin: Math.round(diffMs / 60000),
      };
    }
  }

  if (blocking) {
    const timing =
      blocking.diffMin >= 0
        ? `dalam ${blocking.diffMin} menit (${blocking.timeWib})`
        : `${Math.abs(blocking.diffMin)} menit lalu (${blocking.timeWib})`;
    return {
      safe: false,
      summary: `⚠️ ADA BERITA MERAH USD: ${blocking.title} ${timing} — rawan lonjakan ekstrem!`,
      blockingEvent: blocking,
      upcomingEvent: null,
    };
  }

  if (nearestUpcoming) {
    return {
      safe: true,
      summary: `Aman saat ini (berita merah USD berikutnya: ${nearestUpcoming.title} jam ${nearestUpcoming.timeWib})`,
      blockingEvent: null,
      upcomingEvent: nearestUpcoming,
    };
  }

  return {
    safe: true,
    summary: "Aman (tidak ada berita merah USD dalam ±30 menit)",
    blockingEvent: null,
    upcomingEvent: null,
  };
}

async function checkUsdHighImpactNews(nowMs = Date.now()) {
  try {
    const cacheKey = new Request(USD_NEWS_FEED_URL, { method: "GET" });
    let resp = null;
    if (typeof caches !== "undefined" && caches.default) {
      resp = await caches.default.match(cacheKey);
    }
    if (!resp) {
      const liveResp = await fetch(USD_NEWS_FEED_URL, {
        headers: { "User-Agent": "xauusd-stockity-worker/1.0" },
      });
      if (!liveResp.ok) {
        return { safe: true, summary: "Kalender berita sedang tidak terjangkau (filter berita dilewati)", blockingEvent: null, upcomingEvent: null };
      }
      const bodyText = await liveResp.text();
      if (typeof caches !== "undefined" && caches.default) {
        const cachedResp = new Response(bodyText, {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "Cache-Control": "public, max-age=7200",
          },
        });
        await caches.default.put(cacheKey, cachedResp);
      }
      const parsed = JSON.parse(bodyText);
      return evaluateNewsEventsList(parsed, nowMs);
    }
    const parsed = await resp.json();
    return evaluateNewsEventsList(parsed, nowMs);
  } catch (err) {
    console.warn("Gagal memeriksa kalender berita USD:", err && err.message ? err.message : err);
    return { safe: true, summary: "Kalender berita tidak tersedia sementara", blockingEvent: null, upcomingEvent: null };
  }
}

function trendLabelId(trend) {
  switch (trend) {
    case "STRONG_UPTREND":
      return "NAIK KUAT";
    case "UPTREND":
      return "NAIK";
    case "STRONG_DOWNTREND":
      return "TURUN KUAT";
    case "DOWNTREND":
      return "TURUN";
    default:
      return "DATAR (SIDEWAYS)";
  }
}

export function evaluateStockityAlgorithmic(m15, m5, m1, asset = CRYPTO_PAIR_MAP.btc, newsInfo = null) {
  const digits = asset.digits || 2;
  const price = Number(m1.current_price || 0);
  const atr1 = Math.max(Number(m1.atr_14 || 0), Math.pow(10, -digits) * 5);
  const atr5 = Math.max(Number(m5.atr_14 || 0), atr1 * 1.5);
  const nearTol = Math.max(atr1 * 1.15, price * 0.0005);
  const tightWallTol = Math.max(atr1 * 0.55, price * 0.00025);

  const isBullTrend = (t) => t === "UPTREND" || t === "STRONG_UPTREND";
  const isBearTrend = (t) => t === "DOWNTREND" || t === "STRONG_DOWNTREND";
  const isStrongBull = (t) => t === "STRONG_UPTREND";
  const isStrongBear = (t) => t === "STRONG_DOWNTREND";

  const supZones = [
    ...(m1.support_zones || []),
    ...(m1.demand_zones || []),
    ...(m5.support_zones || []),
    ...(m5.demand_zones || []),
  ];
  const resZones = [
    ...(m1.resistance_zones || []),
    ...(m1.supply_zones || []),
    ...(m5.resistance_zones || []),
    ...(m5.supply_zones || []),
  ];

  const distToZone = (z) => {
    if (price >= z.zone_low && price <= z.zone_high) return 0;
    return Math.min(Math.abs(price - z.zone_low), Math.abs(price - z.zone_high));
  };

  let minSupDist = Infinity;
  let nearestSup = null;
  for (const z of supZones) {
    const d = distToZone(z);
    if (d < minSupDist) {
      minSupDist = d;
      nearestSup = z;
    }
  }

  let minResDist = Infinity;
  let nearestRes = null;
  for (const z of resZones) {
    const d = distToZone(z);
    if (d < minResDist) {
      minResDist = d;
      nearestRes = z;
    }
  }

  const nearSupport = minSupDist <= nearTol;
  const nearResistance = minResDist <= nearTol;
  const trappedBetweenWalls = minSupDist <= tightWallTol && minResDist <= tightWallTol;

  const candles = m1.recent_5_candles || [];
  const last = candles[candles.length - 1] || { o: price, h: price, l: price, c: price };
  const prev = candles[candles.length - 2] || last;
  const range = Math.max(last.h - last.l, Math.pow(10, -digits));
  const body = Math.abs(last.c - last.o);
  const lowerWick = Math.min(last.o, last.c) - last.l;
  const upperWick = last.h - Math.max(last.o, last.c);

  const bullClose = last.c > last.o;
  const bearClose = last.c < last.o;
  const bullRejection =
    (lowerWick >= range * 0.4 && last.c >= last.l + range * 0.55) ||
    (bullClose && prev.c < prev.o && last.c >= prev.o && body >= atr1 * 0.35);
  const bearRejection =
    (upperWick >= range * 0.4 && last.c <= last.h - range * 0.55) ||
    (bearClose && prev.c > prev.o && last.c <= prev.o && body >= atr1 * 0.35);

  const rsi1 = Number(m1.rsi_14 || 50);
  const rsi5 = Number(m5.rsi_14 || 50);
  const volRatio = Number(m1.volume_ratio || 1.0);
  const bbLower = Number(m1.bb_lower || 0);
  const bbUpper = Number(m1.bb_upper || 0);

  const supportAreas = [
    ...(m1.support_zones || []).map((z) => formatZoneRange(z, digits)),
    ...(m5.support_zones || []).map((z) => formatZoneRange(z, digits)),
  ].slice(0, 2);
  const resistanceAreas = [
    ...(m1.resistance_zones || []).map((z) => formatZoneRange(z, digits)),
    ...(m5.resistance_zones || []).map((z) => formatZoneRange(z, digits)),
  ].slice(0, 2);

  const newsStatus = newsInfo || {
    safe: true,
    summary: "Aman (tidak ada berita merah USD dalam ±30 menit)",
  };

  // Susun detail kondisi pasar yang transparan agar alasan selalu sangat jelas dibaca
  const supDistTxt =
    nearestSup && Number.isFinite(minSupDist)
      ? `${nearestSup.zone_low.toFixed(digits)}–${nearestSup.zone_high.toFixed(digits)} (jarak ${minSupDist.toFixed(digits)})`
      : "belum terbentuk dekat harga";
  const resDistTxt =
    nearestRes && Number.isFinite(minResDist)
      ? `${nearestRes.zone_low.toFixed(digits)}–${nearestRes.zone_high.toFixed(digits)} (jarak ${minResDist.toFixed(digits)})`
      : "belum terbentuk dekat harga";
  const bbStatus =
    bbLower > 0 && last.l <= bbLower
      ? "menyentuh pita bawah BB(20,2)"
      : bbUpper > 0 && last.h >= bbUpper
        ? "menyentuh pita atas BB(20,2)"
        : "di dalam pita BB(20,2)";
  const rsiStatus =
    rsi1 <= 35 ? "jenuh jual/oversold" : rsi1 >= 65 ? "jenuh beli/overbought" : "netral";
  const candleDesc = bullRejection
    ? "Penolakan Bullish (Pin Bar/Engulfing)"
    : bearRejection
      ? "Penolakan Bearish (Pin Bar/Engulfing)"
      : bullClose
        ? "Hijau (naik tipis, belum ada penolakan kuat)"
        : bearClose
          ? "Merah (turun tipis, belum ada penolakan kuat)"
          : "Doji/ragu-ragu";

  const buildDetailedReason = (conclusionLine) =>
    `\n• Tren: M15 ${trendLabelId(m15.trend)} | M5 ${trendLabelId(m5.trend)}` +
    `\n• Posisi S&R & BB: Support terdekat ${supDistTxt}; Resistance terdekat ${resDistTxt}; harga ${bbStatus}.` +
    `\n• M1 (Candle Tutup): RSI ${rsi1.toFixed(0)} (${rsiStatus}) | Volume ${volRatio.toFixed(1)}x | ${candleDesc}.` +
    `\n• Berita USD: ${newsStatus.summary}.` +
    `\n• Kesimpulan: ${conclusionLine}`;

  // Filter Berita Ekonomi Merah USD (±30 menit): tahan entry agar tidak terkena whipsaw news
  if (newsStatus && newsStatus.safe === false) {
    return {
      signal: "WAIT",
      confidence_score: 40,
      expiry_minutes: 5,
      entry_zone: "-",
      support_areas: supportAreas,
      resistance_areas: resistanceAreas,
      entry_reason: buildDetailedReason(
        "Entry ditahan sementara karena berdekatan dengan rilis berita merah USD yang berisiko memicu lonjakan acak pada BTC/USD."
      ),
      risk_warning: "Hindari entry ±30 menit di sekitar berita merah USD (CPI/NFP/FOMC/PPI).",
    };
  }

  // Filter Anti-Spike: blokir entry saat terjadi lonjakan candle ekstrem (> 2.8x ATR M1)
  if (m1.is_spike) {
    return {
      signal: "WAIT",
      confidence_score: 45,
      expiry_minutes: 5,
      entry_zone: "-",
      support_areas: supportAreas,
      resistance_areas: resistanceAreas,
      entry_reason: buildDetailedReason(
        "Filter Anti-Spike aktif karena muncul candle ekstrem (> 2.8x ATR M1) yang rawan berbalik mendadak; tunggu 2–3 candle tenang."
      ),
      risk_warning: "Hindari entry saat volatilitas spike mendadak.",
    };
  }

  let buyScore = 36;
  let sellScore = 36;
  const buyReasons = [];
  const sellReasons = [];

  // 1. Keselarasan Tren M15 & M5
  if (isBullTrend(m15.trend) && isBullTrend(m5.trend)) {
    buyScore += isStrongBull(m15.trend) || isStrongBull(m5.trend) ? 24 : 18;
    sellScore -= 12;
    buyReasons.push("tren M15 & M5 searah naik");
  } else if (isBearTrend(m15.trend) && isBearTrend(m5.trend)) {
    sellScore += isStrongBear(m15.trend) || isStrongBear(m5.trend) ? 24 : 18;
    buyScore -= 12;
    sellReasons.push("tren M15 & M5 searah turun");
  } else if (isBullTrend(m5.trend) && m15.trend === "SIDEWAYS") {
    buyScore += 10;
    buyReasons.push("tren M5 cenderung naik");
  } else if (isBearTrend(m5.trend) && m15.trend === "SIDEWAYS") {
    sellScore += 10;
    sellReasons.push("tren M5 cenderung turun");
  } else if (
    (isBullTrend(m15.trend) && isBearTrend(m5.trend)) ||
    (isBearTrend(m15.trend) && isBullTrend(m5.trend))
  ) {
    buyScore -= 8;
    sellScore -= 8;
  }

  // 2. Area Support / Demand + Bollinger Bands bawah + Volume untuk BUY (candle M1 tertutup)
  if (nearSupport && !isStrongBear(m5.trend)) {
    buyScore += 16;
    buyReasons.push("harga menyentuh/mendekati Area Support");
    if (bullRejection || bullClose) {
      buyScore += bullRejection ? 12 : 6;
      buyReasons.push(
        bullRejection
          ? "candle M1 tertutup membentuk penolakan bullish"
          : "candle M1 tertutup naik"
      );
    }
  }
  if (bbLower > 0 && last.l <= bbLower && bullClose && !isStrongBear(m5.trend)) {
    buyScore += 10;
    buyReasons.push("pantulan pita bawah Bollinger Bands (20,2)");
  }
  if (volRatio >= 1.25 && (bullRejection || bullClose) && (nearSupport || (bbLower > 0 && last.l <= bbLower))) {
    buyScore += 6;
    buyReasons.push(`didukung volume penolakan (${volRatio.toFixed(1)}x)`);
  }
  if (rsi1 <= 35 && bullClose && !isStrongBear(m5.trend)) {
    buyScore += 8;
    buyReasons.push(`RSI M1 oversold (${rsi1.toFixed(0)}) mulai memantul`);
  }
  // Pullback EMA 9/21 searah tren naik
  if (
    isBullTrend(m15.trend) &&
    isBullTrend(m5.trend) &&
    price >= m1.ema_21 - atr1 * 0.5 &&
    bullClose &&
    rsi1 >= 46 &&
    rsi1 <= 72 &&
    rsi5 <= 74
  ) {
    buyScore += 14;
    buyReasons.push("momentum pullback EMA M1 searah tren naik");
  }

  // 3. Area Resistance / Supply + Bollinger Bands atas + Volume untuk SELL (candle M1 tertutup)
  if (nearResistance && !isStrongBull(m5.trend)) {
    sellScore += 16;
    sellReasons.push("harga menyentuh/mendekati Area Resistance");
    if (bearRejection || bearClose) {
      sellScore += bearRejection ? 12 : 6;
      sellReasons.push(
        bearRejection
          ? "candle M1 tertutup membentuk penolakan bearish"
          : "candle M1 tertutup turun"
      );
    }
  }
  if (bbUpper > 0 && last.h >= bbUpper && bearClose && !isStrongBull(m5.trend)) {
    sellScore += 10;
    sellReasons.push("penolakan pita atas Bollinger Bands (20,2)");
  }
  if (volRatio >= 1.25 && (bearRejection || bearClose) && (nearResistance || (bbUpper > 0 && last.h >= bbUpper))) {
    sellScore += 6;
    sellReasons.push(`didukung volume penolakan (${volRatio.toFixed(1)}x)`);
  }
  if (rsi1 >= 65 && bearClose && !isStrongBull(m5.trend)) {
    sellScore += 8;
    sellReasons.push(`RSI M1 overbought (${rsi1.toFixed(0)}) mulai berbalik turun`);
  }
  // Pullback EMA 9/21 searah tren turun
  if (
    isBearTrend(m15.trend) &&
    isBearTrend(m5.trend) &&
    price <= m1.ema_21 + atr1 * 0.5 &&
    bearClose &&
    rsi1 >= 28 &&
    rsi1 <= 54 &&
    rsi5 >= 26
  ) {
    sellScore += 14;
    sellReasons.push("momentum pullback EMA M1 searah tren turun");
  }

  // 4. Penalti kondisi terjepit / sideways mati / volatilitas terlalu kecil
  const isDeadSideways =
    m15.trend === "SIDEWAYS" && m5.trend === "SIDEWAYS" && !bullRejection && !bearRejection;
  if (trappedBetweenWalls) {
    buyScore -= 16;
    sellScore -= 16;
  }
  if (isDeadSideways) {
    buyScore -= 12;
    sellScore -= 12;
  }
  if (atr1 <= atr5 * 0.12 && body < atr1 * 0.25) {
    buyScore -= 8;
    sellScore -= 8;
  }

  buyScore = Math.max(35, Math.min(92, Math.round(buyScore)));
  sellScore = Math.max(35, Math.min(92, Math.round(sellScore)));

  if (buyScore >= STOCKITY_MIN_SAFE_SCORE && buyScore >= sellScore + 6) {
    const zoneStr = nearestSup ? formatZoneRange(nearestSup, digits) : price.toFixed(digits);
    const core = buyReasons.length ? buyReasons.slice(0, 3).join(", ") : "struktur bullish mendukung";
    return {
      signal: "BUY",
      confidence_score: buyScore,
      expiry_minutes: 5,
      entry_zone: zoneStr,
      support_areas: supportAreas,
      resistance_areas: resistanceAreas,
      entry_reason: buildDetailedReason(
        `Peluang BUY (NAIK) 5 menit valid karena ${core}.`
      ),
      risk_warning: "Tetap jaga ukuran modal dan disiplin expiry 5 menit.",
    };
  }

  if (sellScore >= STOCKITY_MIN_SAFE_SCORE && sellScore >= buyScore + 6) {
    const zoneStr = nearestRes ? formatZoneRange(nearestRes, digits) : price.toFixed(digits);
    const core = sellReasons.length ? sellReasons.slice(0, 3).join(", ") : "struktur bearish mendukung";
    return {
      signal: "SELL",
      confidence_score: sellScore,
      expiry_minutes: 5,
      entry_zone: zoneStr,
      support_areas: supportAreas,
      resistance_areas: resistanceAreas,
      entry_reason: buildDetailedReason(
        `Peluang SELL (TURUN) 5 menit valid karena ${core}.`
      ),
      risk_warning: "Tetap jaga ukuran modal dan disiplin expiry 5 menit.",
    };
  }

  const weakScore = Math.min(62, Math.max(42, Math.max(buyScore, sellScore)));
  let waitConclusion =
    "Belum ada konfluensi kuat antara tren M5/M15 dan pantulan candle M1; tunggu harga menyentuh Support/Resistance dengan penolakan jelas.";
  if (trappedBetweenWalls && nearestSup && nearestRes) {
    waitConclusion = `Harga terjepit sempit antara Support (${nearestSup.zone_high.toFixed(digits)}) dan Resistance (${nearestRes.zone_low.toFixed(digits)}), ruang gerak terlalu kecil untuk expiry 5 menit. Tunggu breakout bersih di atas ${nearestRes.zone_high.toFixed(digits)} atau di bawah ${nearestSup.zone_low.toFixed(digits)}.`;
  } else if (
    (isBullTrend(m15.trend) && isBearTrend(m5.trend)) ||
    (isBearTrend(m15.trend) && isBullTrend(m5.trend))
  ) {
    waitConclusion =
      "Arah tren M15 dan M5 sedang berlawanan sehingga rawan false signal; tunggu keduanya searah atau muncul penolakan kuat di batas S&R.";
  }

  return {
    signal: "WAIT",
    confidence_score: weakScore,
    expiry_minutes: 5,
    entry_zone: "-",
    support_areas: supportAreas,
    resistance_areas: resistanceAreas,
    entry_reason: buildDetailedReason(waitConclusion),
    risk_warning: "Hindari entry saat sinyal lemah/sideways untuk menjaga modal.",
  };
}

const STOCKITY_MIN_SAFE_SCORE = 65;
const STOCKITY_AUTO_EXCELLENT_SCORE = 78; // Kirim otomatis HANYA jika rekomendasi A+ SANGAT BAGUS (skor >= 78)
const STOCKITY_SIGNAL_COOLDOWN_MS = 15 * 60 * 1000; // Anti-spam: jeda minimal 15 menit antar sinyal otomatis
const STOCKITY_SAME_ZONE_COOLDOWN_MS = 30 * 60 * 1000; // Blokir sinyal arah & area harga sama selama 30 menit
const STOCKITY_GEMINI_MANUAL_COOLDOWN_MS = 10 * 60 * 1000; // Jika STOCKITY_USE_GEMINI=true, max 1 panggilan AI tiap 10 mnt
const STOCKITY_KV_HEARTBEAT_MS = 15 * 60 * 1000; // Simpan status heartbeat max tiap 15 menit (hemat kuota tulis KV)
const STOCKITY_WATCH_KV_KEY = "stockity_auto_watch";

function formatWibTime(dateObj) {
  // Konversi ke WIB (UTC+7) -> "HH:MM WIB"
  const wib = new Date(dateObj.getTime() + 7 * 60 * 60 * 1000);
  const hh = String(wib.getUTCHours()).padStart(2, "0");
  const mm = String(wib.getUTCMinutes()).padStart(2, "0");
  return `${hh}:${mm} WIB`;
}

export function isStockitySignalSafe(analysis, minScore = STOCKITY_MIN_SAFE_SCORE) {
  const score = Math.max(0, Math.min(100, Number((analysis && analysis.confidence_score) || 0)));
  const rawSig = String((analysis && analysis.signal) || "WAIT").toUpperCase();
  return score >= minScore && (rawSig === "BUY" || rawSig === "NAIK" || rawSig === "SELL" || rawSig === "TURUN");
}

function formatZoneRange(z, digits) {
  const lo = z.zone_low.toFixed(digits);
  const hi = z.zone_high.toFixed(digits);
  return lo === hi ? lo : `${lo} – ${hi}`;
}

function cleanZoneText(rawText) {
  const txt = String(rawText || "").trim();
  const match = txt.match(/^([0-9]+(?:\.[0-9]+)?)\s*[-–—]\s*([0-9]+(?:\.[0-9]+)?)$/);
  if (match && Number(match[1]) === Number(match[2])) {
    return match[1];
  }
  return txt;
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

  const supportList = (
    Array.isArray(analysis.support_areas) && analysis.support_areas.length
      ? analysis.support_areas.map(cleanZoneText)
      : [
          ...m1.support_zones.map((z) => formatZoneRange(z, digits)),
          ...m5.support_zones.map((z) => formatZoneRange(z, digits)),
        ]
  ).slice(0, 2);

  const resistanceList = (
    Array.isArray(analysis.resistance_areas) && analysis.resistance_areas.length
      ? analysis.resistance_areas.map(cleanZoneText)
      : [
          ...m1.resistance_zones.map((z) => formatZoneRange(z, digits)),
          ...m5.resistance_zones.map((z) => formatZoneRange(z, digits)),
        ]
  ).slice(0, 2);

  const supStr = supportList.length ? supportList.slice(0, 2).join(" | ") : "-";
  const resStr = resistanceList.length ? resistanceList.slice(0, 2).join(" | ") : "-";

  // Skenario 1: Sinyal JELEK / LEMAH (< 65 atau WAIT) -> Larang BUY/SELL + tunggu sinyal sangat bagus otomatis
  if (!isSafe) {
    const autoWatchNote = hasAutoWatch
      ? `\n\n🔔 <b>Auto-Pantau 24/7 AKTIF:</b> Jangan entry dulu ya — nanti begitu ada rekomendasi sinyal <b>SANGAT BAGUS (skor ≥ ${STOCKITY_AUTO_EXCELLENT_SCORE})</b>, saya akan langsung mengirimkannya otomatis ke sini.`
      : `\n\nℹ️ <i>Pastikan <code>STOCKITY_CHAT_ID</code> &amp; KV <code>STOCKITY_STATE</code> aktif di Cloudflare agar sinyal sangat bagus langsung terkirim otomatis.</i>`;

    return (
      `⚡ <b>STOCKITY CRYPTO — ${escapeHtml(pairLabel)} (1m | Exp ${expiry} mnt)</b>\n` +
      `--------------------------\n\n` +
      `⛔ <b>JANGAN BUY MAUPUN SELL!</b>\n` +
      `⚠️ <b>Kondisi Sinyal:</b> JELEK / BERISIKO (Skor ${score}/100 — minimal aman ${STOCKITY_MIN_SAFE_SCORE})\n\n` +
      `💵 <b>Harga:</b> <code>${m1.current_price.toFixed(digits)}</code>\n` +
      `🧱 <b>Area Support:</b> <code>${escapeHtml(supStr)}</code>\n` +
      `🚧 <b>Area Resistance:</b> <code>${escapeHtml(resStr)}</code>\n\n` +
      `💡 <b>Alasan &amp; Detail Analisa:</b>${escapeHtml(analysis.entry_reason || "\n• Kondisi pasar belum aman / masih rawan false signal.")}` +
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
    ? "🔥 <b>REKOMENDASI SANGAT BAGUS — SINYAL OTOMATIS!</b>\n"
    : "";
  const strengthLabel =
    score >= STOCKITY_AUTO_EXCELLENT_SCORE
      ? `🔥 SANGAT BAGUS (${score}/100)`
      : `✅ AMAN &amp; KUAT (${score}/100)`;

  return (
    `${autoHeader}` +
    `⚡ <b>STOCKITY CRYPTO — ${escapeHtml(pairLabel)} (1m | Exp ${expiry} mnt)</b>\n` +
    `--------------------------\n\n` +
    `🕐 <b>Jam Entry:</b> <code>${entryTimeWib}</code>\n` +
    `${signalLine}\n` +
    `<b>Kekuatan:</b> ${strengthLabel}\n\n` +
    `💵 <b>Harga:</b> <code>${m1.current_price.toFixed(digits)}</code>\n` +
    `🧱 <b>Area Support:</b> <code>${escapeHtml(supStr)}</code>\n` +
    `🚧 <b>Area Resistance:</b> <code>${escapeHtml(resStr)}</code>\n\n` +
    `💡 <b>Alasan &amp; Detail Analisa:</b>${escapeHtml(analysis.entry_reason || "\n• -")}\n\n` +
    `<i>⚠️ Edukasi/read-only (aset crypto real ${escapeHtml(pairLabel)}, bukan Crypto IDX). ${elapsedSec.toFixed(1)}s.</i>`
  );
}

export function isPriceNearSupportOrResistance(m1, m5) {
  const price = Number(m1 && m1.current_price);
  if (!Number.isFinite(price) || price <= 0) return false;
  const atr = Math.max(Number(m1.atr_14 || 0), Number((m5 && m5.atr_14) || 0) * 0.4);
  const threshold = Math.max(atr * 1.2, price * 0.0006);

  const zones = [
    ...(m1.support_zones || []),
    ...(m1.resistance_zones || []),
    ...(m1.demand_zones || []),
    ...(m1.supply_zones || []),
    ...((m5 && m5.support_zones) || []),
    ...((m5 && m5.resistance_zones) || []),
    ...((m5 && m5.demand_zones) || []),
    ...((m5 && m5.supply_zones) || []),
  ];

  for (const z of zones) {
    const lo = Number(z.zone_low);
    const hi = Number(z.zone_high);
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) continue;
    // Harga berada di dalam zona atau mendekati batas zona <= threshold
    if (price >= lo - threshold && price <= hi + threshold) {
      return true;
    }
  }
  return false;
}

export function hasStockitySetupCandidate(m1, m5, m15) {
  // 1. Harga mendekati/menyentuh Area Support/Resistance atau S&D (M1/M5)
  if (isPriceNearSupportOrResistance(m1, m5)) return true;

  // 2. Tren M15 & M5 searah kuat (peluang follow-trend / pullback EMA / breakout)
  const isBull = (t) => t === "UPTREND" || t === "STRONG_UPTREND";
  const isBear = (t) => t === "DOWNTREND" || t === "STRONG_DOWNTREND";
  if (m5 && m15) {
    if ((isBull(m5.trend) && isBull(m15.trend)) || (isBear(m5.trend) && isBear(m15.trend))) {
      return true;
    }
  }

  // 3. Kondisi RSI M1 ekstrem (peluang pantulan oversold / penolakan overbought)
  const rsi1 = Number((m1 && m1.rsi_14) || 50);
  if (rsi1 <= 36 || rsi1 >= 64) return true;

  return false;
}

async function fetchStockityMarketData(asset) {
  const [raw15, raw5, raw1] = await Promise.all([
    fetchCryptoKlines(asset, "15m", 100),
    fetchCryptoKlines(asset, "5m", 100),
    fetchCryptoKlines(asset, "1m", 100),
  ]);

  const m15 = analyzeTimeframeCandles("M15", raw15.candles, asset.digits);
  const m5 = analyzeTimeframeCandles("M5", raw5.candles, asset.digits);
  const m1 = analyzeTimeframeCandles("M1", raw1.candles, asset.digits);
  return { m15, m5, m1, feedSource: raw1.source };
}

async function runStockityAnalysis(env, asset, preloaded = null, options = {}) {
  const startedAt = Date.now();
  const useGemini = Boolean(options.useGemini) && Boolean(env.GEMINI_API_KEY);
  const [marketData, newsInfo] = await Promise.all([
    preloaded ? Promise.resolve(preloaded) : fetchStockityMarketData(asset),
    checkUsdHighImpactNews(startedAt),
  ]);
  const { m15, m5, m1, feedSource } = marketData;

  let analysis = null;
  if (useGemini && newsInfo.safe) {
    const payloadForGemini = {
      pair: asset.display,
      platform: "Stockity Crypto (1m chart, expiry 5 menit, Real Market)",
      current_price: m1.current_price,
      usd_news_status: newsInfo.summary,
      timeframes: { M15: m15, M5: m5, M1: m1 },
    };
    try {
      analysis = await callGeminiStockity(env, payloadForGemini);
    } catch (err) {
      // Jika kuota Gemini habis (HTTP 429) atau gangguan sementara -> fallback instan ke mesin algoritmik (tanpa error!)
      console.warn(
        "Gemini Stockity fallback ke mesin algoritmik:",
        err && err.message ? err.message : err
      );
      analysis = null;
    }
  }

  if (!analysis) {
    analysis = evaluateStockityAlgorithmic(m15, m5, m1, asset, newsInfo);
  }

  const elapsedSec = (Date.now() - startedAt) / 1000;
  return { analysis, m15, m5, m1, feedSource, elapsedSec, newsInfo };
}

async function loadStockityState(env) {
  if (!env.STOCKITY_STATE) return null;
  try {
    const raw = await env.STOCKITY_STATE.get(STOCKITY_WATCH_KV_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

async function saveStockityState(env, state) {
  if (!env.STOCKITY_STATE) return false;
  await env.STOCKITY_STATE.put(STOCKITY_WATCH_KV_KEY, JSON.stringify(state));
  return true;
}

async function saveStockityWatch(env, chatId, assetKey, extra = {}) {
  const prev = (await loadStockityState(env)) || {};
  const payload = {
    active: true,
    chatId: String(chatId),
    assetKey: String(assetKey || prev.assetKey || "btc"),
    lastSignalSentAtMs: prev.lastSignalSentAtMs || 0,
    lastGeminiCheckAtMs: prev.lastGeminiCheckAtMs || 0,
    updatedAtMs: Date.now(),
    ...extra,
  };
  return await saveStockityState(env, payload);
}

async function pauseStockityWatch(env, chatId) {
  const prev = (await loadStockityState(env)) || {};
  const payload = {
    ...prev,
    active: false,
    chatId: String(chatId || prev.chatId || ""),
    assetKey: String(prev.assetKey || "btc"),
    updatedAtMs: Date.now(),
  };
  return await saveStockityState(env, payload);
}

export function isStockityDuplicateSignal(state, signalDir, currentPrice, atrM5, nowMs) {
  if (!state || !state.lastSignalSentAtMs) return false;
  const elapsed = nowMs - Number(state.lastSignalSentAtMs || 0);
  // 1. Cooldown keras minimal 15 menit antar sinyal otomatis apa pun
  if (elapsed < STOCKITY_SIGNAL_COOLDOWN_MS) {
    return true;
  }
  // 2. Jika arah sama (BUY->BUY atau SELL->SELL) di area harga yang hampir sama dalam 30 menit -> cegah spam
  const prevDir = String(state.lastAutoSignal || "").toUpperCase();
  const prevPrice = Number(state.lastSignalPrice || 0);
  if (
    elapsed < STOCKITY_SAME_ZONE_COOLDOWN_MS &&
    prevDir === String(signalDir || "").toUpperCase() &&
    prevPrice > 0
  ) {
    const minMove = Math.max(Number(atrM5 || 0) * 1.5, currentPrice * 0.0015);
    if (Math.abs(currentPrice - prevPrice) < minMove) {
      return true;
    }
  }
  return false;
}

export function gradeStockityOutcome(signal, entryPrice, exitPrice) {
  const sig = String(signal || "").toUpperCase();
  const diff = Number(exitPrice) - Number(entryPrice);
  if (Math.abs(diff) < 1e-9) return { result: "DRAW", diff: 0 };
  if (sig === "BUY" || sig === "NAIK") {
    return { result: diff > 0 ? "WIN" : "LOSS", diff };
  }
  return { result: diff < 0 ? "WIN" : "LOSS", diff };
}

export function formatStockityOutcomeMessage(pending, exitPrice, outcome, stats) {
  const digits = pending.digits || 2;
  const icon = outcome.result === "WIN" ? "✅" : outcome.result === "LOSS" ? "❌" : "⚪";
  const label =
    outcome.result === "WIN"
      ? "WIN (PROFIT)"
      : outcome.result === "LOSS"
        ? "LOSS"
        : "DRAW (SERI)";
  const sign = outcome.diff > 0 ? "+" : "";
  const totalDecided = (stats.wins || 0) + (stats.losses || 0);
  const winRate = totalDecided > 0 ? ((stats.wins / totalDecided) * 100).toFixed(1) : "0.0";

  return (
    `${icon} <b>HASIL STOCKITY (5 mnt) — ${escapeHtml(pending.pairLabel)}</b>\n` +
    `━━━━━━━━━━━━━━━━━━\n` +
    `📌 <b>Sinyal:</b> ${escapeHtml(pending.signal)} (Skor ${pending.score}/100)\n` +
    `💵 <b>Entry:</b> <code>${Number(pending.entryPrice).toFixed(digits)}</code> → <b>Tutup:</b> <code>${Number(exitPrice).toFixed(digits)}</code> (${sign}${outcome.diff.toFixed(digits)})\n` +
    `🏆 <b>Hasil:</b> <b>${label}</b>\n` +
    `📊 <b>Win Rate Total:</b> <code>${winRate}%</code> (${stats.wins}W / ${stats.losses}L${stats.draws ? ` / ${stats.draws}D` : ""} | ${stats.total} sinyal)`
  );
}

export function formatStockityStatsMessage(state) {
  const stats = (state && state.stats) || { total: 0, wins: 0, losses: 0, draws: 0, recent: [] };
  const decided = (stats.wins || 0) + (stats.losses || 0);
  const winRate = decided > 0 ? ((stats.wins / decided) * 100).toFixed(1) : "0.0";
  const pending = state && state.pendingEval;
  const pendingLine = pending
    ? `\n⏳ <b>Sedang Berjalan:</b> ${escapeHtml(pending.pairLabel)} ${escapeHtml(pending.signal)} @ <code>${Number(pending.entryPrice).toFixed(pending.digits || 2)}</code> (tutup ${formatWibTime(new Date(pending.expiryTimeMs))})\n`
    : "";

  const recentList = Array.isArray(stats.recent) ? stats.recent.slice(0, 7) : [];
  const recentBlock = recentList.length
    ? "\n<b>Riwayat Terakhir:</b>\n" +
      recentList
        .map((r) => {
          const ic = r.result === "WIN" ? "✅" : r.result === "LOSS" ? "❌" : "⚪";
          return `${ic} ${escapeHtml(r.timeWib)} | ${escapeHtml(r.pair)} ${escapeHtml(r.signal)} (${r.score}) → <b>${r.result}</b>`;
        })
        .join("\n")
    : "\n<i>Belum ada sinyal selesai dievaluasi.</i>";

  return (
    "📈 <b>STATISTIK &amp; WIN RATE STOCKITY (PRIVAT)</b>\n" +
    "━━━━━━━━━━━━━━━━━━\n" +
    `🏆 <b>Win Rate:</b> <code>${winRate}%</code>\n` +
    `✅ <b>WIN:</b> ${stats.wins || 0} | ❌ <b>LOSS:</b> ${stats.losses || 0} | ⚪ <b>DRAW:</b> ${stats.draws || 0}\n` +
    `📊 <b>Total Dievaluasi:</b> ${stats.total || 0} sinyal` +
    `${pendingLine}${recentBlock}`
  );
}

async function resolveExpiryExitPrice(asset, expiryTimeMs) {
  const raw1 = await fetchCryptoKlines(asset, "1m", 30);
  const candles = raw1.candles || [];
  if (!candles.length) {
    throw new Error("Candle 1m kosong saat evaluasi hasil 5 menit.");
  }
  // Cari candle 1m yang waktu tutupnya paling dekat dengan expiryTimeMs
  let bestCandle = candles[candles.length - 1];
  let bestDiff = Infinity;
  for (const c of candles) {
    const closeMs = new Date(c.time).getTime() + 60 * 1000;
    const diff = Math.abs(closeMs - expiryTimeMs);
    if (diff < bestDiff) {
      bestDiff = diff;
      bestCandle = c;
    }
  }
  return roundPrice(bestCandle.close, asset.digits || 2);
}

async function evaluatePendingStockityTrade(env, state, chatId, nowMs) {
  if (!state || !state.pendingEval) return state;
  const pending = state.pendingEval;
  if (nowMs < Number(pending.expiryTimeMs || 0)) {
    return state;
  }

  const evalAsset = CRYPTO_PAIR_MAP[pending.assetKey] || CRYPTO_PAIR_MAP.btc;
  try {
    const exitPrice = await resolveExpiryExitPrice(evalAsset, pending.expiryTimeMs);
    const outcome = gradeStockityOutcome(pending.signal, pending.entryPrice, exitPrice);
    const prevStats = state.stats || { total: 0, wins: 0, losses: 0, draws: 0, recent: [] };
    const updatedStats = {
      total: (prevStats.total || 0) + 1,
      wins: (prevStats.wins || 0) + (outcome.result === "WIN" ? 1 : 0),
      losses: (prevStats.losses || 0) + (outcome.result === "LOSS" ? 1 : 0),
      draws: (prevStats.draws || 0) + (outcome.result === "DRAW" ? 1 : 0),
      recent: [
        {
          timeWib: formatWibTime(new Date(pending.expiryTimeMs)),
          pair: pending.pairLabel,
          signal: pending.signal,
          entryPrice: pending.entryPrice,
          exitPrice,
          result: outcome.result,
          score: pending.score,
        },
        ...(Array.isArray(prevStats.recent) ? prevStats.recent : []),
      ].slice(0, 15),
    };

    const nextState = {
      ...state,
      pendingEval: null,
      stats: updatedStats,
      updatedAtMs: nowMs,
    };
    await saveStockityState(env, nextState);
    const resultMsg = formatStockityOutcomeMessage(pending, exitPrice, outcome, updatedStats);
    await sendTelegramMessage(env, chatId, resultMsg);
    console.log("Stockity eval 5 mnt selesai:", pending.pairLabel, pending.signal, outcome.result);
    return nextState;
  } catch (err) {
    console.warn("Gagal mengevaluasi hasil Stockity 5 mnt:", err && err.message ? err.message : err);
    return state;
  }
}

async function checkStockityAutoWatch(env, scheduledMinute = 0) {
  const stockityAllowed = parseIdSet(env.STOCKITY_CHAT_ID);
  if (stockityAllowed.size === 0) return;

  let state = await loadStockityState(env);
  const defaultOwnerId = Array.from(stockityAllowed)[0];
  const chatId =
    state && state.chatId && stockityAllowed.has(String(state.chatId))
      ? String(state.chatId)
      : defaultOwnerId;
  const nowMs = Date.now();

  // 1. Selalu evaluasi hasil WIN/LOSS 5 menit untuk sinyal sebelumnya (bahkan saat cooldown!)
  if (state && state.pendingEval && nowMs >= Number(state.pendingEval.expiryTimeMs || 0)) {
    state = await evaluatePendingStockityTrade(env, state, chatId, nowMs);
  }

  // Jika pengguna secara eksplisit mematikan lewat /stockity_off, jangan kirim sinyal baru
  if (state && state.active === false) {
    return;
  }

  const assetKey = (state && state.assetKey) || "btc";
  const asset = CRYPTO_PAIR_MAP[assetKey] || CRYPTO_PAIR_MAP.btc;

  const lastSent = Number((state && state.lastSignalSentAtMs) || 0);
  if (nowMs - lastSent < STOCKITY_SIGNAL_COOLDOWN_MS) {
    // Anti-spam: masih dalam masa jeda 15 menit dari sinyal terakhir
    return;
  }

  // Ambil data live M15/M5/M1 lalu evaluasi 100% ALGORITMIK (0 token Gemini -> hemat kuota 100%!)
  const market = await fetchStockityMarketData(asset);
  const { analysis, m15, m5, m1, feedSource, elapsedSec } = await runStockityAnalysis(
    env,
    asset,
    market,
    { useGemini: false }
  );

  const normalizedSig =
    String(analysis.signal || "WAIT").toUpperCase() === "SELL" ? "SELL" : "BUY";

  if (
    isStockitySignalSafe(analysis, STOCKITY_AUTO_EXCELLENT_SCORE) &&
    !isStockityDuplicateSignal(state, normalizedSig, m1.current_price, m5.atr_14, nowMs)
  ) {
    const msg = formatStockityMessage(
      analysis,
      m15,
      m5,
      m1,
      feedSource,
      elapsedSec,
      asset,
      { isAutoAlert: true, hasAutoWatch: Boolean(env.STOCKITY_STATE) }
    );
    await sendTelegramMessage(env, chatId, msg);
    // Catat pendingEval agar 5 menit kemudian hasil WIN/LOSS otomatis dikirim & direkam ke Win Rate
    const entryStartMs = Math.ceil(nowMs / 60000) * 60000;
    await saveStockityWatch(env, chatId, assetKey, {
      lastSignalSentAtMs: nowMs,
      lastSignalPrice: m1.current_price,
      lastGeminiCheckAtMs: nowMs,
      lastAutoScore: Number(analysis.confidence_score || 0),
      lastAutoSignal: normalizedSig,
      pendingEval: {
        assetKey,
        pairLabel: asset.display,
        digits: asset.digits || 2,
        signal: normalizedSig,
        entryPrice: m1.current_price,
        entryTimeMs: entryStartMs,
        expiryTimeMs: entryStartMs + 5 * 60 * 1000,
        score: Number(analysis.confidence_score || 0),
      },
    });
    console.log("Stockity auto-scan: sinyal A+ SANGAT BAGUS terkirim otomatis ke", chatId);
  } else {
    // Hemat kuota tulis KV (free tier 1.000/hari): update heartbeat max tiap 15 menit
    const lastHeartbeat = Number((state && state.lastGeminiCheckAtMs) || 0);
    if (nowMs - lastHeartbeat >= STOCKITY_KV_HEARTBEAT_MS) {
      await saveStockityWatch(env, chatId, assetKey, {
        lastGeminiCheckAtMs: nowMs,
        lastAutoScore: Number(analysis.confidence_score || 0),
        lastAutoSignal: String(analysis.signal || "WAIT"),
      });
    }
    console.log(
      "Stockity auto-scan: belum lolos syarat A+/anti-spam (skor=" +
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
    const nowMs = Date.now();
    const prevState = await loadStockityState(env);
    // Default 0 token Gemini (100% algoritmik super cepat).
    // Jika STOCKITY_USE_GEMINI="true" diaktifkan, tetap dibatasi max 1 panggilan per 10 menit + fallback otomatis jika 429.
    const wantGemini = String(env.STOCKITY_USE_GEMINI || "false").toLowerCase() === "true";
    const lastAiMs = Number((prevState && prevState.lastGeminiApiAtMs) || 0);
    const allowGeminiNow = wantGemini && nowMs - lastAiMs >= STOCKITY_GEMINI_MANUAL_COOLDOWN_MS;

    const { analysis, m15, m5, m1, feedSource, elapsedSec } = await runStockityAnalysis(
      env,
      asset,
      null,
      { useGemini: allowGeminiNow }
    );

    const isSafe = isStockitySignalSafe(analysis);
    const sigDir = String(analysis.signal || "WAIT").toUpperCase();
    const normManualSig = sigDir === "SELL" || sigDir === "TURUN" ? "SELL" : "BUY";
    const entryStartMs = Math.ceil(nowMs / 60000) * 60000;
    const shouldTrackPending = isSafe && !(prevState && prevState.pendingEval);

    // Selalu aktifkan pantauan otomatis 24/7 untuk pair ini (dengan anti-spam 15 mnt + evaluasi hasil 5 mnt)
    const hasAutoWatch = await saveStockityWatch(env, chatId, assetKey, {
      lastGeminiCheckAtMs: nowMs,
      lastAutoScore: Number(analysis.confidence_score || 0),
      lastAutoSignal: sigDir,
      ...(allowGeminiNow ? { lastGeminiApiAtMs: nowMs } : {}),
      ...(isSafe ? { lastSignalSentAtMs: nowMs, lastSignalPrice: m1.current_price } : {}),
      ...(shouldTrackPending
        ? {
            pendingEval: {
              assetKey,
              pairLabel: asset.display,
              digits: asset.digits || 2,
              signal: normManualSig,
              entryPrice: m1.current_price,
              entryTimeMs: entryStartMs,
              expiryTimeMs: entryStartMs + 5 * 60 * 1000,
              score: Number(analysis.confidence_score || 0),
            },
          }
        : {}),
    });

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

  // Statistik WIN / LOSS & Win Rate khusus Stockity (privat)
  if (["stockity_stats", "stockitystats", "hasil_stockity", "winrate"].includes(cmd)) {
    if (!stockityAllowed.has(chatId)) return;
    const st = await loadStockityState(env);
    await sendTelegramMessage(env, chatId, formatStockityStatsMessage(st));
    return;
  }

  // Kontrol khusus Auto-Sinyal Stockity (privat, tidak mengganggu MT5)
  if (cmd === "stockity_off" || cmd === "stockityoff") {
    if (!stockityAllowed.has(chatId)) return;
    await pauseStockityWatch(env, chatId);
    await sendTelegramMessage(
      env,
      chatId,
      "⏸️ <b>Auto-Sinyal Stockity dijeda (OFF).</b>\n" +
        "Analisa MT5 tidak terpengaruh. Kirim <code>/stockity_on</code> atau <code>/stockity</code> kapan saja untuk mengaktifkan kembali."
    );
    return;
  }

  if (cmd === "stockity_on" || cmd === "stockityon") {
    if (!stockityAllowed.has(chatId)) return;
    const prev = (await loadStockityState(env)) || {};
    const key = prev.assetKey || "btc";
    const asset = CRYPTO_PAIR_MAP[key] || CRYPTO_PAIR_MAP.btc;
    await saveStockityWatch(env, chatId, key);
    await sendTelegramMessage(
      env,
      chatId,
      `🟢 <b>Auto-Sinyal Stockity AKTIF 24/7 (${escapeHtml(asset.display)})!</b>\n` +
        `Bot tidak spam per jadwal — hanya kirim otomatis ketika muncul rekomendasi sinyal <b>SANGAT BAGUS (skor ≥ ${STOCKITY_AUTO_EXCELLENT_SCORE})</b>.`
    );
    return;
  }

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
          "Sedang menganalisis <b>XAU/USD &amp; BTC/USD (H4/H1 → M5 SMC Zero-Floating)</b>...\n" +
          "<i>Pesan loading ini akan otomatis terhapus saat sinyal terkirim.</i>"
      );
      // Jika workflow sebelumnya sedang OFF (/off), aktifkan otomatis dulu agar tidak gagal HTTP 422
      const wf = await getWorkflowState(env);
      if (wf.state !== "active") {
        await setWorkflowEnabled(env, true);
      }
      await dispatchWorkflow(env, true, chatId, loadingMsgId ? String(loadingMsgId) : "");
      return;
    }

    if (["off", "stop", "pause"].includes(cmd)) {
      await setWorkflowEnabled(env, false);
      if (stockityAllowed.has(chatId)) {
        await pauseStockityWatch(env, chatId);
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
      const [wf, lastRun, stockityState] = await Promise.all([
        getWorkflowState(env),
        getLatestRun(env),
        stockityAllowed.has(chatId) ? loadStockityState(env) : Promise.resolve(null),
      ]);
      const isActive = wf.state === "active";
      const badge = isActive ? "🟢 ON (Aktif 24/7)" : "⏸️ OFF (Dijeda)";
      const runInfo = lastRun
        ? `#${lastRun.run_number} (${lastRun.conclusion || lastRun.status}) — ${lastRun.created_at}`
        : "Belum ada run";

      let stockityStatusBlock = "";
      let stockityHelp = "";
      if (stockityAllowed.has(chatId)) {
        const stOn = !stockityState || stockityState.active !== false;
        const stPair = (CRYPTO_PAIR_MAP[(stockityState && stockityState.assetKey) || "btc"] || CRYPTO_PAIR_MAP.btc).display;
        const lastCheckStr =
          stockityState && stockityState.lastGeminiCheckAtMs
            ? `${formatWibTime(new Date(stockityState.lastGeminiCheckAtMs))} (Skor ${stockityState.lastAutoScore ?? "-"}/100)`
            : "Belum tercatat";
        const lastSigStr =
          stockityState && stockityState.lastSignalSentAtMs
            ? formatWibTime(new Date(stockityState.lastSignalSentAtMs))
            : "Belum ada sinyal aman";
        const stStats = (stockityState && stockityState.stats) || { total: 0, wins: 0, losses: 0 };
        const stDecided = (stStats.wins || 0) + (stStats.losses || 0);
        const stWrStr =
          stDecided > 0
            ? `${((stStats.wins / stDecided) * 100).toFixed(1)}% (${stStats.wins}W/${stStats.losses}L)`
            : "Belum ada hasil";
        stockityStatusBlock =
          `\n⚡ <b>Auto-Stockity (Privat):</b> ${stOn ? "🟢 ON 24/7" : "⏸️ OFF"} (${escapeHtml(stPair)})\n` +
          `🔍 <b>Scan Terakhir:</b> <code>${escapeHtml(lastCheckStr)}</code> | <b>Sinyal Terakhir:</b> <code>${escapeHtml(lastSigStr)}</code>\n` +
          `🏆 <b>Win Rate Stockity:</b> <code>${escapeHtml(stWrStr)}</code>\n`;
        stockityHelp =
          "\n• <code>/stockity</code> (atau <code>/btc</code>, <code>/eth</code>, <code>/sol</code>, <code>/xrp</code>, <code>/ltc</code>) — Cek &amp; aktifkan Auto-Sinyal 24/7 (khusus Anda)\n• <code>/stockity_stats</code> — Lihat riwayat WIN/LOSS &amp; Win Rate Stockity\n• <code>/stockity_on</code> / <code>/stockity_off</code> — Nyalakan / jeda Auto-Sinyal Stockity tanpa mengganggu MT5";
      }

      await sendTelegramMessage(
        env,
        chatId,
        "🤖 <b>STATUS BOT ANALISIS (Cloudflare + GitHub 24/7)</b>\n" +
          "━━━━━━━━━━━━━━━━━━\n" +
          `⚡ <b>Status MT5:</b> ${badge}\n` +
          "🥇 <b>Pair MT5:</b> <code>XAU/USD, BTC/USD</code> (H4/H1 Tren → M5 S&amp;R + S&amp;D)\n" +
          "📡 <b>Mode Kirim Otomatis:</b> Hanya saat ada rekomendasi <b>SANGAT BAGUS (skor ≥ 78, anti-spam 15 mnt)</b>\n" +
          `📊 <b>Run MT5 Terakhir:</b> <code>${escapeHtml(runInfo)}</code>` +
          `${stockityStatusBlock}\n` +
          "<b>Perintah Instan (&lt; 1 detik):</b>\n" +
          "• <code>/start</code> atau <code>/on</code> — Aktifkan 24/7 &amp; langsung analisa\n" +
          "• <code>/analisa</code> — Kirim analisa XAU/USD &amp; BTC/USD sekarang\n" +
          "• <code>/off</code> — Jeda analisa otomatis\n" +
          "• <code>/status</code> — Cek status sistem" +
          stockityHelp
      );
    }
  } catch (err) {
    const rawMsg = err && err.message ? String(err.message) : "Error tidak diketahui";
    console.error("Command handling error:", rawMsg);
    if (loadingMsgId) {
      await deleteTelegramMessage(env, chatId, loadingMsgId);
    }
    const isDisabledErr = rawMsg.includes("422") || rawMsg.toLowerCase().includes("disabled");
    const hint = isDisabledErr
      ? "Sistem MT5 sebelumnya sedang OFF (dijeda lewat <code>/off</code>). Kirim <code>/on</code> atau <code>/start</code> untuk menyalakan kembali."
      : "Pastikan secret <code>GITHUB_TOKEN</code> (izin <i>Actions: Read and write</i>) sudah terpasang benar di Cloudflare Worker.";
    await sendTelegramMessage(
      env,
      chatId,
      `⚠️ <b>Gagal memicu GitHub Actions.</b>\n${hint}\n<i>Detail: <code>${escapeHtml(rawMsg.slice(0, 140))}</code></i>`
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
        const scheduledDate = new Date((event && event.scheduledTime) || Date.now());
        const scheduledMinute = scheduledDate.getUTCMinutes();

        // 1. Pemantauan otomatis Support/Resistance Stockity (24/7, privat ke STOCKITY_CHAT_ID)
        //    Pre-filter di JS gratis (0 kuota AI), validasi Gemini saat kandidat S&R/tren/RSI muncul
        try {
          await checkStockityAutoWatch(env, scheduledMinute);
        } catch (err) {
          console.error("Stockity auto-watch cron error:", err && err.message ? err.message : err);
        }

        // 2. Pemantauan MT5 (XAU/USD & BTC/USD) tetap setiap 5 menit (menit 0, 5, 10, ...) tanpa mengganggu MT5
        if (scheduledMinute % 5 !== 0) {
          return;
        }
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
