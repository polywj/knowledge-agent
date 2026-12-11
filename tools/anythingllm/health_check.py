"""Inspect AnythingLLM storage for orphaned vectors and consistency issues.

Read-only by default (dry-run). Pass --fix (without --dry-run) to clean up
safe, unambiguous orphans (stop AnythingLLM first when <storage> is
bind-mounted into Docker/Podman on Windows so writes cannot conflict).

Checks performed:
  1. SQLite integrity (`PRAGMA quick_check`) and table counts.
  2. Orphaned LanceDB vectors: rows in LanceDB whose `id` is missing from
     SQLite `document_vectors` (e.g., after a failed `storeVectorResult`).
     Agent `rag-memory` rows are reported separately and never auto-deleted.
  3. Unlinked `document_vectors`: SQLite rows whose `docId` is missing from
     `workspace_documents` and whose vector is not a `rag-memory` entry.
  4. Dangling `document_vectors`: SQLite rows whose `vectorId` no longer exists
     in LanceDB.
  5. Broken `workspace_documents`: rows with zero vectors, missing source JSON
     under `documents/`, duplicate `(workspaceId, docpath)`, or missing workspace.
  6. Orphaned LanceDB tables (table name not matching any `workspaces.slug`)
     and LanceDB fragment / version counts.
  7. Disk hygiene: unembedded `documents/*/*.json` files (informational) and
     orphaned `vector-cache/*.json` files (safe to clean with --fix).
  8. Optional manifest cross-check (`--manifest md/.anythingllm_manifest.json`).

Usage:
    python tools/anythingllm/health_check.py --storage-dir <path>
    python tools/anythingllm/health_check.py --storage-dir <path> --fix --dry-run
    python tools/anythingllm/health_check.py --storage-dir <path> --fix
    python tools/anythingllm/health_check.py --storage-dir <path> --fix --compact
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any
import uuid

AGENT_MEMORY_TITLE = "agent-memory.txt"
AGENT_MEMORY_URL = "file://embed-via-agent.txt"
FRAGMENT_WARN_THRESHOLD = 100
DELETE_BATCH_SIZE = 500


def _safe_stdout(text: str) -> str:
  encoding = getattr(sys.stdout, "encoding", None)
  if not encoding:
    return text
  return text.encode(encoding, errors="backslashreplace").decode(encoding)


def _sql_literal(value: str) -> str:
  return "'" + value.replace("'", "''") + "'"


def _quote_ident(ident: str) -> str:
  return '"' + ident.replace('"', '""') + '"'


def _load_lancedb():
  try:
    import lancedb
  except ModuleNotFoundError as error:
    raise RuntimeError(
        "The 'lancedb' package is required to inspect LanceDB tables. "
        "Install it with: pip install lancedb"
    ) from error
  return lancedb


def _connect_sqlite(db_path: Path, *, readonly: bool) -> sqlite3.Connection:
  if readonly:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
  else:
    conn = sqlite3.connect(db_path)
  conn.row_factory = sqlite3.Row
  return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
  row = conn.execute(
      "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
      (table_name,),
  ).fetchone()
  return row is not None


def _sqlite_columns(conn: sqlite3.Connection, table_name: str) -> dict[str, str]:
  rows = conn.execute(
      f"PRAGMA table_info({_quote_ident(table_name)})"
  ).fetchall()
  return {str(row["name"]).lower(): str(row["name"]) for row in rows}


def _pick_column(
    columns: dict[str, str], candidates: tuple[str, ...]
) -> str | None:
  for candidate in candidates:
    actual = columns.get(candidate.lower())
    if actual is not None:
      return actual
  return None


def _list_lancedb_tables(db: Any) -> list[str]:
  if hasattr(db, "list_tables"):
    response = db.list_tables()
    if hasattr(response, "tables"):
      return [str(name) for name in response.tables]
    return [str(name) for name in response]
  return [str(name) for name in db.table_names()]


def _table_columns(table: Any) -> set[str]:
  schema = getattr(table, "schema", None)
  names = getattr(schema, "names", None)
  return set(names) if names else set()


def _is_agent_memory_row(row: dict[str, Any]) -> bool:
  return (
      row.get("title") == AGENT_MEMORY_TITLE
      or row.get("url") == AGENT_MEMORY_URL
      or row.get("docAuthor") == "@agent"
  )


def _vector_cache_filename(docpath: str) -> str:
  return f"{uuid.uuid5(uuid.NAMESPACE_URL, docpath)}.json"


def _format_bytes(size: int) -> str:
  value = float(size)
  for unit in ("B", "KB", "MB", "GB"):
    if value < 1024 or unit == "GB":
      return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
    value /= 1024
  return f"{size} B"


def _inspect_lancedb_table(table: Any, table_name: str) -> dict[str, Any]:
  total = int(table.count_rows())
  columns = _table_columns(table)
  if columns and "id" not in columns:
    raise RuntimeError(
        f"LanceDB table {table_name!r} schema is missing required 'id' column "
        f"(found: {sorted(columns)})"
    )
  wanted = ["id", "title", "url", "docAuthor"]
  selected = [col for col in wanted if not columns or col in columns]

  rows: list[dict[str, Any]] = []
  if total > 0:
    query = table.search()
    if selected:
      query = query.select(selected)
    rows = query.limit(total).to_list()

  fragments: int | None = None
  try:
    lance_ds = table.to_lance()
    fragments = len(lance_ds.get_fragments())
  except Exception:
    fragments = None

  versions: int | None = None
  try:
    versions = len(table.list_versions())
  except Exception:
    versions = None

  return {
      "total_rows": total,
      "rows": rows,
      "fragments": fragments,
      "versions": versions,
  }


def _scan_documents_dir(documents_dir: Path) -> dict[str, int]:
  """Return {posix_docpath: file_size} for all JSON files under documents/."""
  docs: dict[str, int] = {}
  if not documents_dir.is_dir():
    return docs
  for root, dirs, files in os.walk(documents_dir):
    dirs.sort()
    root_path = Path(root)
    for name in sorted(files):
      if not name.lower().endswith(".json"):
        continue
      entry = root_path / name
      if not entry.is_file():
        continue
      rel = entry.relative_to(documents_dir).as_posix()
      try:
        size = entry.stat().st_size
      except OSError:
        size = 0
      docs[rel] = size
  return docs


def _scan_vector_cache_dir(vector_cache_dir: Path) -> dict[str, int]:
  """Return {filename: file_size} for all JSON files in vector-cache/."""
  files: dict[str, int] = {}
  if not vector_cache_dir.is_dir():
    return files
  for entry in sorted(vector_cache_dir.iterdir()):
    if entry.is_file() and entry.suffix.lower() == ".json":
      try:
        size = entry.stat().st_size
      except OSError:
        size = 0
      files[entry.name] = size
  return files


def _batched(items: list[str], size: int) -> list[list[str]]:
  return [items[i : i + size] for i in range(0, len(items), size)]


def inspect_storage(
    *,
    db_path: Path | None,
    lancedb_dir: Path | None,
    documents_dir: Path | None = None,
    vector_cache_dir: Path | None = None,
    manifest_path: Path | None = None,
    workspace: str | None = None,
    skip_lancedb: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Inspect storage and return (report, fix_plan) without modifying disk."""
  report: dict[str, Any] = {
      "summary": {},
      "issues": {},
      "warnings": {},
  }
  fix_plan: dict[str, Any] = {
      "delete_lancedb_ids": defaultdict(list),  # table_name -> [vector_id]
      "delete_sqlite_vector_ids": [],  # [vector_id]
      "delete_vector_cache_files": [],  # [Path]
      "compact_tables": [],  # [table_name]
  }

  workspaces_by_id: dict[int, str] = {}
  workspaces_by_slug: dict[str, int] = {}
  ws_docs: list[dict[str, Any]] = []
  ws_docs_by_doc_id: dict[str, dict[str, Any]] = {}
  all_doc_vectors: list[tuple[str, str]] = []  # (docId, vectorId)
  vector_id_to_doc_ids: dict[str, list[str]] = defaultdict(list)
  doc_id_to_vector_ids: dict[str, list[str]] = defaultdict(list)
  sqlite_available = db_path is not None and db_path.is_file()
  has_doc_vectors_table = False
  has_ws_docs_table = False
  has_workspaces_table = False

  if sqlite_available:
    with closing(_connect_sqlite(db_path, readonly=True)) as conn:
      quick_check_rows = [
          str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()
      ]
      if quick_check_rows != ["ok"]:
        report["issues"]["sqlite_integrity"] = quick_check_rows
      report["summary"]["sqlite_quick_check"] = (
          "ok" if quick_check_rows == ["ok"] else quick_check_rows
      )

      has_workspaces_table = _table_exists(conn, "workspaces")
      if has_workspaces_table:
        ws_cols = _sqlite_columns(conn, "workspaces")
        ws_id_col = _pick_column(ws_cols, ("id",))
        ws_slug_col = _pick_column(ws_cols, ("slug",))
        if ws_id_col and ws_slug_col:
          for row in conn.execute(
              f"SELECT {_quote_ident(ws_id_col)} AS id, "
              f"{_quote_ident(ws_slug_col)} AS slug FROM workspaces"
          ):
            ws_id = int(row["id"])
            slug = str(row["slug"])
            workspaces_by_id[ws_id] = slug
            workspaces_by_slug[slug] = ws_id

      if workspace and has_workspaces_table and workspace not in workspaces_by_slug:
        raise RuntimeError(
            f"Workspace slug {workspace!r} not found in SQLite workspaces table"
        )

      has_ws_docs_table = _table_exists(conn, "workspace_documents")
      if has_ws_docs_table:
        wd_cols = _sqlite_columns(conn, "workspace_documents")
        wd_doc_id = _pick_column(wd_cols, ("docId", "doc_id"))
        wd_docpath = _pick_column(wd_cols, ("docpath", "doc_path"))
        wd_filename = _pick_column(wd_cols, ("filename",))
        wd_ws_id = _pick_column(wd_cols, ("workspaceId", "workspace_id"))
        if wd_doc_id and wd_docpath and wd_ws_id:
          fn_expr = _quote_ident(wd_filename) if wd_filename else "NULL"
          for row in conn.execute(
              f"SELECT {_quote_ident(wd_doc_id)} AS doc_id, "
              f"{_quote_ident(wd_docpath)} AS docpath, "
              f"{fn_expr} AS filename, "
              f"{_quote_ident(wd_ws_id)} AS workspace_id "
              "FROM workspace_documents"
          ):
            ws_id = int(row["workspace_id"])
            slug = workspaces_by_id.get(ws_id)
            rec = {
                "doc_id": str(row["doc_id"]),
                "docpath": str(row["docpath"]),
                "filename": str(row["filename"] or ""),
                "workspace_id": ws_id,
                "workspace": slug,
            }
            ws_docs.append(rec)
            ws_docs_by_doc_id[rec["doc_id"]] = rec

      has_doc_vectors_table = _table_exists(conn, "document_vectors")
      if has_doc_vectors_table:
        dv_cols = _sqlite_columns(conn, "document_vectors")
        dv_doc_id = _pick_column(dv_cols, ("docId", "doc_id"))
        dv_vec_id = _pick_column(dv_cols, ("vectorId", "vector_id"))
        if dv_doc_id and dv_vec_id:
          for row in conn.execute(
              f"SELECT {_quote_ident(dv_doc_id)} AS doc_id, "
              f"{_quote_ident(dv_vec_id)} AS vector_id "
              "FROM document_vectors"
          ):
            doc_id = str(row["doc_id"])
            vec_id = str(row["vector_id"])
            all_doc_vectors.append((doc_id, vec_id))
            vector_id_to_doc_ids[vec_id].append(doc_id)
            doc_id_to_vector_ids[doc_id].append(vec_id)

      if _table_exists(conn, "memories"):
        mem_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        report["summary"]["personalization_memories"] = int(mem_count)

  report["summary"]["workspaces"] = len(workspaces_by_id)
  report["summary"]["workspace_documents"] = len(ws_docs)
  report["summary"]["sqlite_document_vectors"] = len(all_doc_vectors)

  # Inspect LanceDB tables.
  lancedb_inspected = False
  inspected_lancedb_tables: set[str] = set()
  all_lancedb_vector_ids: set[str] = set()
  lancedb_rows_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
  rag_memory_vector_ids: set[str] = set()
  lancedb_table_stats: dict[str, dict[str, Any]] = {}
  orphaned_lancedb_tables: list[str] = []
  orphaned_lancedb_groups: list[dict[str, Any]] = []
  untracked_memory_rows: list[dict[str, Any]] = []
  duplicate_lancedb_ids: dict[str, int] = {}
  fragmented_tables: list[dict[str, Any]] = []

  if not skip_lancedb and lancedb_dir is not None and lancedb_dir.is_dir():
    lancedb = _load_lancedb()
    db = lancedb.connect(str(lancedb_dir))
    table_names = sorted(_list_lancedb_tables(db))
    lancedb_inspected = True

    if workspace:
      target_tables = [name for name in table_names if name == workspace]
      if not target_tables and not sqlite_available:
        raise RuntimeError(
            f"Workspace table {workspace!r} not found in LanceDB"
        )
    else:
      target_tables = table_names

    for name in target_tables:
      is_orphaned_table = has_workspaces_table and name not in workspaces_by_slug
      if is_orphaned_table:
        orphaned_lancedb_tables.append(name)

      table = db.open_table(name)
      info = _inspect_lancedb_table(table, name)
      inspected_lancedb_tables.add(name)
      lancedb_table_stats[name] = {
          "rows": info["total_rows"],
          "fragments": info["fragments"],
          "versions": info["versions"],
      }
      if (
          not is_orphaned_table
          and info["fragments"] is not None
          and info["fragments"] >= FRAGMENT_WARN_THRESHOLD
      ):
        fragmented_tables.append({
            "table": name,
            "fragments": info["fragments"],
            "rows": info["total_rows"],
            "versions": info["versions"],
        })
        fix_plan["compact_tables"].append(name)

      seen_in_table: Counter[str] = Counter()
      orphan_by_title: dict[str, list[str]] = defaultdict(list)

      for row in info["rows"]:
        vid = str(row.get("id", "") or "")
        if not vid:
          continue
        seen_in_table[vid] += 1
        all_lancedb_vector_ids.add(vid)
        lancedb_rows_by_id[vid] = (name, row)
        is_memory = _is_agent_memory_row(row)
        if is_memory:
          rag_memory_vector_ids.add(vid)

        if (
            not is_orphaned_table
            and has_doc_vectors_table
            and vid not in vector_id_to_doc_ids
        ):
          if is_memory:
            untracked_memory_rows.append({
                "workspace": name,
                "id": vid,
                "title": str(row.get("title") or ""),
            })
          else:
            title = str(row.get("title") or "(untitled)")
            orphan_by_title[title].append(vid)

      if info["total_rows"] > 0 and not seen_in_table:
        raise RuntimeError(
            f"LanceDB table {name!r} has {info['total_rows']} row(s) but no "
            "readable 'id' values; aborting to avoid false-positive deletions"
        )

      dups = sum(count - 1 for count in seen_in_table.values() if count > 1)
      if dups:
        duplicate_lancedb_ids[name] = dups

      if not is_orphaned_table:
        for title, vids in sorted(
            orphan_by_title.items(), key=lambda kv: (-len(kv[1]), kv[0])
        ):
          unique_vids = list(dict.fromkeys(vids))
          orphaned_lancedb_groups.append({
              "workspace": name,
              "title": title,
              "count": len(unique_vids),
          })
          fix_plan["delete_lancedb_ids"][name].extend(unique_vids)

  report["summary"]["lancedb_tables"] = lancedb_table_stats
  report["summary"]["rag_memory_vectors"] = len(rag_memory_vector_ids)

  if orphaned_lancedb_groups:
    report["issues"]["orphaned_lancedb_vectors"] = orphaned_lancedb_groups
  if untracked_memory_rows:
    report["warnings"]["untracked_rag_memory_vectors"] = untracked_memory_rows
  if orphaned_lancedb_tables:
    report["warnings"]["orphaned_lancedb_tables"] = orphaned_lancedb_tables
  if duplicate_lancedb_ids:
    report["issues"]["duplicate_lancedb_ids"] = duplicate_lancedb_ids
  if fragmented_tables:
    report["warnings"]["fragmented_lancedb_tables"] = fragmented_tables

  # Check SQLite document_vectors against workspace_documents and LanceDB.
  dangling_vector_ids: set[str] = set()
  if sqlite_available and has_doc_vectors_table:
    # 1. Dangling document_vectors (vectorId missing in LanceDB).
    if lancedb_inspected:
      missing_by_doc: dict[str, list[str]] = defaultdict(list)
      missing_tables_counts: Counter[str] = Counter()
      for doc_id, vec_id in all_doc_vectors:
        doc_rec = ws_docs_by_doc_id.get(doc_id)
        if doc_rec is not None:
          ws_slug = doc_rec["workspace"]
          if workspace and ws_slug != workspace:
            continue
          if ws_slug is None:
            continue
          if ws_slug not in inspected_lancedb_tables:
            missing_tables_counts[ws_slug] += 1
            continue
        elif workspace:
          # When scoped to one workspace, all_lancedb_vector_ids omits other tables.
          continue
        if vec_id not in all_lancedb_vector_ids:
          label = doc_rec["docpath"] if doc_rec else f"(unlinked docId={doc_id})"
          missing_by_doc[label].append(vec_id)
          dangling_vector_ids.add(vec_id)
      if missing_tables_counts:
        report["issues"]["missing_lancedb_tables"] = [
            {"workspace": ws_slug, "sqlite_vectors": count}
            for ws_slug, count in sorted(missing_tables_counts.items())
        ]
      if missing_by_doc:
        dangling_list = []
        for label, vids in sorted(
            missing_by_doc.items(), key=lambda kv: (-len(kv[1]), kv[0])
        ):
          unique_vids = list(dict.fromkeys(vids))
          dangling_list.append({"document": label, "count": len(unique_vids)})
          fix_plan["delete_sqlite_vector_ids"].extend(unique_vids)
        report["issues"]["dangling_sqlite_document_vectors"] = dangling_list

    # 2. Unlinked document_vectors (docId missing in workspace_documents, and not rag-memory).
    if has_ws_docs_table:
      unlinked_by_doc: dict[tuple[str, str], list[tuple[str | None, str]]] = defaultdict(list)
      for doc_id, vec_id in all_doc_vectors:
        if doc_id in ws_docs_by_doc_id:
          continue
        if vec_id in rag_memory_vector_ids:
          continue
        table_row = lancedb_rows_by_id.get(vec_id)
        if workspace and (table_row is None or table_row[0] != workspace):
          continue
        if not lancedb_inspected:
          # Without LanceDB we cannot distinguish rag-memory vectors from unlinked doc vectors.
          continue
        if table_row is None:
          # Already reported under dangling_sqlite_document_vectors.
          continue
        table_name, row = table_row
        if table_name in orphaned_lancedb_tables:
          continue
        title = str(row.get("title") or "(untitled)")
        unlinked_by_doc[(doc_id, f"{table_name}:{title}")].append((table_name, vec_id))

      if unlinked_by_doc:
        unlinked_list = []
        for (doc_id, label), items in sorted(
            unlinked_by_doc.items(), key=lambda kv: (-len(kv[1]), kv[0])
        ):
          unlinked_list.append({
              "doc_id": doc_id,
              "source": label,
              "count": len(items),
          })
          for table_name, vid in items:
            if table_name:
              fix_plan["delete_lancedb_ids"][table_name].append(vid)
            fix_plan["delete_sqlite_vector_ids"].append(vid)
        report["issues"]["unlinked_document_vectors"] = unlinked_list

  # Check workspace_documents integrity.
  filtered_ws_docs = [
      rec for rec in ws_docs if not workspace or rec["workspace"] == workspace
  ]
  if sqlite_available and has_ws_docs_table:
    orphaned_ws_docs = [
        rec for rec in filtered_ws_docs if rec["workspace"] is None
    ]
    if orphaned_ws_docs:
      report["issues"]["orphaned_workspace_documents"] = orphaned_ws_docs

    if has_doc_vectors_table:
      zero_vec_docs = []
      for rec in filtered_ws_docs:
        vec_ids = doc_id_to_vector_ids.get(rec["doc_id"]) or []
        live_vec_ids = [v for v in vec_ids if v not in dangling_vector_ids]
        if not live_vec_ids:
          zero_vec_docs.append({
              "workspace": rec["workspace"],
              "doc_id": rec["doc_id"],
              "docpath": rec["docpath"],
          })
      if zero_vec_docs:
        report["issues"]["zero_vector_workspace_documents"] = zero_vec_docs

    by_ws_path: dict[tuple[int, str], list[str]] = defaultdict(list)
    for rec in filtered_ws_docs:
      by_ws_path[(rec["workspace_id"], rec["docpath"])].append(rec["doc_id"])
    dup_ws_docs = [
        {
            "workspace": workspaces_by_id.get(ws_id, str(ws_id)),
            "docpath": docpath,
            "count": len(doc_ids),
            "doc_ids": doc_ids,
        }
        for (ws_id, docpath), doc_ids in sorted(by_ws_path.items())
        if len(doc_ids) > 1
    ]
    if dup_ws_docs:
      report["issues"]["duplicate_workspace_documents"] = dup_ws_docs

  # Check documents/ and vector-cache/ on disk.
  disk_docs = _scan_documents_dir(documents_dir) if documents_dir else {}
  if documents_dir is not None and documents_dir.is_dir():
    report["summary"]["disk_documents"] = len(disk_docs)
    all_ws_docpaths = {rec["docpath"] for rec in ws_docs}

    if sqlite_available and has_ws_docs_table:
      missing_src = [
          {
              "workspace": rec["workspace"],
              "doc_id": rec["doc_id"],
              "docpath": rec["docpath"],
          }
          for rec in filtered_ws_docs
          if rec["docpath"] not in disk_docs
      ]
      if missing_src:
        report["warnings"]["missing_source_documents"] = missing_src

      unembedded = [
          {"docpath": rel, "size_bytes": size}
          for rel, size in sorted(disk_docs.items())
          if rel not in all_ws_docpaths
      ]
      if unembedded:
        report["warnings"]["unembedded_documents"] = unembedded

  if vector_cache_dir is not None and vector_cache_dir.is_dir():
    cache_files = _scan_vector_cache_dir(vector_cache_dir)
    report["summary"]["vector_cache_files"] = len(cache_files)
    report["summary"]["vector_cache_bytes"] = sum(cache_files.values())

    # Require both documents/ and SQLite (and no --workspace scope filter, since
    # vector-cache/ is global) so we never false-positive or touch other workspaces.
    if (
        not workspace
        and sqlite_available
        and has_ws_docs_table
        and documents_dir is not None
        and documents_dir.is_dir()
    ):
      referenced_docpaths = set(disk_docs.keys()) | {
          rec["docpath"] for rec in ws_docs
      }
      expected_cache = {
          _vector_cache_filename(docpath) for docpath in referenced_docpaths
      }
      orphaned_cache = [
          {"filename": fname, "size_bytes": size}
          for fname, size in sorted(cache_files.items())
          if fname not in expected_cache
      ]
      if orphaned_cache:
        report["issues"]["orphaned_vector_cache"] = orphaned_cache
        fix_plan["delete_vector_cache_files"] = [
            vector_cache_dir / item["filename"] for item in orphaned_cache
        ]

  # Optional manifest cross-check.
  if manifest_path is not None:
    try:
      manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
      raise RuntimeError(
          f"Invalid JSON in manifest {manifest_path}: {error}"
      ) from error
    if not isinstance(manifest, dict):
      raise RuntimeError(
          f"Manifest file must contain a JSON object: {manifest_path}"
      )
    manifest_docs: dict[str, dict[str, Any]] = manifest.get("docs") or {}
    report["summary"]["manifest_docs"] = len(manifest_docs)

    if manifest.get("pending"):
      report["warnings"]["manifest_pending"] = manifest["pending"]
    if manifest.get("pending_cleanup"):
      report["warnings"]["manifest_pending_cleanup"] = manifest["pending_cleanup"]
    if manifest.get("resync"):
      resync = manifest["resync"]
      report["warnings"]["manifest_resync_in_progress"] = {
          "workspace": resync.get("workspace"),
          "completed_count": len(resync.get("completed") or []),
      }

    if sqlite_available and has_ws_docs_table:
      target_ws_docs = filtered_ws_docs
      ws_docpaths = {rec["docpath"] for rec in target_ws_docs}
      manifest_locations = {
          doc.get("doc_location")
          for doc in manifest_docs.values()
          if isinstance(doc, dict) and doc.get("doc_location")
      }
      missing_in_ws = [
          {"rel_key": key, "doc_location": doc.get("doc_location")}
          for key, doc in sorted(manifest_docs.items())
          if isinstance(doc, dict)
          and doc.get("doc_location")
          and doc.get("doc_location") not in ws_docpaths
      ]
      if missing_in_ws:
        report["issues"]["manifest_missing_in_workspace"] = missing_in_ws

      untracked_in_manifest = [
          {"workspace": rec["workspace"], "docpath": rec["docpath"]}
          for rec in target_ws_docs
          if rec["docpath"] not in manifest_locations
      ]
      if untracked_in_manifest:
        report["warnings"]["workspace_docs_not_in_manifest"] = untracked_in_manifest

  # Deduplicate fix_plan lists cleanly.
  fix_plan["delete_lancedb_ids"] = {
      table: list(dict.fromkeys(vids))
      for table, vids in fix_plan["delete_lancedb_ids"].items()
      if vids
  }
  fix_plan["delete_sqlite_vector_ids"] = list(
      dict.fromkeys(fix_plan["delete_sqlite_vector_ids"])
  )
  fix_plan["compact_tables"] = list(dict.fromkeys(fix_plan["compact_tables"]))

  return report, fix_plan


def apply_fixes(
    fix_plan: dict[str, Any],
    *,
    db_path: Path | None,
    lancedb_dir: Path | None,
    dry_run: bool,
    compact: bool,
) -> list[str]:
  """Apply (or preview when dry_run=True) safe cleanups from fix_plan."""
  actions: list[str] = []
  touched_tables: set[str] = set()

  lancedb_deletes: dict[str, list[str]] = fix_plan["delete_lancedb_ids"]
  if lancedb_deletes and lancedb_dir is not None and lancedb_dir.is_dir():
    db = None if dry_run else _load_lancedb().connect(str(lancedb_dir))
    for table_name, vids in sorted(lancedb_deletes.items()):
      if not dry_run and db is not None:
        table = db.open_table(table_name)
        for batch in _batched(vids, DELETE_BATCH_SIZE):
          in_list = ", ".join(_sql_literal(v) for v in batch)
          table.delete(f"id IN ({in_list})")
      touched_tables.add(table_name)
      prefix = "Would delete" if dry_run else "Deleted"
      actions.append(
          f"{prefix} {len(vids)} orphaned vector(s) from LanceDB table {table_name!r}"
      )

  sqlite_deletes: list[str] = fix_plan["delete_sqlite_vector_ids"]
  if sqlite_deletes and db_path is not None and db_path.is_file():
    if not dry_run:
      with closing(_connect_sqlite(db_path, readonly=False)) as conn:
        if not _table_exists(conn, "document_vectors"):
          raise RuntimeError("SQLite table 'document_vectors' not found during cleanup")
        dv_cols = _sqlite_columns(conn, "document_vectors")
        vec_col = _pick_column(dv_cols, ("vectorId", "vector_id"))
        if vec_col is None:
          raise RuntimeError(
              "SQLite table 'document_vectors' is missing 'vectorId' column during cleanup"
          )
        conn.executemany(
            f"DELETE FROM document_vectors WHERE {_quote_ident(vec_col)} = ?",
            [(vid,) for vid in sqlite_deletes],
        )
        conn.commit()
    prefix = "Would delete" if dry_run else "Deleted"
    actions.append(
        f"{prefix} {len(sqlite_deletes)} orphaned/dangling row(s) from SQLite document_vectors"
    )

  cache_deletes: list[Path] = fix_plan["delete_vector_cache_files"]
  if cache_deletes:
    total_bytes = sum(p.stat().st_size for p in cache_deletes if p.exists())
    if not dry_run:
      for path in cache_deletes:
        path.unlink(missing_ok=True)
    prefix = "Would delete" if dry_run else "Deleted"
    actions.append(
        f"{prefix} {len(cache_deletes)} orphaned vector-cache file(s) "
        f"({_format_bytes(total_bytes)})"
    )

  if compact and lancedb_dir is not None and lancedb_dir.is_dir():
    tables_to_compact = sorted(
        set(fix_plan["compact_tables"]) | touched_tables
    )
    if tables_to_compact:
      db = None if dry_run else _load_lancedb().connect(str(lancedb_dir))
      for table_name in tables_to_compact:
        if not dry_run and db is not None:
          table = db.open_table(table_name)
          table.optimize()
        prefix = "Would optimize/compact" if dry_run else "Optimized/compacted"
        actions.append(f"{prefix} LanceDB table {table_name!r}")

  return actions


def _print_report(
    report: dict[str, Any],
    fix_plan: dict[str, Any],
    actions: list[str],
    *,
    fix_requested: bool,
    dry_run: bool,
) -> None:
  summary = report["summary"]
  print("AnythingLLM Storage Health Check")
  print("=" * 60)
  if "sqlite_quick_check" in summary:
    print(f"SQLite quick_check:        {summary['sqlite_quick_check']}")
  print(f"Workspaces:                {summary.get('workspaces', 0)}")
  print(f"Workspace documents:       {summary.get('workspace_documents', 0)}")
  print(f"SQLite document_vectors:   {summary.get('sqlite_document_vectors', 0)}")
  if "personalization_memories" in summary:
    print(f"Personalization memories:  {summary['personalization_memories']}")
  if "rag_memory_vectors" in summary:
    print(f"Agent rag-memory vectors:  {summary['rag_memory_vectors']}")
  if "disk_documents" in summary:
    print(f"Document JSONs on disk:    {summary['disk_documents']}")
  if "vector_cache_files" in summary:
    print(
        f"Vector-cache files:        {summary['vector_cache_files']} "
        f"({_format_bytes(summary.get('vector_cache_bytes', 0))})"
    )
  if "manifest_docs" in summary:
    print(f"Manifest tracked docs:     {summary['manifest_docs']}")

  lancedb_tables = summary.get("lancedb_tables") or {}
  if lancedb_tables:
    print("LanceDB tables:")
    for name, stats in sorted(lancedb_tables.items()):
      extras = []
      if stats["fragments"] is not None:
        extras.append(f"fragments={stats['fragments']}")
      if stats["versions"] is not None:
        extras.append(f"versions={stats['versions']}")
      extra_str = f" ({', '.join(extras)})" if extras else ""
      print(_safe_stdout(f"  - {name}: {stats['rows']} row(s){extra_str}"))

  issues = report["issues"]
  warnings = report["warnings"]

  print()
  if not issues:
    print("Issues: NONE")
  else:
    print(f"Issues ({len(issues)} category/categories):")
    for key, val in issues.items():
      if key == "orphaned_lancedb_vectors":
        total = sum(item["count"] for item in val)
        print(f"  [FIXABLE] Orphaned LanceDB vectors ({total} row(s)):")
        for item in val:
          print(
              _safe_stdout(
                  f"    - workspace={item['workspace']} count={item['count']} "
                  f"title={item['title']!r}"
              )
          )
      elif key == "dangling_sqlite_document_vectors":
        total = sum(item["count"] for item in val)
        print(f"  [FIXABLE] Dangling SQLite document_vectors ({total} row(s) missing in LanceDB):")
        for item in val[:20]:
          print(_safe_stdout(f"    - {item['document']}: {item['count']} row(s)"))
        if len(val) > 20:
          print(f"    ... and {len(val) - 20} more document(s)")
      elif key == "unlinked_document_vectors":
        total = sum(item["count"] for item in val)
        print(f"  [FIXABLE] Unlinked document_vectors ({total} row(s), docId not in workspace_documents):")
        for item in val[:20]:
          print(
              _safe_stdout(
                  f"    - docId={item['doc_id']} source={item['source']} "
                  f"count={item['count']}"
              )
          )
        if len(val) > 20:
          print(f"    ... and {len(val) - 20} more docId(s)")
      elif key == "orphaned_vector_cache":
        total_bytes = sum(item["size_bytes"] for item in val)
        print(
            f"  [FIXABLE] Orphaned vector-cache files: {len(val)} file(s) "
            f"({_format_bytes(total_bytes)})"
        )
      elif key == "missing_lancedb_tables":
        print(f"  [MANUAL] Workspaces missing LanceDB table ({len(val)}):")
        for item in val:
          print(
              _safe_stdout(
                  f"    - workspace={item['workspace']} "
                  f"sqlite_vectors={item['sqlite_vectors']}"
              )
          )
      elif key == "zero_vector_workspace_documents":
        print(f"  [MANUAL] Workspace documents with 0 vectors ({len(val)}):")
        for item in val[:20]:
          print(_safe_stdout(f"    - workspace={item['workspace']} docpath={item['docpath']}"))
        if len(val) > 20:
          print(f"    ... and {len(val) - 20} more")
      elif key == "duplicate_workspace_documents":
        print(f"  [MANUAL] Duplicate workspace_documents ({len(val)}):")
        for item in val[:20]:
          print(
              _safe_stdout(
                  f"    - workspace={item['workspace']} docpath={item['docpath']} "
                  f"count={item['count']}"
              )
          )
      elif key == "manifest_missing_in_workspace":
        print(f"  [MANUAL] Manifest docs missing in workspace_documents ({len(val)}):")
        for item in val[:20]:
          print(_safe_stdout(f"    - {item['rel_key']} ({item['doc_location']})"))
        if len(val) > 20:
          print(f"    ... and {len(val) - 20} more")
      else:
        print(_safe_stdout(f"  [MANUAL] {key}: {val}"))

  if warnings:
    print()
    print(f"Warnings ({len(warnings)} category/categories):")
    for key, val in warnings.items():
      if key == "unembedded_documents":
        total_bytes = sum(item["size_bytes"] for item in val)
        print(
            f"  - Unembedded uploaded documents on disk: {len(val)} file(s) "
            f"({_format_bytes(total_bytes)})"
        )
        for item in val[:10]:
          print(
              _safe_stdout(
                  f"      {item['docpath']} ({_format_bytes(item['size_bytes'])})"
              )
          )
        if len(val) > 10:
          print(f"      ... and {len(val) - 10} more")
      elif key == "fragmented_lancedb_tables":
        for item in val:
          print(
              _safe_stdout(
                  f"  - Fragmented LanceDB table {item['table']!r}: "
                  f"{item['fragments']} fragments across {item['rows']} rows "
                  "(pass --fix --compact to optimize)"
              )
          )
      elif key == "missing_source_documents":
        print(f"  - Workspace documents missing source JSON under documents/: {len(val)}")
        for item in val[:10]:
          print(_safe_stdout(f"      workspace={item['workspace']} docpath={item['docpath']}"))
        if len(val) > 10:
          print(f"      ... and {len(val) - 10} more")
      elif key == "untracked_rag_memory_vectors":
        print(
            f"  - Agent rag-memory vectors in LanceDB without SQLite document_vectors: "
            f"{len(val)} (preserved; review with inspect_memories.py)"
        )
      elif key == "workspace_docs_not_in_manifest":
        print(f"  - Workspace documents not tracked in manifest: {len(val)}")
      else:
        print(_safe_stdout(f"  - {key}: {val}"))

  has_fixable = bool(
      fix_plan["delete_lancedb_ids"]
      or fix_plan["delete_sqlite_vector_ids"]
      or fix_plan["delete_vector_cache_files"]
  )
  print()
  if actions:
    header = "Planned cleanup (dry-run; no changes made):" if dry_run else "Applied cleanup:"
    print(header)
    for line in actions:
      print(_safe_stdout(f"  - {line}"))
  elif has_fixable and not fix_requested:
    print("Run with --fix --dry-run to preview cleanup, or --fix (with AnythingLLM stopped) to repair.")


def _resolve_paths(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> tuple[Path | None, Path | None, Path | None, Path | None, Path | None]:
  storage_dir = args.storage_dir
  if storage_dir is None:
    env_storage = os.environ.get("ANYTHINGLLM_STORAGE_DIR", "").strip()
    if env_storage:
      storage_dir = Path(env_storage)

  if storage_dir is None and args.db_path is None and args.lancedb_dir is None:
    parser.error(
        "Provide --storage-dir (or set ANYTHINGLLM_STORAGE_DIR), --db-path, or --lancedb-dir"
    )
  if storage_dir is not None and not storage_dir.is_dir():
    parser.error(f"--storage-dir must be an existing directory: {storage_dir}")
  if args.db_path is not None and not args.db_path.is_file():
    parser.error(f"--db-path must be an existing file: {args.db_path}")
  if args.lancedb_dir is not None and not args.lancedb_dir.is_dir():
    parser.error(f"--lancedb-dir must be an existing directory: {args.lancedb_dir}")
  if args.documents_dir is not None and not args.documents_dir.is_dir():
    parser.error(f"--documents-dir must be an existing directory: {args.documents_dir}")
  if args.vector_cache_dir is not None and not args.vector_cache_dir.is_dir():
    parser.error(
        f"--vector-cache-dir must be an existing directory: {args.vector_cache_dir}"
    )
  if args.manifest is not None and not args.manifest.is_file():
    parser.error(f"--manifest must be an existing file: {args.manifest}")

  db_path = args.db_path or (storage_dir / "anythingllm.db" if storage_dir else None)
  lancedb_dir = args.lancedb_dir or (storage_dir / "lancedb" if storage_dir else None)
  documents_dir = args.documents_dir or (storage_dir / "documents" if storage_dir else None)
  vector_cache_dir = args.vector_cache_dir or (
      storage_dir / "vector-cache" if storage_dir else None
  )

  has_db = db_path is not None and db_path.is_file()
  has_lance = lancedb_dir is not None and lancedb_dir.is_dir()
  if not has_db and not has_lance:
    parser.error(f"Neither anythingllm.db nor lancedb/ found under: {storage_dir}")

  return db_path, lancedb_dir, documents_dir, vector_cache_dir, args.manifest


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description=__doc__,
      formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
      "--storage-dir",
      type=Path,
      default=None,
      help="AnythingLLM storage directory (defaults to $ANYTHINGLLM_STORAGE_DIR)",
  )
  parser.add_argument(
      "--db-path",
      type=Path,
      default=None,
      help="Override SQLite DB path (default: <storage-dir>/anythingllm.db)",
  )
  parser.add_argument(
      "--lancedb-dir",
      type=Path,
      default=None,
      help="Override LanceDB directory (default: <storage-dir>/lancedb)",
  )
  parser.add_argument(
      "--documents-dir",
      type=Path,
      default=None,
      help="Override documents directory (default: <storage-dir>/documents)",
  )
  parser.add_argument(
      "--vector-cache-dir",
      type=Path,
      default=None,
      help="Override vector-cache directory (default: <storage-dir>/vector-cache)",
  )
  parser.add_argument(
      "--manifest",
      type=Path,
      default=None,
      help="Optional update_anythingllm manifest (e.g. md/.anythingllm_manifest.json)",
  )
  parser.add_argument(
      "--workspace",
      default=None,
      help="Limit workspace-scoped checks to a single workspace slug",
  )
  parser.add_argument(
      "--skip-lancedb",
      action="store_true",
      help="Skip LanceDB inspection (SQLite and disk checks only)",
  )
  parser.add_argument(
      "--dry-run",
      action="store_true",
      help="Report issues and planned cleanups without modifying storage (default unless --fix)",
  )
  parser.add_argument(
      "--fix",
      action="store_true",
      help="Apply safe automated cleanups (stop AnythingLLM before running)",
  )
  parser.add_argument(
      "--compact",
      action="store_true",
      help="With --fix, also run table.optimize() on fragmented or modified LanceDB tables",
  )
  parser.add_argument(
      "--json",
      action="store_true",
      help="Output the health check report as JSON",
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  parser = build_parser()
  args = parser.parse_args(argv)
  if args.compact and not args.fix:
    parser.error("--compact requires --fix")

  db_path, lancedb_dir, documents_dir, vector_cache_dir, manifest_path = (
      _resolve_paths(args, parser)
  )

  try:
    report, fix_plan = inspect_storage(
        db_path=db_path,
        lancedb_dir=lancedb_dir,
        documents_dir=documents_dir,
        vector_cache_dir=vector_cache_dir,
        manifest_path=manifest_path,
        workspace=args.workspace,
        skip_lancedb=args.skip_lancedb,
    )
    effective_dry_run = args.dry_run or not args.fix
    actions: list[str] = []
    if args.fix or args.dry_run:
      actions = apply_fixes(
          fix_plan,
          db_path=db_path,
          lancedb_dir=lancedb_dir,
          dry_run=effective_dry_run,
          compact=args.compact,
      )

    if args.json:
      payload = {
          **report,
          "dry_run": effective_dry_run,
          "actions": actions,
      }
      print(_safe_stdout(json.dumps(payload, indent=2, ensure_ascii=False)))
    else:
      _print_report(
          report,
          fix_plan,
          actions,
          fix_requested=args.fix,
          dry_run=effective_dry_run,
      )

    has_issues = bool(report["issues"])
    if not has_issues:
      return 0
    if args.fix and not effective_dry_run:
      # Return 0 only if no manual (non-auto-fixable) issues remain.
      manual_keys = {
          k
          for k in report["issues"]
          if k
          not in (
              "orphaned_lancedb_vectors",
              "dangling_sqlite_document_vectors",
              "unlinked_document_vectors",
              "orphaned_vector_cache",
          )
      }
      return 1 if manual_keys else 0
    return 1
  except (RuntimeError, sqlite3.Error, OSError, json.JSONDecodeError) as error:
    print(_safe_stdout(f"Error: {error}"), file=sys.stderr)
    return 2


if __name__ == "__main__":
  raise SystemExit(main())
