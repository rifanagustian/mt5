/**
 * Cloudflare Worker — Gateway 24/7 Gratis untuk Bot Analisis XAU/USD (H4/H1 -> M5)
 *
 * Dua fungsi utama:
 * 1. Telegram Webhook (`POST /webhook`):
 *    - Merespons perintah `/start`, `/on`, `/off`, `/analisa`, `/status` dalam < 1 detik (24/7).
 *    - Hanya menerima perintah dari Chat ID yang terdaftar di secret `TELEGRAM_CHAT_ID`.
 *    - Langsung memicu GitHub Actions (`workflow_dispatch`) untuk menjalankan analisis Gemini.
 *    - `/off` menonaktifkan workflow GitHub; `/on` dan `/start` mengaktifkannya kembali + langsung analisa.
 * 2. Cron Trigger (setiap 5 menit Senin-Jumat, diatur di wrangler.toml):
 *    - Mengecek apakah workflow GitHub sedang `active` (bukan `/off`).
 *    - Memicu GitHub Actions (`force: "false"`) agar analisa XAU/USD berjalan stabil 24/7 tanpa macet.
 *
 * Variabel lingkungan non-rahasia (wrangler.toml `[vars]`):
 *   GITHUB_OWNER, GITHUB_REPO, GITHUB_WORKFLOW_FILE, GITHUB_REF
 *
 * Secrets (diatur lewat Dashboard Cloudflare Workers atau `wrangler secret put`):
 *   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GITHUB_TOKEN, TELEGRAM_WEBHOOK_SECRET (opsional)
 */

const TELEGRAM_API_BASE = "https://api.telegram.org";
const GITHUB_API_BASE = "https://api.github.com";

function parseAllowedChatIds(raw) {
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
      text: htmlText,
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
  // GitHub returns 204 No Content on success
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

async function handleTelegramUpdate(update, env) {
  const msg = update && update.message;
  if (!msg || !msg.chat || msg.chat.id === undefined || !msg.text) {
    return;
  }

  const chatId = String(msg.chat.id).trim();
  const allowed = parseAllowedChatIds(env.TELEGRAM_CHAT_ID);
  if (!allowed.has(chatId)) {
    console.warn("Unauthorized Telegram chat_id ignored:", chatId);
    return;
  }

  const cmd = normalizeCommand(msg.text);
  if (!cmd) return;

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

      await sendTelegramMessage(
        env,
        chatId,
        "🤖 <b>STATUS BOT XAU/USD (Cloudflare + GitHub 24/7)</b>\n" +
          "━━━━━━━━━━━━━━━━━━\n" +
          `⚡ <b>Status:</b> ${badge}\n` +
          "🥇 <b>Pair:</b> <code>XAU/USD, BTC/USD</code> (H4/H1 Tren → M5 S&amp;R + S&amp;D)\n" +
          "⏱️ <b>Jadwal Otomatis:</b> Setiap 5 menit (24/7 via Cloudflare Cron)\n" +
          `📊 <b>Run Terakhir:</b> <code>${escapeHtml(runInfo)}</code>\n\n` +
          "<b>Perintah Instan (&lt; 1 detik):</b>\n" +
          "• <code>/start</code> atau <code>/on</code> — Aktifkan 24/7 &amp; langsung analisa\n" +
          "• <code>/analisa</code> — Kirim analisa XAU/USD sekarang\n" +
          "• <code>/off</code> — Jeda analisa otomatis\n" +
          "• <code>/status</code> — Cek status sistem"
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

    // Health check sederhana
    if (request.method === "GET" && url.pathname === "/") {
      return new Response(
        JSON.stringify({ ok: true, service: "xauusd-telegram-gateway" }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }

    // Endpoint Webhook Telegram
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

      // Proses di background agar Telegram langsung menerima HTTP 200 OK tanpa timeout/retry
      ctx.waitUntil(handleTelegramUpdate(update, env));
      return new Response("OK", { status: 200 });
    }

    return new Response("Not Found", { status: 404 });
  },

  async scheduled(event, env, ctx) {
    // Dijalankan Cloudflare Cron tepat setiap 5 menit (Senin-Jumat)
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
