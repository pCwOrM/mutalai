# Mütalai v0.3 — Tam Türk Mevzuatı ve İçtihat Doğrulamalı Hukuk RAG Stüdyosu

**Canlı Stüdyo:** https://mutalai.werr.io  
**Çekirdek Kanıt Motoru:** [`pCwOrM/lean-tr-law` v0.6.0](https://github.com/pCwOrM/lean-tr-law) (`41` Core Lean 4 modülü · `527` teorem · `30/30` negatif kontrol · `0 sorry`)

## Temel Mimari İlke: `0` Doğrulanmamış Atıf Toleransı
Her mevzuat ve içtihat satırı tekil `chunk_id` (`lean_tr_law:...` / `lexifina_tr_law:...`) ve `checksum_sha256` doğrulamasından geçer. Doğrulanmış kaynak bulunmadığında sistem uydurma atıf yerine `abstained_draft` (çekimser taslak) üretir ve `requires_human_review = true` zorunlu avukat onayı bayrağı döner.

## $0/Ay Ücretsiz Üretim Mimarisi
- **Ön Yüz (UI):** GitHub Pages (`mutalai.werr.io`, Cloudflare DNS CNAME, Açık/Koyu tema, [Kullanım Kılavuzu](https://mutalai.werr.io/kilavuz.html), [Teknik & Akademik](https://mutalai.werr.io/akademik.html))
- **Veritabanı & Vektör Altyapısı:** Free Supabase (`PostgreSQL + pgvector`, Türkçe GIN FTS `search_legal_chunks` RPC, **36.996** doğrulanmış gerçek `chunk_id` / 1.013 yürürlükteki kanun-KHK-CBK + **1.171** AYM/mülga denetim uyarısı, `0` sentetik içtihat, ~72 MB, sıkı RLS, 3 günlük `keepalive.yml`)
- **API & Atıf Kilidi:** Supabase Edge Function (`mutalai-api v0.3.0`) — `POST /v1/ask`, `POST /v1/verify-citations`, `GET /v1/health` (Google reCAPTCHA v3 korumalı)
- **6 Çekirdek Güvenlik & Doğrulama Kapısı:**
  1. **KVKK Kapı #1 (PII Maskeleme):** TCKN, IBAN, telefon ve e-posta verileri LLM çağrısından önce maskelenir.
  2. **Hibrit Retrieval & Zaman Sınırı:** `as_of_date`, `court` (Yargıtay/Danıştay/AYM), boşluksuz `esas_no`, `decision_date <= as_of_date` ve AYM m.153/3 erteleme penceresi.
  3. **Çift-Kaynaklı Atıf Kilidi:** `eonurk/TR-law` (`MIT`) AYM/mülga bulguları + `lexifina/turkey-law` (`CC0-1.0`) zamansal boşluk kayıtları (`TemporalAudit.lean`).
  4. **Kelsen Normlar Hiyerarşisi:** Anayasa (`5`) > AY m.90/5 Andlaşma (`4`) > Kanun / YİBK / HGK / CGK (`3`) > CBK (`2`) > Yönetmelik / Daire (`1`).
  5. **4-Değerli `OpenTexture` Ayrımı:** Eksik olgu (`abstained_draft`) ile açık dokulu hâkim takdir alanı (`.belirsiz .acikDoku`) birbirinden ayrılır.
  6. **BYOK / Sıfır-Anahtar Düşüş:** İsteğe bağlı tarayıcı içi Gemini anahtarı (`localStorage`); anahtar girilmezse deterministik Sistem-1 taslağı üretilir.

## Ekip & Atıflar
- **Mimari & Geliştirme:** ITouch Systems (Cukurova University Technopark) & Av. Murat Emre Özkaya (`Mütalai v0.3` teknik mimarisi)
- **İletişim:** `ask@answerr.me`
- **Lisans:** Apache-2.0 (kod); resmî Türk mevzuat ve yargı kararları 5846 sayılı FSEK m.31 kapsamındadır. Üst-akış açık kaynak atıfları: `pCwOrM/lean-tr-law` (Apache-2.0), `eonurk/TR-law` (MIT), `lexifina/turkey-law` (CC0-1.0).
- **Topluluk Denetimi & Teşekkür:** **Erol Öz** ([`@_eroloz`](https://x.com/_eroloz/status/2135136109961085332)) — ilk `v0.1` şema testinden canlı veritabanında kalan 6 sentetik içtihat satırını tespit ederek sıfır halüsinasyon temizliğine katkı sunduğu için teşekkür ederiz.
