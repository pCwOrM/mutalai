# Security & KVKK Privacy Policy — Mütalai v0.2

## 1. KVKK Gate #1: Local PII Masking
Before any query or case summary reaches retrieval scoring or an optional LLM provider, the `mutalai-api` Edge Function masks Turkish National IDs (`TCKN`), `IBAN` numbers, e-mail addresses, and Turkish mobile phone numbers (`[TCKN_MASKELENDI]`, `[IBAN_MASKELENDI]`, `[EPOSTA_MASKELENDI]`, `[TELEFON_MASKELENDI]`).

## 2. Database & Row-Level Security (RLS)
- All exposed `public` tables (`legal_chunks`, `citation_audit_flags`, `api_rate_limits`) enforce PostgreSQL Row-Level Security.
- Public clients (`anon` / `authenticated`) hold read-only `SELECT` access strictly to public FSEK Art. 31 legislative/case-law texts (`legal_chunks`) and open-source audit flags (`citation_audit_flags`).
- `api_rate_limits` is completely locked from public access and accessed solely by the Edge Function.
- No `service_role` or secret key is ever shipped to the browser (`docs/index.html`).

## 3. BYOK Key Isolation
Optional Gemini API keys entered by the user are stored strictly in browser `localStorage` (`mutalai_gemini_key`), can be cleared with one click (`Anahtarı Temizle`), and are never logged or persisted in Supabase.

## 4. Reporting Security Issues
Contact: `ask@answerr.me`
