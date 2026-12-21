#!/usr/bin/env python3
"""Deterministic, idempotent bulk ingester for Mütalai (Supabase PostgreSQL).

Ingests:
  1. lexifina/turkey-law (CC0-1.0 + 5846 FSEK m.31):
       - law/ (908 kanun)
       - decree-law/ (63 KHK)
       - presidential-decree/ (33 CBK)
       - ottoman/ (9 osmanli)
     Total: 1,013 acts / 36,955 articles -> public.legal_chunks
  2. eonurk/TR-law (MIT) snapshot via lean-tr-law/data/mevzuat_atif_audit.json:
       - 1,174 broken-reference / AYM-annulment findings -> public.citation_audit_flags
     Preserves existing lexifina_turkey_law_cc0 temporal audit rows (11 rows).

Modes:
  --dry-run        Parse & validate all records locally, report stats (no DB writes)
  --push-rest      Upsert batches to Supabase REST API using SUPABASE_URL & SUPABASE_SERVICE_ROLE_KEY
  --export-sql DIR Write deterministic batched SQL files (with ON CONFLICT) to DIR
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

OPEN_TEXTURE_TERMS = (
    "haklı neden",
    "hakli neden",
    "ölçülülük",
    "olcululuk",
    "dürüstlük",
    "durustluk",
    "makul",
    "iyiniyet",
    "iyi niyet",
    "orantılı",
    "orantili",
    "gerektirdiği ölçüde",
    "kamu yararı",
    "kamu yarari",
    "ağır kusur",
    "agir kusur",
)

NON_ARTICLE_FILES = {
    "baslangic.md",
    "dipnotlar.md",
    "degisiklik-notlari.md",
    "yururluk-listesi.md",
    "islenemeyen-hukumler.md",
    "ekler.md",
    "index.txt",
}

NON_ARTICLE_PREFIXES = (
    "yururluk-listesi",
    "degisiklik-notlari",
    "islenemeyen-hukumler",
    "dipnotlar",
    "baslangic",
)

KIND_LABELS = {
    "kanun": "Kanun",
    "khk": "KHK",
    "cbk": "CBK",
    "osmanli": "Osmanlı Kanunu",
}

KIND_NORM_RANK = {
    "kanun": 3,
    "khk": 3,
    "osmanli": 3,
    "cbk": 2,
}

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def tr_lower(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def has_open_texture(text: str) -> bool:
    low = tr_lower(text)
    return any(term in low for term in OPEN_TEXTURE_TERMS)


def parse_article_meta(stem: str) -> tuple[str, str]:
    """Convert filename stem (e.g. 'madde-17', 'gecici-madde-7', 'ek-gecici-madde-1') to (article_no, label)."""
    if stem.startswith("ek-gecici-madde-"):
        num = stem[len("ek-gecici-madde-") :]
        return f"ek-gecici-{num}", f"Ek Geçici Madde {num}"
    if stem.startswith("gecici-madde-"):
        num = stem[len("gecici-madde-") :]
        return f"gecici-{num}", f"Geçici Madde {num}"
    if stem.startswith("ek-madde-"):
        num = stem[len("ek-madde-") :]
        return f"ek-{num}", f"Ek Madde {num}"
    if stem.startswith("mukerrer-madde-"):
        num = stem[len("mukerrer-madde-") :]
        return f"mukerrer-{num}", f"Mükerrer Madde {num}"
    if stem.startswith("madde-"):
        num = stem[len("madde-") :]
        return num, f"Madde {num}"
    return stem, stem.replace("-", " ").title()


def safe_iso_date(published: str, enacted: str) -> str:
    for cand in (published, enacted):
        c = (cand or "").strip()
        if ISO_DATE_RE.match(c):
            return c
    return "1982-11-09"


def sanitize_text(raw: str) -> str:
    # Remove NUL bytes (PostgreSQL rejects 0x00 in text) and normalize line endings
    return raw.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()


def load_turkey_law_chunks(
    turkey_law_dir: Path,
    laws_csv_path: Path | None = None,
    paths_json_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    csv_path = laws_csv_path or (turkey_law_dir / "laws.csv")
    pj_path = paths_json_path or (turkey_law_dir / "data" / "paths.json")

    if not csv_path.exists():
        raise FileNotFoundError(f"laws.csv not found: {csv_path}")
    if not pj_path.exists():
        raise FileNotFoundError(f"data/paths.json not found: {pj_path}")

    path_map: dict[str, str] = json.loads(pj_path.read_text(encoding="utf-8")).get("paths", {})
    chunks: list[dict[str, Any]] = []
    skipped_files: Counter[str] = Counter()
    missing_dirs: list[str] = []
    by_kind_acts: Counter[str] = Counter()
    by_kind_chunks: Counter[str] = Counter()
    seen_ids: set[str] = set()
    max_content_len = 0
    total_bytes = 0
    ot_count = 0

    with csv_path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    for row in rows:
        kind = row["kind"].strip()
        law_no = row["number"].strip()
        raw_slug = (row.get("path") or f"{kind}/{law_no}").strip().strip("/")
        slug_id = raw_slug.split("/", 1)[1] if "/" in raw_slug else law_no
        rel_dir = path_map.get(raw_slug) or path_map.get(f"{kind}/{law_no}") or raw_slug
        act_dir = turkey_law_dir / rel_dir
        if not act_dir.is_dir():
            missing_dirs.append(f"{raw_slug} -> {rel_dir}")
            continue

        by_kind_acts[kind] += 1
        norm_rank = 5 if (kind == "kanun" and law_no == "2709") else KIND_NORM_RANK.get(kind, 3)
        kind_label = KIND_LABELS.get(kind, kind.upper())
        act_title = sanitize_text(row.get("title", ""))[:180]
        eff_from = safe_iso_date(row.get("published", ""), row.get("enacted", ""))
        src_url = (row.get("source") or "").strip() or None
        doc_id = f"tr-{kind}-{slug_id}"

        for md_file in sorted(act_dir.iterdir()):
            if not md_file.is_file():
                continue
            lname = md_file.name.lower()
            if (
                md_file.suffix.lower() != ".md"
                or lname in NON_ARTICLE_FILES
                or lname.startswith(NON_ARTICLE_PREFIXES)
            ):
                skipped_files[lname] += 1
                continue

            content = sanitize_text(md_file.read_text(encoding="utf-8", errors="replace"))
            if not content:
                skipped_files["_empty_md"] += 1
                continue

            stem = md_file.stem
            article_no, article_label = parse_article_meta(stem)
            chunk_id = f"lexifina_tr_law:{kind}:{slug_id}:{stem}:c0"
            if chunk_id in seen_ids:
                raise ValueError(f"Duplicate chunk_id generated: {chunk_id}")
            seen_ids.add(chunk_id)

            title = f"{kind_label} {law_no} {article_label} — {act_title}" if act_title else f"{kind_label} {law_no} {article_label}"
            checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
            ot_flag = has_open_texture(content)
            if ot_flag:
                ot_count += 1

            clen = len(content.encode("utf-8"))
            total_bytes += clen
            if clen > max_content_len:
                max_content_len = clen

            by_kind_chunks[kind] += 1
            chunks.append(
                {
                    "chunk_id": chunk_id,
                    "doc_id": doc_id,
                    "source_type": "statute",
                    "court": None,
                    "chamber": None,
                    "norm_rank": norm_rank,
                    "law_no": law_no,
                    "article_no": article_no,
                    "esas_no": None,
                    "karar_no": None,
                    "section_kind": "provision",
                    "effective_from": eff_from,
                    "effective_to": None,
                    "decision_date": None,
                    "aym_deferral_until": None,
                    "open_texture_flag": ot_flag,
                    "title": title,
                    "content": content,
                    "source_url": src_url,
                    "checksum_sha256": checksum,
                }
            )

    stats = {
        "csv_acts": len(rows),
        "parsed_acts": sum(by_kind_acts.values()),
        "acts_by_kind": dict(by_kind_acts),
        "chunks_total": len(chunks),
        "chunks_by_kind": dict(by_kind_chunks),
        "missing_dirs": len(missing_dirs),
        "missing_dir_samples": missing_dirs[:10],
        "open_texture_chunks": ot_count,
        "content_total_mb": round(total_bytes / (1024 * 1024), 2),
        "max_article_bytes": max_content_len,
        "skipped_non_articles": dict(skipped_files.most_common(10)),
    }
    return chunks, stats


def load_audit_flags(audit_json_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    data = json.loads(audit_json_path.read_text(encoding="utf-8"))
    findings = data.get("all_findings", [])
    rows: list[dict[str, Any]] = []
    verdict_counts: Counter[str] = Counter()
    severity_counts: Counter[str] = Counter()
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    dup_skipped = 0

    for f in findings:
        ai_status = str(f.get("ai_status") or "dogru")
        if ai_status == "tarihsel":
            verdict, severity = ".acikDoku", "amber"
        elif ai_status == "yanlis":
            verdict, severity = ".saglandi", "info"
        else:
            verdict, severity = ".ihlal", "red"

        src_type = sanitize_text(str(f.get("src_type") or "K"))
        src_no = sanitize_text(str(f.get("src_no") or ""))
        src_loc = sanitize_text(str(f.get("src_loc") or "")) or None
        tgt_type = sanitize_text(str(f.get("tgt_type") or "X"))
        tgt_no = sanitize_text(str(f.get("tgt_no") or ""))
        tgt_loc = sanitize_text(str(f.get("tgt_loc") or ""))
        kind = sanitize_text(str(f.get("kind") or "broken_ref"))
        rep_by = sanitize_text(str(f.get("repealed_by") or ""))
        rep_dt = sanitize_text(str(f.get("repealed_date") or ""))
        ai_note = sanitize_text(str(f.get("ai_note") or ""))

        tgt_part = f" ({tgt_loc})" if tgt_loc else ""
        if rep_by or rep_dt:
            rep_part = f" ({rep_by} {rep_dt})".replace("  ", " ")
        else:
            rep_part = ""
        note_part = f" — {ai_note}" if ai_note else ""

        detail = f"{src_type}-{src_no} ({src_loc or 'genel'}) -> {tgt_type}-{tgt_no}{tgt_part} | {kind}{rep_part}{note_part}"
        detail_md5 = hashlib.md5(detail.encode("utf-8")).hexdigest()
        key = ("eonurk_tr_law_mit", src_no, src_loc or "", kind, detail_md5)
        if key in seen_keys:
            dup_skipped += 1
            continue
        seen_keys.add(key)

        verdict_counts[verdict] += 1
        severity_counts[severity] += 1
        rows.append(
            {
                "source_corpus": "eonurk_tr_law_mit",
                "law_no": src_no,
                "article_loc": src_loc,
                "flag_kind": kind,
                "open_texture_verdict": verdict,
                "severity": severity,
                "detail": detail,
                "lean_module": "TrLaw/Corpus/MevzuatAtifAudit.lean",
            }
        )

    stats = {
        "raw_findings": len(findings),
        "deduped_rows": len(rows),
        "duplicates_skipped": dup_skipped,
        "verdicts": dict(verdict_counts),
        "severities": dict(severity_counts),
    }
    return rows, stats


def sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val).replace("'", "''")
    return f"'{s}'"


def export_sql(chunks: list[dict[str, Any]], flags: list[dict[str, Any]], out_dir: Path, batch_size: int = 250) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    chunk_cols = [
        "chunk_id", "doc_id", "source_type", "court", "chamber", "norm_rank",
        "law_no", "article_no", "esas_no", "karar_no", "section_kind",
        "effective_from", "effective_to", "decision_date", "aym_deferral_until",
        "open_texture_flag", "title", "content", "source_url", "checksum_sha256",
    ]
    part = 0
    for i in range(0, len(chunks), batch_size):
        batch = chunks[i : i + batch_size]
        part += 1
        lines = [
            f"insert into public.legal_chunks ({', '.join(chunk_cols)}) values"
        ]
        vals = []
        for r in batch:
            vals.append("  (" + ", ".join(sql_literal(r[c]) for c in chunk_cols) + ")")
        lines.append(",\n".join(vals))
        lines.append(
            "on conflict (chunk_id) do update set\n"
            "  title = excluded.title,\n"
            "  content = excluded.content,\n"
            "  norm_rank = excluded.norm_rank,\n"
            "  article_no = excluded.article_no,\n"
            "  effective_from = excluded.effective_from,\n"
            "  open_texture_flag = excluded.open_texture_flag,\n"
            "  source_url = excluded.source_url,\n"
            "  checksum_sha256 = excluded.checksum_sha256;\n"
        )
        # Split into ~20 batches per file for easy psql / SQL Editor execution
        target = out_dir / f"chunks_{((part - 1) // 20) + 1:02d}.sql"
        mode = "w" if (part - 1) % 20 == 0 else "a"
        with target.open(mode, encoding="utf-8") as wf:
            wf.write("\n".join(lines) + "\n")

    flag_cols = [
        "source_corpus", "law_no", "article_loc", "flag_kind",
        "open_texture_verdict", "severity", "detail", "lean_module",
    ]
    ftarget = out_dir / "citation_audit_flags_eonurk.sql"
    with ftarget.open("w", encoding="utf-8") as wf:
        wf.write("begin;\n")
        wf.write("delete from public.citation_audit_flags where source_corpus = 'eonurk_tr_law_mit';\n")
        for i in range(0, len(flags), batch_size):
            batch = flags[i : i + batch_size]
            wf.write(f"insert into public.citation_audit_flags ({', '.join(flag_cols)}) values\n")
            vals = ["  (" + ", ".join(sql_literal(r[c]) for c in flag_cols) + ")" for r in batch]
            wf.write(",\n".join(vals))
            wf.write("\non conflict do nothing;\n\n")
        wf.write("commit;\n")


def rest_request(url: str, method: str, service_key: str, body: bytes | None = None, extra_headers: dict[str, str] | None = None) -> bytes:
    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                wait = 2 ** (attempt + 1)
                print(f"  [retry {attempt + 1}] HTTP {e.code} waiting {wait}s: {err_body[:160]}", file=sys.stderr)
                time.sleep(wait)
                continue
            raise RuntimeError(f"REST {method} {url} failed HTTP {e.code}: {err_body[:500]}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 3:
                wait = 2 ** (attempt + 1)
                print(f"  [retry {attempt + 1}] network error waiting {wait}s: {e}", file=sys.stderr)
                time.sleep(wait)
                continue
            raise


def push_via_rest(chunks: list[dict[str, Any]], flags: list[dict[str, Any]], batch_size: int = 200) -> None:
    supabase_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not supabase_url or not service_key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY env vars are required for --push-rest")

    print(f"Pushing {len(chunks)} legal_chunks to {supabase_url} in batches of {batch_size}...")
    t0 = time.time()
    for i in range(0, len(chunks), batch_size):
        batch = chunks[i : i + batch_size]
        payload = json.dumps(batch, ensure_ascii=False).encode("utf-8")
        rest_request(
            f"{supabase_url}/rest/v1/legal_chunks?on_conflict=chunk_id",
            "POST",
            service_key,
            body=payload,
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        done = min(i + len(batch), len(chunks))
        if done % 2000 == 0 or done == len(chunks):
            print(f"  legal_chunks: {done}/{len(chunks)} ({time.time() - t0:.1f}s)")

    print("Replacing eonurk_tr_law_mit rows in citation_audit_flags (preserving lexifina_turkey_law_cc0)...")
    rest_request(
        f"{supabase_url}/rest/v1/citation_audit_flags?source_corpus=eq.eonurk_tr_law_mit",
        "DELETE",
        service_key,
        extra_headers={"Prefer": "return=minimal"},
    )
    for i in range(0, len(flags), batch_size):
        batch = flags[i : i + batch_size]
        payload = json.dumps(batch, ensure_ascii=False).encode("utf-8")
        rest_request(
            f"{supabase_url}/rest/v1/citation_audit_flags",
            "POST",
            service_key,
            body=payload,
            extra_headers={"Prefer": "return=minimal"},
        )
        done = min(i + len(batch), len(flags))
        print(f"  citation_audit_flags: {done}/{len(flags)}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Ingest lexifina/turkey-law and mevzuat_atif_audit.json into Mütalai Supabase.")
    ap.add_argument("--turkey-law-dir", type=Path, required=True, help="Path to sparse-checked-out lexifina/turkey-law repo")
    ap.add_argument("--laws-csv", type=Path, default=None, help="Override path to laws.csv")
    ap.add_argument("--paths-json", type=Path, default=None, help="Override path to data/paths.json")
    ap.add_argument("--audit-json", type=Path, required=True, help="Path to lean-tr-law/data/mevzuat_atif_audit.json")
    ap.add_argument("--batch-size", type=int, default=200)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--push-rest", action="store_true")
    ap.add_argument("--export-sql", type=Path, default=None)
    args = ap.parse_args()

    chunks, chunk_stats = load_turkey_law_chunks(args.turkey_law_dir, args.laws_csv, args.paths_json)
    flags, flag_stats = load_audit_flags(args.audit_json)

    print(json.dumps({"chunks": chunk_stats, "audit_flags": flag_stats}, ensure_ascii=False, indent=2))

    if args.export_sql:
        export_sql(chunks, flags, args.export_sql, batch_size=args.batch_size)
        print(f"Exported SQL batches to {args.export_sql}")

    if args.push_rest and not args.dry_run:
        push_via_rest(chunks, flags, batch_size=args.batch_size)
        print("REST ingestion completed.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
