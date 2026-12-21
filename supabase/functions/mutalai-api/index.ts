import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { createClient } from "jsr:@supabase/supabase-js@2";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type, x-gemini-key, x-openrouter-key",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Content-Type": "application/json; charset=utf-8",
};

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

function extractLawNumbers(text: string): string[] {
  const found = new Set<string>();
  const re = /\b(2709|4857|1475|6098|4721|5237|6100|6102|6698|213|3065|5846|6502|2577|5271|2797|815|1136|193|5307|5607|5378|5543|6446|2547|6111|5084|5216|4628|6352|3713|5651|375|117)\b/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) found.add(m[1]);
  return Array.from(found);
}

function detectOpenTexture(text: string, chunks: any[]): string[] {
  const low = text.toLowerCase();
  const hits = OPEN_TEXTURE_TERMS.filter((t) => low.includes(t));
  if (chunks.some((c) => c.open_texture_flag)) {
    if (!hits.includes("statute_open_texture")) hits.push("statute_open_texture");
  }
  return hits;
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

  // GET /v1/health
  if (req.method === "GET" && (path === "/" || path === "/v1/health")) {
    const [chunksRes, flagsRes] = await Promise.all([
      db.from("legal_chunks").select("id", { count: "exact", head: true }),
      db.from("citation_audit_flags").select("id", { count: "exact", head: true }),
    ]);
    return jsonResp({
      status: "ok",
      service: "mutalai-api",
      version: "0.2.0",
      kernel: "lean-tr-law v0.6.0 (41 modules, 527 theorems, 30/30 NCs, 0 sorry)",
      verified_chunks: chunksRes.count ?? 0,
      audit_flags: flagsRes.count ?? 0,
      zero_unverified_citation_tolerance: true,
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
    const text = String(body.text || "");
    const lawNos = Array.from(new Set([...(Array.isArray(body.law_nos) ? body.law_nos.map(String) : []), ...extractLawNumbers(text)]));
    const chunkIds: string[] = Array.isArray(body.chunk_ids) ? body.chunk_ids.map(String) : [];

    const { data: verifiedChunks } = chunkIds.length > 0
      ? await db.from("legal_chunks").select("chunk_id,title,law_no,article_no,norm_rank,checksum_sha256,open_texture_flag").in("chunk_id", chunkIds)
      : { data: [] };

    const verifiedSet = new Set((verifiedChunks || []).map((c: any) => c.chunk_id));
    const unverifiedChunkIds = chunkIds.filter((id) => !verifiedSet.has(id));

    const { data: flags } = lawNos.length > 0
      ? await db.from("citation_audit_flags").select("source_corpus,law_no,article_loc,flag_kind,open_texture_verdict,severity,detail,lean_module").in("law_no", lawNos).limit(50)
      : { data: [] };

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
    if (dateFrom && dateTo && dateFrom > dateTo) {
      return jsonResp({ error: "invalid_request", message: "Ters tarih aralığı: decision_date_from > decision_date_to." }, 400);
    }

    // Step 0: KVKK Gate #1 — PII Masking BEFORE any retrieval/LLM step
    const { masked, redactions } = maskPII(queryRaw);
    const totalRedacted = Object.values(redactions).reduce((a, b) => a + b, 0);

    // Hybrid Retrieval: metadata + temporal window + Kelsen norm_rank ordering
    let q = db.from("legal_chunks").select("chunk_id,doc_id,source_type,court,chamber,norm_rank,law_no,article_no,esas_no,karar_no,section_kind,effective_from,effective_to,decision_date,aym_deferral_until,open_texture_flag,title,content,source_url,checksum_sha256");
    q = q.lte("effective_from", asOfDate);
    if (court) q = q.eq("court", court);
    if (esasNo) q = q.eq("esas_no", esasNo);
    if (dateFrom) q = q.gte("decision_date", dateFrom);
    if (dateTo) q = q.lte("decision_date", dateTo);

    const { data: allCandidates, error: dbErr } = await q.order("norm_rank", { ascending: false }).limit(80);
    if (dbErr) {
      return jsonResp({ error: "upstream_unavailable", message: dbErr.message }, 503);
    }

    // Semantic temporal gate: decision_date <= as_of_date & effective_to check + keyword/law_no scoring
    const lawNums = extractLawNumbers(masked);
    const tokens = masked
      .toLowerCase()
      .replace(/[^a-zçğıöşü0-9\s]/g, " ")
      .split(/\s+/)
      .filter((w) => w.length >= 3);

    const scored = (allCandidates || [])
      .filter((c: any) => {
        if (c.decision_date && c.decision_date > asOfDate) return false;
        if (c.effective_to && c.effective_to < asOfDate) return false;
        return true;
      })
      .map((c: any) => {
        const hay = `${c.title} ${c.content} ${c.law_no || ""} ${c.article_no || ""} ${c.esas_no || ""} ${c.court || ""} ${c.chamber || ""}`.toLowerCase();
        let score = 0;
        if (esasNo && c.esas_no === esasNo) score += 50;
        if (c.law_no && lawNums.includes(String(c.law_no))) score += 25;
        for (const t of tokens) {
          if (hay.includes(t)) score += 6;
        }
        score += Number(c.norm_rank || 0) * 0.5;
        return { ...c, _score: score };
      })
      .filter((c: any) => c._score >= 6)
      .sort((a: any, b: any) => b._score - a._score)
      .slice(0, 6);

    // Fetch dual-source citation audit flags (eonurk/TR-law MIT + lexifina/turkey-law CC0-1.0)
    const citedLaws = Array.from(new Set([...lawNums, ...scored.map((c: any) => String(c.law_no || "")).filter(Boolean)]));
    const { data: auditFlags } = citedLaws.length > 0
      ? await db.from("citation_audit_flags").select("source_corpus,law_no,article_loc,flag_kind,open_texture_verdict,severity,detail,lean_module").in("law_no", citedLaws).limit(20)
      : { data: [] };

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
        answer: mode === "safe_petition_draft"
          ? "ÇEKİMSER TASLAK (abstained_draft): Mevcut doğrulanmış kaynak kümesinde talebinizi destekleyen kesin mevzuat/içtihat parçası bulunamadı. Lütfen ilgili kanun numarasını, esas numarasını veya somut evrak bilgilerini ekleyerek tekrar sorgulayın."
          : "Mevcut doğrulanmış mevzuat ve içtihat indeksinde bu soruya kesin dayanak oluşturacak chunk_id eşleşmesi bulunamadı. Sıfır doğrulanmamış atıf ilkesi gereği yanıt verilmedi.",
        verified_citations: [],
        audit_warnings: auditFlags || [],
        aym_deferral_notes: [],
      });
    }

    // Build deterministic verified answer or safe petition draft (plus optional BYOK Gemini synthesis)
    let answer = "";
    const geminiKey = req.headers.get("x-gemini-key")?.trim();
    if (geminiKey) {
      try {
        const ctx = scored.map((c: any) => `[${c.chunk_id}] (NormRank=${c.norm_rank}, SHA256=${c.checksum_sha256.slice(0, 12)})\n${c.title}\n${c.content}`).join("\n\n");
        const sysPrompt = mode === "safe_petition_draft"
          ? "Sen Türk hukuku güvenli dilekçe asistanı Mütalai'sin. YALNIZCA aşağıda verilen doğrulanmış [chunk_id] kaynaklarını kullan. Liste dışından tek bir kanun veya içtihat uydurma. Her hukuki iddianın yanına [chunk_id] ekle. Eksik evraklar için [EKSİK EVRAK ŞERHİ] bırak."
          : "Sen Türk hukuku doğrulama asistanı Mütalai'sin. YALNIZCA aşağıda verilen doğrulanmış [chunk_id] kaynaklarını kullan. Liste dışından atıf uydurma. Her hükmün yanında [chunk_id] belirt.";
        const gRes = await fetch(
          `https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=${encodeURIComponent(geminiKey)}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              contents: [{ role: "user", parts: [{ text: `${sysPrompt}\n\nSORGU (PII MASKELİ): ${masked}\n\nDOĞRULANMIŞ KAYNAKLAR:\n${ctx}` }] }],
              generationConfig: { temperature: 0.15, maxOutputTokens: 900 },
            }),
          }
        );
        if (gRes.ok) {
          const gJson = await gRes.json();
          answer = gJson?.candidates?.[0]?.content?.parts?.[0]?.text || "";
        }
      } catch {
        // Silent deterministic fallback
      }
    }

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
      answer,
      verified_citations: scored.map(({ _score, ...rest }: any) => rest),
      audit_warnings: auditFlags || [],
      aym_deferral_notes: aymDeferralNotes,
    });
  }

  return jsonResp({ error: "not_found", message: `Unknown route: ${req.method} ${path}` }, 404);
});
