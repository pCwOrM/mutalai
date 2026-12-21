create extension if not exists vector with schema extensions;

create table if not exists public.legal_chunks (
  id bigint generated always as identity primary key,
  chunk_id text not null unique,
  doc_id text not null,
  source_type text not null check (source_type in ('statute', 'case_law', 'treaty', 'aym_decision')),
  court text,
  chamber text,
  norm_rank smallint not null default 3 check (norm_rank between 0 and 5),
  law_no text,
  article_no text,
  esas_no text,
  karar_no text,
  section_kind text not null default 'provision' check (section_kind in ('provision', 'reasoning', 'holding', 'summary')),
  effective_from date not null default date '1982-11-09',
  effective_to date,
  decision_date date,
  aym_deferral_until date,
  open_texture_flag boolean not null default false,
  title text not null,
  content text not null,
  source_url text,
  checksum_sha256 text not null,
  embedding extensions.vector(384),
  created_at timestamptz not null default now()
);

create index if not exists idx_legal_chunks_law_dates on public.legal_chunks (law_no, effective_from, effective_to);
create index if not exists idx_legal_chunks_court_date on public.legal_chunks (court, decision_date desc);
create index if not exists idx_legal_chunks_esas on public.legal_chunks (esas_no) where esas_no is not null;
create index if not exists idx_legal_chunks_karar on public.legal_chunks (karar_no) where karar_no is not null;
create index if not exists idx_legal_chunks_norm_rank on public.legal_chunks (norm_rank desc);
create index if not exists idx_legal_chunks_fts on public.legal_chunks using gin (to_tsvector('turkish', coalesce(title, '') || ' ' || coalesce(content, '')));

create table if not exists public.citation_audit_flags (
  id bigint generated always as identity primary key,
  source_corpus text not null check (source_corpus in ('eonurk_tr_law_mit', 'lexifina_turkey_law_cc0')),
  law_no text not null,
  article_loc text,
  flag_kind text not null,
  open_texture_verdict text not null check (open_texture_verdict in ('.ihlal', '.acikDoku', '.saglandi')),
  severity text not null check (severity in ('red', 'amber', 'info')),
  detail text not null,
  lean_module text not null,
  created_at timestamptz not null default now()
);

create index if not exists idx_citation_audit_law on public.citation_audit_flags (law_no, severity);
create index if not exists idx_citation_audit_corpus on public.citation_audit_flags (source_corpus);

create table if not exists public.api_rate_limits (
  bucket_key text primary key,
  window_start timestamptz not null default now(),
  request_count integer not null default 0
);

alter table public.legal_chunks enable row level security;
alter table public.citation_audit_flags enable row level security;
alter table public.api_rate_limits enable row level security;

drop policy if exists "public_read_legal_chunks" on public.legal_chunks;
create policy "public_read_legal_chunks"
  on public.legal_chunks
  for select
  to anon, authenticated
  using (true);

drop policy if exists "public_read_citation_audit_flags" on public.citation_audit_flags;
create policy "public_read_citation_audit_flags"
  on public.citation_audit_flags
  for select
  to anon, authenticated
  using (true);

grant usage on schema public to anon, authenticated;
grant select on public.legal_chunks to anon, authenticated;
grant select on public.citation_audit_flags to anon, authenticated;
