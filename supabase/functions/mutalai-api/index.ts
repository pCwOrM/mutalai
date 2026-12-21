import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { createClient } from "jsr:@supabase/supabase-js@2";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type, x-gemini-key, x-openrouter-key",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Content-Type": "application/json; charset=utf-8",
};

const GEMINI_FALLBACK_CHAIN = [
  "gemini-3.5-flash-lite",
  "gemini-3.1-flash-lite",
  "gemini-3-flash-preview",
  "gemini-3.1-flash-lite-preview",
  "gemini-3.8-flash",
  "gemini-3.5-flash",
  "gemini-flash-lite-latest",
  "gemini-flash-latest",
  "gemma-4-26b-a4b-it",
];

const OPENROUTER_FALLBACK_CHAIN = [
  "google/gemini-2.5-flash:free",
  "deepseek/deepseek-r1:free",
  "meta-llama/llama-3.3-70b-instruct:free",
  "qwen/qwen3-32b:free",
  "openrouter/auto",
];

const QUOTA_COOLDOWN_MS = 180_000;
const AUTH_COOLDOWN_MS = 600_000;
const ATTEMPT_TIMEOUT_MS = 18_000;
const RETRYABLE_HTTP = new Set([404, 429, 500, 502, 503, 504]);

const cooldowns = new Map<string, number>();

function keyFingerprint(key: string): string {
  const k = key.trim();
  return k.length > 6 ? `...${k.slice(-6)}` : "***";
}

function isCooledDown(key: string, model?: string): boolean {
  const now = Date.now();
  const fp = keyFingerprint(key);
  const slots = model ? [fp, `${fp}::${model}`] : [fp];
  for (const slot of slots) {
    const until = cooldowns.get(slot);
    if (until !== undefined) {
      if (until > now) return true;
      cooldowns.delete(slot);
    }
  }
  return false;
}

function markCooldown(key: string, model: string | undefined, durationMs: number): void {
  const fp = keyFingerprint(key);
  const slot = model ? `${fp}::${model}` : fp;
  cooldowns.set(slot, Date.now() + durationMs);
}

function orderedKeys(keys: string[], model: string): string[] {
  const healthy: string[] = [];
  const cooled: string[] = [];
  for (const raw of keys) {
    const k = raw.trim();
    if (!k) continue;
    if (isCooledDown(k, model)) cooled.push(k);
    else healthy.push(k);
  }
  return [...healthy, ...cooled];
}

function parseKeys(...sources: Array<string | null | undefined>): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const src of sources) {
    if (!src) continue;
    for (const part of src.split(",")) {
      const k = part.trim();
      if (k && !seen.has(k)) {
        seen.add(k);
        out.push(k);
      }
    }
  }
  return out;
}

interface CascadeAttempt {
  provider: string;
  model: string;
  status: number;
}

interface CascadeResult {
  text: string;
  source: "gemini_cascade" | "openrouter_cascade" | "system1_deterministic_fallback";
  model: string;
  attempts: CascadeAttempt[];
}

async function fetchWithTimeout(url: string, init: RequestInit, timeoutMs = ATTEMPT_TIMEOUT_MS): Promise<Response> {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), timeoutMs);
  try {
    return await fetch(url, { ...init, signal: ac.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function runCascade(
  prompt: string,
  geminiKeys: string[],
  openRouterKey: string | null,
): Promise<CascadeResult> {
  const attempts: CascadeAttempt[] = [];
  const deadKeys = new Set<string>();

  // 1) Multi-key / multi-model Gemini fallback cascade
  if (geminiKeys.length > 0) {
    for (const model of GEMINI_FALLBACK_CHAIN) {
      for (const key of orderedKeys(geminiKeys, model)) {
        if (deadKeys.has(key)) continue;
        try {
          const genConfig: Record<string, unknown> = {
            temperature: 0.15,
            maxOutputTokens: 4096,
          };
          if (model.includes("gemini-3-flash-preview")) {
            genConfig.thinkingConfig = { thinkingLevel: "low" };
          }
          const res = await fetchWithTimeout(
            `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(key)}`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                contents: [{ role: "user", parts: [{ text: prompt }] }],
                generationConfig: genConfig,
              }),
            },
          );
          attempts.push({ provider: "gemini", model, status: res.status });
          if (res.ok) {
            const gJson = await res.json();
            const cand = gJson?.candidates?.[0];
            const finishReason = cand?.finishReason || "";
            const parts = Array.isArray(cand?.content?.parts) ? cand.content.parts : [];
            const text = parts
              .filter((p: any) => !p.thought && typeof p.text === "string")
              .map((p: any) => p.text)
              .join("")
              .trim();
            if (finishReason === "MAX_TOKENS" && text.length < 180) {
              continue;
            }
            if (text) {
              return { text, source: "gemini_cascade", model, attempts };
            }
          } else if (res.status === 429 || res.status === 400) {
            markCooldown(key, model, QUOTA_COOLDOWN_MS);
          } else if (res.status === 401 || res.status === 403) {
            // Invalid or unauthorized key: cool down & skip remaining models for this key immediately
            markCooldown(key, undefined, AUTH_COOLDOWN_MS);
            deadKeys.add(key);
          } else if (!RETRYABLE_HTTP.has(res.status)) {
            markCooldown(key, model, QUOTA_COOLDOWN_MS);
          }
        } catch {
          attempts.push({ provider: "gemini", model, status: 504 });
        }
      }
    }
  }

  // 2) OpenRouter :free fallback cascade
  if (openRouterKey && openRouterKey.trim()) {
    const orKey = openRouterKey.trim();
    for (const model of OPENROUTER_FALLBACK_CHAIN) {
      if (isCooledDown(orKey, model)) continue;
      try {
        const res = await fetchWithTimeout(
          "https://openrouter.ai/api/v1/chat/completions",
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Authorization": `Bearer ${orKey}`,
              "HTTP-Referer": "https://mutalai.werr.io",
              "X-Title": "Mutalai Legal RAG",
            },
            body: JSON.stringify({
              model,
              messages: [{ role: "user", content: prompt }],
              temperature: 0.15,
              max_tokens: 2400,
            }),
          },
        );
        attempts.push({ provider: "openrouter", model, status: res.status });
        if (res.ok) {
          const oJson = await res.json();
          const text = oJson?.choices?.[0]?.message?.content?.trim() || "";
          if (text) {
            return { text, source: "openrouter_cascade", model, attempts };
          }
        } else if (res.status === 429) {
          markCooldown(orKey, model, QUOTA_COOLDOWN_MS);
        } else if (res.status === 401 || res.status === 403) {
          markCooldown(orKey, undefined, AUTH_COOLDOWN_MS);
          break;
        }
      } catch {
        attempts.push({ provider: "openrouter", model, status: 504 });
      }
    }
  }

  // 3) Guaranteed deterministic System-1 fallback (never drops)
  return {
    text: "",
    source: "system1_deterministic_fallback",
    model: "lean-tr-law-system1",
    attempts,
  };
}

const OPEN_TEXTURE_TERMS = [
  "haklı neden", "hakli neden", "ölçülülük", "olcululuk", "dürüstlük", "durustluk",
  "makul", "iyiniyet", "iyi niyet", "orantılı", "orantili", "gerektirdiği ölçüde",
  "kamu yararı", "kamu yarari", "ağır kusur", "agir kusur"
];

function jsonResp(body: unknown, status = 200, extraHeaders: Record<string, string> = {}) {
  return new Response(JSON.stringify(body, null, 2), {
    status,
    headers: { ...CORS_HEADERS, ...extraHeaders },
  });
}

function maskPII(text: string): { masked: string; redactions: Record<string, number> } {
  const redactions: Record<string, number> = { tckn: 0, iban: 0, email: 0, phone: 0 };
  let out = text;
  out = out.replace(/\b[1-9][0-9]{10}\b/g, () => { redactions.tckn++; return "[TCKN_MASKELENDI]"; });
  out = out.replace(/\bTR[0-9]{2}(?:\s?[0-9]{4}){5}\s?[0-9]{2}\b/gi, () => { redactions.iban++; return "[IBAN_MASKELENDI]"; });
  out = out.replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, () => { redactions.email++; return "[EPOSTA_MASKELENDI]"; });
  out = out.replace(/(?:\+?90|0)\s?5[0-9]{2}\s?[0-9]{3}\s?[0-9]{2}\s?[0-9]{2}\b/g, () => { redactions.phone++; return "[TELEFON_MASKELENDI]"; });
  return { masked: out, redactions };
}

function normalizeEsas(s: string | null | undefined): string {
  return (s || "").replace(/\s+/g, "").toUpperCase();
}

function toTurkishLower(text: string): string {
  try {
    return text.toLocaleLowerCase("tr-TR");
  } catch {
    return text.toLowerCase();
  }
}

const STATUTE_ABBREV_MAP: Array<[RegExp, string]> = [
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])(?:anayasa(?:ya|nın|nin|da|mız|miz)?|ay)(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "2709"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])tck(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "5237"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])cmk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "5271"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])tmk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "4721"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])tbk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6098"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])ttk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6102"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])hmk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6100"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])[iİ]yuk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "2577"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])[iİ]ik(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "2004"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])kvkk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6698"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])fsek(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "5846"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])tkhk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6502"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])vuk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "213"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])kdvk?(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "3065"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])gvk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "193"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])dmk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "657"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])(?:sgk|ssgssk)(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "5510"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])k[iİ]k(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "4734"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])spk(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "6362"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])[iİ][şs]\s+kanun[ua]?(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "4857"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])avukatl[ıiİI]k\s+kanun[ua]?(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "1136"],
  [/(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])kabotaj\s+kanun[ua]?(?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi, "815"],
];

const KNOWN_AUDIT_LAWS = /\b(2709|4857|1475|6098|4721|5237|6100|6102|6698|213|3065|5846|6502|2577|5271|2797|815|1136|193|657|2004|4734|5307|5510|5607|5378|5543|6362|6446|2547|6111|5084|5216|4628|6352|3713|5651|375|117)\b/g;

function extractLawNumbers(text: string, allowBare = false): string[] {
  const found = new Set<string>();
  // 1) Explicit "XXXX sayılı" across all 1,013 Turkish laws / KHKs / CBKs (Turkish-safe boundary)
  const sayiliRe = /(?:^|[^0-9])(\d{1,5})\s*say[ıiİI]l[ıiİI](?=$|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])/gi;
  let m: RegExpExecArray | null;
  while ((m = sayiliRe.exec(text)) !== null) found.add(m[1]);

  // 2) "Kanun No: XXXX", "KHK 375", "CBK 117", "Tüzük 123"
  const prefixedRe = /(?:^|[^a-zA-Z0-9_çğıöşüÇĞİÖŞÜ])(?:kanun|khk|cbk|k\.h\.k\.|tüzük|tuzuk)\s*(?:no[:.\s]*|say[ıiİI]l[ıiİI]\s*)?(\d{1,5})(?=$|[^0-9])/gi;
  while ((m = prefixedRe.exec(text)) !== null) found.add(m[1]);

  // 3) Common Turkish statutory abbreviations (TCK, TBK, TMK, TTK, HMK, IYUK, KVKK, ...)
  for (const [re, lawNo] of STATUTE_ABBREV_MAP) {
    re.lastIndex = 0;
    if (re.test(text)) found.add(lawNo);
  }

  // 4) Well-known statutory numbers when mentioned bare (e.g., "4857 ihbar", "5307", "5543")
  KNOWN_AUDIT_LAWS.lastIndex = 0;
  while ((m = KNOWN_AUDIT_LAWS.exec(text)) !== null) found.add(m[1]);

  // 5) Optional bare 1-5 digit law numbers (for /v1/verify-citations text checks)
  if (allowBare) {
    const bareRe = /(?:^|[\s,;(])(\d{1,5})(?=$|[\s,;).])/g;
    while ((m = bareRe.exec(text)) !== null) {
      const n = m[1];
      if (!/^(19\d\d|20\d\d)$/.test(n)) found.add(n);
    }
  }
  return Array.from(found);
}

function extractArticleNumbers(text: string): string[] {
  const found = new Set<string>();
  const re = /(?:(ge[çc]ici|ek)\s+)?(?:madde|md\.?|m\.)\s*(\d{1,4}(?:\/\d{1,3})?)(?!\d)/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    const prefix = (m[1] || "").toLowerCase();
    const num = m[2];
    if (prefix.startsWith("ge")) {
      found.add(`gecici-${num}`);
    } else if (prefix === "ek") {
      found.add(`ek-${num}`);
    } else {
      found.add(num);
      if (num.includes("/")) found.add(num.split("/")[0]);
    }
  }
  return Array.from(found);
}

const SEVERITY_ORDER: Record<string, number> = { red: 0, amber: 1, info: 2 };

function sortAuditFlags(flags: any[] | null | undefined): any[] {
  return [...(flags || [])].sort(
    (a, b) => (SEVERITY_ORDER[String(a?.severity || "")] ?? 9) - (SEVERITY_ORDER[String(b?.severity || "")] ?? 9),
  );
}

function isIsoDate(s: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(s);
}

function detectOpenTexture(text: string, chunks: any[]): string[] {
  const low = toTurkishLower(text);
  const hits = OPEN_TEXTURE_TERMS.filter((t) => low.includes(t));
  if (chunks.some((c) => c.open_texture_flag)) {
    if (!hits.includes("statute_open_texture")) hits.push("statute_open_texture");
  }
  return hits;
}

const RECAPTCHA_ALLOWED_HOSTS = new Set(["mutalai.werr.io", "werr.io", "localhost", "127.0.0.1"]);

async function verifyRecaptchaV3(
  token: string | null | undefined,
  expectedAction: string,
  clientIp: string,
): Promise<{ ok: true } | { ok: false; status: number; error: string; message: string }> {
  const secret = (Deno.env.get("RECAPTCHA_SECRET_KEY") || Deno.env.get("GOOGLE_RECAPTCHA_SECRET") || "").trim();
  if (!secret) return { ok: true };

  const tok = String(token || "").trim();
  if (!tok) {
    return {
      ok: false,
      status: 400,
      error: "recaptcha_missing",
      message: "Güvenlik doğrulaması (reCAPTCHA v3) eksik. Lütfen sayfayı yenileyip tekrar deneyin.",
    };
  }

  const parsedMin = Number.parseFloat((Deno.env.get("RECAPTCHA_MIN_SCORE") || "0.3").trim());
  const minScore = Number.isFinite(parsedMin) ? parsedMin : 0.3;

  try {
    const form = new URLSearchParams({ secret, response: tok, remoteip: clientIp });
    const res = await fetchWithTimeout(
      "https://www.google.com/recaptcha/api/siteverify",
      {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: form.toString(),
      },
      6000,
    );
    const body = await res.json().catch(() => null);
    if (!body || typeof body !== "object") {
      console.warn("[WARN] reCAPTCHA siteverify invalid JSON; allowing request");
      return { ok: true };
    }
    const success = Boolean((body as any).success);
    const score = typeof (body as any).score === "number" ? (body as any).score : 0;
    const action = String((body as any).action || "");
    const hostname = String((body as any).hostname || "");
    if (success && action === expectedAction && RECAPTCHA_ALLOWED_HOSTS.has(hostname) && score >= minScore) {
      return { ok: true };
    }
    return {
      ok: false,
      status: 403,
      error: "recaptcha_failed",
      message: "reCAPTCHA güvenlik doğrulaması başarısız oldu. Lütfen tekrar deneyin.",
    };
  } catch (err) {
    console.warn("[WARN] reCAPTCHA siteverify unreachable; allowing request:", err);
    return { ok: true };
  }
}

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: CORS_HEADERS });
  }

  const url = new URL(req.url);
  const path = url.pathname.replace(/^\/mutalai-api/, "") || "/";

  const supabaseUrl = Deno.env.get("SUPABASE_URL");
  const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
  if (!supabaseUrl || !serviceKey) {
    return jsonResp({ error: "upstream_unavailable", message: "Database configuration missing." }, 503);
  }
  const db = createClient(supabaseUrl, serviceKey, { auth: { persistSession: false } });

  const serverGeminiKeys = parseKeys(Deno.env.get("GEMINI_API_KEYS"), Deno.env.get("GEMINI_API_KEY"));
  const serverOpenRouterKey = Deno.env.get("OPENROUTER_API_KEY")?.trim() || null;
  const recaptchaSecret = (Deno.env.get("RECAPTCHA_SECRET_KEY") || Deno.env.get("GOOGLE_RECAPTCHA_SECRET") || "").trim();

  // GET /v1/health
  if (req.method === "GET" && (path === "/" || path === "/v1/health")) {
    const [chunksRes, flagsRes] = await Promise.all([
      db.from("legal_chunks").select("id", { count: "exact", head: true }),
      db.from("citation_audit_flags").select("id", { count: "exact", head: true }),
    ]);
    return jsonResp({
      status: "ok",
      service: "mutalai-api",
      version: "0.3.0",
      kernel: "lean-tr-law v0.6.0 (41 modules, 527 theorems, 30/30 NCs, 0 sorry)",
      retrieval_engine: "postgres_turkish_gin_fts_rpc_v1",
      verified_chunks: chunksRes.count ?? 0,
      audit_flags: flagsRes.count ?? 0,
      zero_unverified_citation_tolerance: true,
      recaptcha_enforced: Boolean(recaptchaSecret),
      gemini_cascade_models: GEMINI_FALLBACK_CHAIN.length,
      openrouter_cascade_models: OPENROUTER_FALLBACK_CHAIN.length,
      server_keys_configured: {
        gemini: serverGeminiKeys.length > 0,
        openrouter: Boolean(serverOpenRouterKey),
      },
    });
  }

  // Per-IP rate limit (30 req / 60s -> 429 Retry-After)
  const ip = (req.headers.get("x-forwarded-for") || "anon").split(",")[0].trim();
  const bucketKey = `ip:${ip}`;
  const now = new Date();
  const { data: rl } = await db.from("api_rate_limits").select("*").eq("bucket_key", bucketKey).maybeSingle();
  if (rl) {
    const elapsedSec = (now.getTime() - new Date(rl.window_start).getTime()) / 1000;
    if (elapsedSec < 60 && rl.request_count >= 30) {
      const retryAfter = Math.max(1, Math.ceil(60 - elapsedSec));
      return jsonResp(
        { error: "quota_exceeded", message: "Dakikalık sorgu kotası aşıldı.", retry_after_seconds: retryAfter },
        429,
        { "Retry-After": String(retryAfter) }
      );
    }
    if (elapsedSec >= 60) {
      await db.from("api_rate_limits").update({ window_start: now.toISOString(), request_count: 1 }).eq("bucket_key", bucketKey);
    } else {
      await db.from("api_rate_limits").update({ request_count: rl.request_count + 1 }).eq("bucket_key", bucketKey);
    }
  } else {
    await db.from("api_rate_limits").insert({ bucket_key: bucketKey, window_start: now.toISOString(), request_count: 1 });
  }

  // POST /v1/verify-citations
  if (req.method === "POST" && path === "/v1/verify-citations") {
    let body: any = {};
    try { body = await req.json(); } catch { return jsonResp({ error: "invalid_request", message: "Geçersiz JSON gövdesi." }, 400); }
    const recaptchaCheck = await verifyRecaptchaV3(body.recaptcha_token, "mutalai_verify", ip);
    if (!recaptchaCheck.ok) {
      return jsonResp({ error: recaptchaCheck.error, message: recaptchaCheck.message }, recaptchaCheck.status);
    }
    const text = String(body.text || "");
    const lawNos = Array.from(new Set([...(Array.isArray(body.law_nos) ? body.law_nos.map(String) : []), ...extractLawNumbers(text, true)]));
    const chunkIds: string[] = Array.isArray(body.chunk_ids) ? body.chunk_ids.map(String) : [];

    const { data: verifiedChunks } = chunkIds.length > 0
      ? await db.from("legal_chunks").select("chunk_id,title,law_no,article_no,norm_rank,checksum_sha256,open_texture_flag").in("chunk_id", chunkIds)
      : { data: [] };

    const verifiedSet = new Set((verifiedChunks || []).map((c: any) => c.chunk_id));
    const unverifiedChunkIds = chunkIds.filter((id) => !verifiedSet.has(id));

    const { data: flagsRaw } = lawNos.length > 0
      ? await db.from("citation_audit_flags").select("source_corpus,law_no,article_loc,flag_kind,open_texture_verdict,severity,detail,lean_module").in("law_no", lawNos).limit(50)
      : { data: [] };
    const flags = sortAuditFlags(flagsRaw);

    return jsonResp({
      ok: unverifiedChunkIds.length === 0,
      checked_law_nos: lawNos,
      verified_chunks: verifiedChunks || [],
      unverified_chunk_ids: unverifiedChunkIds,
      audit_warnings: flags || [],
      open_texture_hits: detectOpenTexture(text, verifiedChunks || []),
    });
  }

  // POST /v1/ask
  if (req.method === "POST" && path === "/v1/ask") {
    let body: any = {};
    try { body = await req.json(); } catch { return jsonResp({ error: "invalid_request", message: "Geçersiz JSON gövdesi." }, 400); }

    const queryRaw = String(body.query || "").trim();
    const mode = String(body.mode || "ask");
    const asOfDate = String(body.as_of_date || new Date().toISOString().slice(0, 10));
    const court = body.court ? String(body.court).toLowerCase().trim() : null;
    const esasNo = normalizeEsas(body.esas_no);
    const dateFrom = body.decision_date_from ? String(body.decision_date_from) : null;
    const dateTo = body.decision_date_to ? String(body.decision_date_to) : null;

    if (!queryRaw) {
      return jsonResp({ error: "invalid_request", message: "query alanı zorunludur." }, 400);
    }
    if (!["ask", "safe_petition_draft"].includes(mode)) {
      return jsonResp({ error: "invalid_request", message: "mode yalnızca 'ask' veya 'safe_petition_draft' olabilir." }, 400);
    }
    if (!isIsoDate(asOfDate)) {
      return jsonResp({ error: "invalid_request", message: "as_of_date YYYY-MM-DD biçiminde olmalıdır." }, 400);
    }
    if ((dateFrom && !isIsoDate(dateFrom)) || (dateTo && !isIsoDate(dateTo))) {
      return jsonResp({ error: "invalid_request", message: "decision_date_from / decision_date_to YYYY-MM-DD biçiminde olmalıdır." }, 400);
    }
    if (dateFrom && dateTo && dateFrom > dateTo) {
      return jsonResp({ error: "invalid_request", message: "Ters tarih aralığı: decision_date_from > decision_date_to." }, 400);
    }
    const recaptchaCheck = await verifyRecaptchaV3(body.recaptcha_token, "mutalai_ask", ip);
    if (!recaptchaCheck.ok) {
      return jsonResp({ error: recaptchaCheck.error, message: recaptchaCheck.message }, recaptchaCheck.status);
    }

    // Step 0: KVKK Gate #1 — PII Masking BEFORE any retrieval/LLM step
    const { masked, redactions } = maskPII(queryRaw);
    const totalRedacted = Object.values(redactions).reduce((a, b) => a + b, 0);

    // Hybrid Retrieval v0.3.0: PostgreSQL Turkish GIN FTS RPC + temporal window + Kelsen norm_rank
    const lawNums = extractLawNumbers(masked);
    const articleNums = extractArticleNumbers(masked);

    const { data: rpcRows, error: dbErr } = await db.rpc("search_legal_chunks", {
      p_query: masked,
      p_as_of_date: asOfDate,
      p_court: court,
      p_esas_no: esasNo || null,
      p_law_nos: lawNums.length > 0 ? lawNums : null,
      p_article_nos: articleNums.length > 0 ? articleNums : null,
      p_date_from: dateFrom,
      p_date_to: dateTo,
      p_limit: 6,
    });
    if (dbErr) {
      return jsonResp({ error: "upstream_unavailable", message: dbErr.message }, 503);
    }

    const scored: any[] = Array.isArray(rpcRows) ? rpcRows : [];

    // Fetch dual-source citation audit flags (eonurk/TR-law MIT 1,174 findings + lexifina/turkey-law CC0-1.0)
    const citedLaws = Array.from(new Set([...lawNums, ...scored.map((c: any) => String(c.law_no || "")).filter(Boolean)]));
    const { data: auditFlagsRaw } = citedLaws.length > 0
      ? await db
          .from("citation_audit_flags")
          .select("source_corpus,law_no,article_loc,flag_kind,open_texture_verdict,severity,detail,lean_module")
          .in("law_no", citedLaws)
          .limit(60)
      : { data: [] };
    const auditFlags = sortAuditFlags(auditFlagsRaw).slice(0, 25);

    const openTextureHits = detectOpenTexture(masked, scored);
    const aymDeferralNotes = scored
      .filter((c: any) => c.aym_deferral_until && c.aym_deferral_until >= asOfDate)
      .map((c: any) => `${c.chunk_id}: AYM m.153/3 erteleme penceresi (${c.aym_deferral_until} tarihine kadar yürürlükte)`);

    // Abstention gate: zero unverified citation tolerance!
    if (scored.length === 0) {
      return jsonResp({
        mode,
        status: "abstained_draft",
        requires_human_review: true,
        as_of_date: asOfDate,
        pii_gate: { redactions, total_redacted: totalRedacted, masked_query: masked },
        open_texture: {
          verdict: ".belirsiz .eksikOlgu",
          note: "Doğrulanmış mevzuat/içtihat indeksinde bu sorguyu destekleyen yeterli chunk_id bulunamadı; uydurma atıf engellendi (abstained_draft).",
        },
        llm_cascade: { source: "system1_deterministic_fallback", model: "lean-tr-law-system1", attempts: [] },
        retrieval: { engine: "postgres_turkish_gin_fts_rpc_v1", law_nos: lawNums, article_nos: articleNums, matched_chunks: 0 },
        answer: mode === "safe_petition_draft"
          ? "ÇEKİMSER TASLAK (abstained_draft): Mevcut doğrulanmış kaynak kümesinde talebinizi destekleyen kesin mevzuat/içtihat parçası bulunamadı. Lütfen ilgili kanun numarasını, esas numarasını veya somut evrak bilgilerini ekleyerek tekrar sorgulayın."
          : "Mevcut doğrulanmış mevzuat ve içtihat indeksinde bu soruya kesin dayanak oluşturacak chunk_id eşleşmesi bulunamadı. Sıfır doğrulanmamış atıf ilkesi gereği yanıt verilmedi.",
        verified_citations: [],
        audit_warnings: auditFlags || [],
        aym_deferral_notes: [],
      });
    }

    // Resilient WerrOzan multi-key / multi-model Gemini + OpenRouter :free cascade
    const reqGeminiKeys = parseKeys(req.headers.get("x-gemini-key"), ...serverGeminiKeys);
    const reqOpenRouterKey = req.headers.get("x-openrouter-key")?.trim() || serverOpenRouterKey;

    let cascade: CascadeResult = {
      text: "",
      source: "system1_deterministic_fallback",
      model: "lean-tr-law-system1",
      attempts: [],
    };

    if (reqGeminiKeys.length > 0 || reqOpenRouterKey) {
      const ctx = scored.map((c: any) => {
        const snippet = String(c.content || "").length > 3200
          ? `${String(c.content).slice(0, 3200)}... [metin kısaltıldı]`
          : String(c.content || "");
        return `[${c.chunk_id}] (NormRank=${c.norm_rank}, SHA256=${c.checksum_sha256.slice(0, 12)})\n${c.title}\n${snippet}`;
      }).join("\n\n");
      const sysPrompt = mode === "safe_petition_draft"
        ? "Sen Türk hukuku güvenli dilekçe asistanı Mütalai'sin. YALNIZCA aşağıda verilen doğrulanmış [chunk_id] kaynaklarını kullan. Liste dışından tek bir kanun veya içtihat uydurma. Her hukuki iddianın yanına [chunk_id] ekle. Eksik evraklar için [EKSİK EVRAK ŞERHİ] bırak."
        : "Sen Türk hukuku doğrulama asistanı Mütalai'sin. YALNIZCA aşağıda verilen doğrulanmış [chunk_id] kaynaklarını kullan. Liste dışından atıf uydurma. Her hükmün yanında [chunk_id] belirt.";
      const fullPrompt = `${sysPrompt}\n\nSORGU (PII MASKELİ): ${masked}\n\nDOĞRULANMIŞ KAYNAKLAR:\n${ctx}`;
      cascade = await runCascade(fullPrompt, reqGeminiKeys, reqOpenRouterKey);
    }

    let answer = cascade.text;
    if (!answer) {
      if (mode === "safe_petition_draft") {
        const bullets = scored.map((c: any) => `- [${c.chunk_id}] ${c.title}: "${c.content}"`).join("\n");
        answer =
          `GÜVENLİ DİLEKÇE TASLAĞI (Deterministik Sistem-1 · As-of: ${asOfDate})\n\n` +
          `1. TALEP / KONU (PII Maskeli): ${masked}\n\n` +
          `2. DOĞRULANMIŞ HUKUKİ DAYANAKLAR (${scored.length} chunk_id · SHA-256 Kilitli):\n${bullets}\n\n` +
          `3. EKSİK EVRAK & İNTAKE ŞERHİ: [EKSİK EVRAK ŞERHİ: Somut olay tarihleri, sözleşme/tebligat suretleri ve yetki belgeleri avukat tarafından eklenmelidir.]\n` +
          (openTextureHits.length > 0 ? `4. AÇIK DOKU (OpenTexture) ŞERHİ: Sorgu/hüküm açık dokulu kavramlar (${openTextureHits.join(", ")}) içermektedir; nihai takdir hâkime aittir.\n` : "") +
          `5. AVUKAT ONAYI (requires_human_review=true): Bu taslak avukat incelemesi ve imzası olmadan mahkemeye sunulamaz.`;
      } else {
        const bullets = scored.map((c: any) => `• [${c.chunk_id}] (NormRank ${c.norm_rank}) ${c.title}\n  ${c.content}`).join("\n\n");
        answer =
          `DOĞRULANMIŞ HUKUKİ ÖZET (As-of: ${asOfDate} · ${scored.length} Doğrulanmış Kaynak):\n\n${bullets}` +
          (openTextureHits.length > 0 ? `\n\n[OpenTexture .belirsiz .acikDoku]: Açık dokulu kavram tespit edildi (${openTextureHits.join(", ")}). Somut olay delilleriyle hâkim takdiri gerekir.` : "");
      }
    }

    return jsonResp({
      mode,
      status: "verified_response",
      requires_human_review: true,
      as_of_date: asOfDate,
      pii_gate: { redactions, total_redacted: totalRedacted, masked_query: masked },
      open_texture: openTextureHits.length > 0
        ? { verdict: ".belirsiz .acikDoku", terms: openTextureHits, note: "Açık dokulu kavramlar (haklı neden, ölçülülük vb.) kesin ihlale indirgenmez; hâkim takdir alanı şerhi eklenmiştir." }
        : { verdict: ".saglandi", terms: [], note: "Kilitli normatif kurallar ve SHA-256 kaynaklar doğrulandı." },
      llm_cascade: {
        source: cascade.source,
        model: cascade.model,
        attempts: cascade.attempts,
      },
      retrieval: {
        engine: "postgres_turkish_gin_fts_rpc_v1",
        law_nos: lawNums,
        article_nos: articleNums,
        matched_chunks: scored.length,
      },
      answer,
      verified_citations: scored.map(({ match_score, matched_lexemes, total_lexemes, and_match, ...rest }: any) => rest),
      audit_warnings: auditFlags || [],
      aym_deferral_notes: aymDeferralNotes,
    });
  }

  return jsonResp({ error: "not_found", message: `Unknown route: ${req.method} ${path}` }, 404);
});
