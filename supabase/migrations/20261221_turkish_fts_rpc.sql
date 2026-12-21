-- Mütalai v0.3.0: PostgreSQL Turkish GIN Full-Text Search RPC & Audit Deduplication
-- Target: Supabase PostgreSQL (public schema, SECURITY INVOKER, Free-Tier friendly)
-- Keeps existing expression GIN index `idx_legal_chunks_fts` (zero duplicate tsvector storage)

-- 1. Supporting indexes for fast law/article and source_type filtering at 37k+ chunks
create index if not exists idx_legal_chunks_law_article
  on public.legal_chunks (law_no, article_no)
  where law_no is not null;

create index if not exists idx_legal_chunks_source_type
  on public.legal_chunks (source_type);

-- 2. Idempotent deduplication key on citation_audit_flags (supports 1,174+ findings re-imports)
create unique index if not exists uq_citation_audit_flags_dedup
  on public.citation_audit_flags (
    source_corpus,
    law_no,
    coalesce(article_loc, ''),
    flag_kind,
    md5(detail)
  );

-- 3. Turkish GIN FTS + Kelsen NormRank + Temporal Window search RPC
-- Drop older signature if re-running with modified return columns
drop function if exists public.search_legal_chunks(text, date, text, text, text[], text[], date, date, integer);

create or replace function public.search_legal_chunks(
  p_query text,
  p_as_of_date date default current_date,
  p_court text default null,
  p_esas_no text default null,
  p_law_nos text[] default null,
  p_article_nos text[] default null,
  p_date_from date default null,
  p_date_to date default null,
  p_limit integer default 6
)
returns table (
  chunk_id text,
  doc_id text,
  source_type text,
  court text,
  chamber text,
  norm_rank smallint,
  law_no text,
  article_no text,
  esas_no text,
  karar_no text,
  section_kind text,
  effective_from date,
  effective_to date,
  decision_date date,
  aym_deferral_until date,
  open_texture_flag boolean,
  title text,
  content text,
  source_url text,
  checksum_sha256 text,
  match_score double precision,
  matched_lexemes integer,
  total_lexemes integer,
  and_match boolean
)
language plpgsql
stable
security invoker
set search_path = ''
as $$
declare
  v_limit integer := greatest(1, least(coalesce(p_limit, 6), 25));
  v_clean text;
  v_core text;
  v_lexemes text[];
  v_total_lex integer := 0;
  v_min_needed integer := 1;
  v_or_query_text text;
  v_and_query_text text;
  v_or_q tsquery;
  v_and_q tsquery;
  v_has_law boolean := (p_law_nos is not null and pg_catalog.cardinality(p_law_nos) > 0);
  v_has_art boolean := (p_article_nos is not null and pg_catalog.cardinality(p_article_nos) > 0);
  v_has_esas boolean := (p_esas_no is not null and pg_catalog.btrim(p_esas_no) <> '');
begin
  -- Strip KVKK mask placeholders and punctuation, preserving Turkish letters, digits and '/'
  v_clean := pg_catalog.regexp_replace(coalesce(p_query, ''), '\[[A-Z0-9_]+_MASKELENDI\]', ' ', 'g');
  v_clean := pg_catalog.regexp_replace(v_clean, '[^a-zA-ZçğıöşüÇĞİÖŞÜâîûÂÎÛ0-9\s/]+', ' ', 'g');
  v_clean := pg_catalog.btrim(pg_catalog.regexp_replace(v_clean, '\s+', ' ', 'g'));

  -- Remove generic Turkish statutory filler tokens before stemming so abstention ratio stays strict
  v_core := pg_catalog.regexp_replace(
    ' ' || v_clean || ' ',
    '\s+(sayılı|sayili|kanunu|kanun|hakkında|hakkinda|kapsamında|kapsaminda|göre|gore|olan|veya|için|icin|madde|fıkra|fikra|bent|bendi|kararı|karari|hükmü|hukmu|ilgili|uyarınca|uyarinca|nedir|nasıl|nasil|lütfen|lutfen|tckn|iban|eposta|telefon|m|md)\s+',
    ' ',
    'gi'
  );
  v_core := pg_catalog.btrim(pg_catalog.regexp_replace(v_core, '\s+', ' ', 'g'));
  if v_core = '' then
    v_core := v_clean;
  end if;

  if v_core <> '' then
    select coalesce(pg_catalog.array_agg(distinct lx order by lx), array[]::text[])
      into v_lexemes
      from pg_catalog.unnest(
        pg_catalog.tsvector_to_array(
          pg_catalog.to_tsvector('pg_catalog.turkish'::regconfig, v_core)
        )
      ) as lx
     where pg_catalog.length(lx) >= 2
       and not (v_has_law and lx = any(p_law_nos));
  else
    v_lexemes := array[]::text[];
  end if;

  v_total_lex := coalesce(pg_catalog.cardinality(v_lexemes), 0);
  v_min_needed := case
    when v_total_lex <= 1 then 1
    when v_total_lex = 2 then 2
    else greatest(2, pg_catalog.ceil(v_total_lex * 0.5)::integer)
  end;

  if v_total_lex > 0 then
    select
      pg_catalog.string_agg(pg_catalog.quote_literal(lx), ' | '),
      pg_catalog.string_agg(pg_catalog.quote_literal(lx), ' & ')
    into v_or_query_text, v_and_query_text
    from pg_catalog.unnest(v_lexemes) as lx;

    -- Already stemmed by to_tsvector('turkish'), so parse with 'simple' to prevent double-stemming
    v_or_q := pg_catalog.to_tsquery('pg_catalog.simple'::regconfig, v_or_query_text);
    v_and_q := pg_catalog.to_tsquery('pg_catalog.simple'::regconfig, v_and_query_text);
  end if;

  if v_or_q is null and not v_has_esas and not (v_has_law and v_has_art) then
    return;
  end if;

  return query
  with candidate_ids as (
    -- Branch A: Exact esas_no match (uses partial btree idx_legal_chunks_esas)
    select lc.id
      from public.legal_chunks lc
     where v_has_esas
       and lc.esas_no = p_esas_no
       and lc.effective_from <= p_as_of_date
       and (lc.effective_to is null or lc.effective_to >= p_as_of_date)
       and (lc.decision_date is null or lc.decision_date <= p_as_of_date)
       and (p_court is null or lc.court = p_court)
       and (p_date_from is null or lc.decision_date >= p_date_from)
       and (p_date_to is null or lc.decision_date <= p_date_to)
    union
    -- Branch B: Explicit law_no + article_no match (uses idx_legal_chunks_law_article)
    select lc.id
      from public.legal_chunks lc
     where v_has_law
       and v_has_art
       and lc.law_no = any(p_law_nos)
       and (
         lc.article_no = any(p_article_nos)
         or exists (
           select 1 from pg_catalog.unnest(p_article_nos) as ap
            where lc.article_no like ap || '/%'
         )
       )
       and lc.effective_from <= p_as_of_date
       and (lc.effective_to is null or lc.effective_to >= p_as_of_date)
       and (lc.decision_date is null or lc.decision_date <= p_as_of_date)
       and (p_court is null or lc.court = p_court)
       and (p_date_from is null or lc.decision_date >= p_date_from)
       and (p_date_to is null or lc.decision_date <= p_date_to)
    union
    -- Branch C: Turkish GIN FTS match (uses idx_legal_chunks_fts)
    select sub.id
      from (
        select lc.id
          from public.legal_chunks lc
         where v_or_q is not null
           and pg_catalog.to_tsvector(
                 'pg_catalog.turkish'::regconfig,
                 coalesce(lc.title, '') || ' ' || coalesce(lc.content, '')
               ) @@ v_or_q
           and lc.effective_from <= p_as_of_date
           and (lc.effective_to is null or lc.effective_to >= p_as_of_date)
           and (lc.decision_date is null or lc.decision_date <= p_as_of_date)
           and (p_court is null or lc.court = p_court)
           and (p_esas_no is null or lc.esas_no = p_esas_no)
           and (p_date_from is null or lc.decision_date >= p_date_from)
           and (p_date_to is null or lc.decision_date <= p_date_to)
         order by
           (case when v_has_law and lc.law_no = any(p_law_nos) then 1 else 0 end) desc,
           pg_catalog.ts_rank(
             pg_catalog.to_tsvector(
               'pg_catalog.turkish'::regconfig,
               coalesce(lc.title, '') || ' ' || coalesce(lc.content, '')
             ),
             v_or_q,
             32
           ) desc,
           lc.norm_rank desc
         limit 120
      ) sub
  ),
  scored as (
    select
      lc.chunk_id,
      lc.doc_id,
      lc.source_type,
      lc.court,
      lc.chamber,
      lc.norm_rank,
      lc.law_no,
      lc.article_no,
      lc.esas_no,
      lc.karar_no,
      lc.section_kind,
      lc.effective_from,
      lc.effective_to,
      lc.decision_date,
      lc.aym_deferral_until,
      lc.open_texture_flag,
      lc.title,
      lc.content,
      lc.source_url,
      lc.checksum_sha256,
      (case when v_and_q is not null then t.tsv @@ v_and_q else false end) as is_and_match,
      case
        when v_total_lex = 0 then 0
        else (
          select pg_catalog.count(*)::integer
            from pg_catalog.unnest(v_lexemes) as lx
           where t.tsv @@ pg_catalog.to_tsquery('pg_catalog.simple'::regconfig, pg_catalog.quote_literal(lx))
        )
      end as lex_hits,
      (case when v_or_q is not null then pg_catalog.ts_rank(t.tsv, v_or_q, 32)::double precision else 0.0 end) as fts_rank,
      (case when v_has_art and lc.article_no is not null and lc.article_no = any(p_article_nos) then true else false end) as exact_art_hit,
      (case when v_has_art and lc.article_no is not null and exists (
        select 1 from pg_catalog.unnest(p_article_nos) as ap where lc.article_no like ap || '/%'
      ) then true else false end) as prefix_art_hit
    from candidate_ids ci
    join public.legal_chunks lc on lc.id = ci.id
    cross join lateral (
      select pg_catalog.to_tsvector(
        'pg_catalog.turkish'::regconfig,
        coalesce(lc.title, '') || ' ' || coalesce(lc.content, '')
      ) as tsv
    ) t
  )
  select
    s.chunk_id,
    s.doc_id,
    s.source_type,
    s.court,
    s.chamber,
    s.norm_rank,
    s.law_no,
    s.article_no,
    s.esas_no,
    s.karar_no,
    s.section_kind,
    s.effective_from,
    s.effective_to,
    s.decision_date,
    s.aym_deferral_until,
    s.open_texture_flag,
    s.title,
    s.content,
    s.source_url,
    s.checksum_sha256,
    (
      (case when v_has_esas and s.esas_no = p_esas_no then 50.0 else 0.0 end)
      + (case when v_has_law and s.law_no = any(p_law_nos) then 25.0 else 0.0 end)
      + (case when s.exact_art_hit then 25.0 when s.prefix_art_hit then 14.0 else 0.0 end)
      + (case when s.is_and_match then 18.0 else 0.0 end)
      + (s.lex_hits * 4.0)
      + (s.fts_rank * 20.0)
      + (case when s.source_type in ('case_law', 'aym_decision', 'treaty') then 6.0 else 0.0 end)
      + (case when s.title like '%(TrLaw/%' then 5.0 else 0.0 end)
      + (s.norm_rank * 0.5)
    )::double precision as match_score,
    s.lex_hits as matched_lexemes,
    v_total_lex as total_lexemes,
    s.is_and_match as and_match
  from scored s
  where
    -- Strict abstention gate: prevents spurious single-word matches across 37k+ articles
    (v_has_esas and s.esas_no = p_esas_no)
    or (v_has_law and s.law_no = any(p_law_nos) and (v_total_lex = 0 or s.lex_hits >= 1 or s.exact_art_hit or s.prefix_art_hit))
    or s.is_and_match
    or s.lex_hits >= v_min_needed
  order by match_score desc, s.norm_rank desc, s.chunk_id asc
  limit v_limit;
end;
$$;

-- 4. Explicit least-privilege execution grant (public read-only corpus)
revoke all on function public.search_legal_chunks(text, date, text, text, text[], text[], date, date, integer) from public;
grant execute on function public.search_legal_chunks(text, date, text, text, text[], text[], date, date, integer) to anon, authenticated, service_role;
