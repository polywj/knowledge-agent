"""Inspect and delete AnythingLLM long-term memories on disk.

Supports both of AnythingLLM's memory stores:
  1. Agent `rag-memory` entries (`title = 'agent-memory.txt'` /
     `url = 'file://embed-via-agent.txt'`) stored in LanceDB (`<storage>/lancedb`)
     with vector references in SQLite (`<storage>/anythingllm.db` -> `document_vectors`).
  2. Personalization memories stored in SQLite (`<storage>/anythingllm.db` -> `memories`).

Usage:
    python tools/anythingllm/inspect_memories.py --storage-dir <path> list
    python tools/anythingllm/inspect_memories.py --storage-dir <path> delete <id> [<id> ...]

Stop AnythingLLM before running `delete` when `<storage>` is bind-mounted into Docker
on Windows so SQLite writes cannot conflict across the VM boundary.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

AGENT_MEMORY_TITLE = "agent-memory.txt"
AGENT_MEMORY_URL = "file://embed-via-agent.txt"


def _safe_stdout(text: str) -> str:
  encoding = getattr(sys.stdout, "encoding", None)
  if not encoding:
    return text
  return text.encode(encoding, errors="backslashreplace").decode(encoding)


def _sql_literal(value: str) -> str:
  return "'" + value.replace("'", "''") + "'"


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


def _quote_ident(ident: str) -> str:
  return '"' + ident.replace('"', '""') + '"'


def _sqlite_columns(conn: sqlite3.Connection, table_name: str) -> dict[str, str]:
  """Return {lowercase_name: actual_name} for columns in a SQLite table."""
  rows = conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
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
    names = list(response)
    if names and not isinstance(names[0], str) and hasattr(response, "tables"):
      return [str(name) for name in response.tables]
    return [str(name) for name in names]
  return [str(name) for name in db.table_names()]


def _table_columns(table: Any) -> set[str]:
  schema = getattr(table, "schema", None)
  names = getattr(schema, "names", None)
  return set(names) if names else set()


def _rag_predicate_for_columns(columns: set[str]) -> str | None:
  clauses = []
  if not columns or "title" in columns:
    clauses.append(f"title = {_sql_literal(AGENT_MEMORY_TITLE)}")
  if not columns or "url" in columns:
    clauses.append(f"url = {_sql_literal(AGENT_MEMORY_URL)}")
  if not clauses:
    return None
  return "(" + " OR ".join(clauses) + ")"


def list_rag_memories(
    lancedb_dir: Path, workspace: str | None = None
) -> list[dict[str, Any]]:
  """List all agent-stored `rag-memory` rows from LanceDB."""
  if not lancedb_dir.is_dir():
    return []
  lancedb = _load_lancedb()
  db = lancedb.connect(str(lancedb_dir))
  table_names = _list_lancedb_tables(db)
  if workspace:
    table_names = [name for name in table_names if name == workspace]

  results: list[dict[str, Any]] = []
  for name in sorted(table_names):
    table = db.open_table(name)
    total = table.count_rows()
    if total <= 0:
      continue
    columns = _table_columns(table)
    predicate = _rag_predicate_for_columns(columns)
    if predicate is None:
      continue
    wanted = ["id", "title", "url", "docAuthor", "published", "text"]
    selected = [col for col in wanted if not columns or col in columns]
    rows = table.search().where(predicate).select(selected).limit(total).to_list()
    for row in rows:
      results.append({
          "store": "rag-memory",
          "workspace": name,
          "id": str(row.get("id", "")),
          "title": row.get("title") or "",
          "published": row.get("published") or "",
          "text": row.get("text") or "",
      })
  return results


def list_personalization_memories(
    db_path: Path, workspace: str | None = None
) -> list[dict[str, Any]]:
  """List Personalization memories from SQLite (`memories` table), if present."""
  if not db_path.is_file():
    return []
  with closing(_connect_sqlite(db_path, readonly=True)) as conn:
    if not _table_exists(conn, "memories"):
      return []
    mem_cols = _sqlite_columns(conn, "memories")
    id_col = _pick_column(mem_cols, ("id",))
    if id_col is None:
      return []
    scope_col = _pick_column(mem_cols, ("scope",))
    user_col = _pick_column(mem_cols, ("user_id", "userId"))
    ws_id_col = _pick_column(mem_cols, ("workspace_id", "workspaceId"))
    ws_slug_col = _pick_column(mem_cols, ("workspace_slug", "workspaceSlug"))
    content_col = _pick_column(mem_cols, ("content", "text", "memory", "value"))
    created_col = _pick_column(
        mem_cols, ("created_at", "createdAt", "updated_at", "updatedAt")
    )

    ws_cols = (
        _sqlite_columns(conn, "workspaces")
        if _table_exists(conn, "workspaces")
        else {}
    )
    ws_pk_col = _pick_column(ws_cols, ("id",))
    ws_table_slug_col = _pick_column(ws_cols, ("slug",))
    join_workspaces = bool(ws_id_col and ws_pk_col and ws_table_slug_col)

    def m_expr(col: str | None) -> str:
      return f"m.{_quote_ident(col)}" if col else "NULL"

    if join_workspaces:
      slug_expr = f"w.{_quote_ident(ws_table_slug_col)}"
      join_sql = (
          f"LEFT JOIN workspaces w "
          f"ON w.{_quote_ident(ws_pk_col)} = m.{_quote_ident(ws_id_col)}"
      )
    elif ws_slug_col:
      slug_expr = f"m.{_quote_ident(ws_slug_col)}"
      join_sql = ""
    else:
      slug_expr = "NULL"
      join_sql = ""

    query = f"""
      SELECT {m_expr(id_col)} AS id,
             {m_expr(scope_col)} AS scope,
             {m_expr(user_col)} AS user_id,
             {m_expr(ws_id_col)} AS workspace_id,
             {slug_expr} AS workspace_slug,
             {m_expr(content_col)} AS content,
             {m_expr(created_col)} AS created_at
      FROM memories m
      {join_sql}
      ORDER BY m.{_quote_ident(id_col)} ASC
    """
    results: list[dict[str, Any]] = []
    for row in conn.execute(query):
      slug = row["workspace_slug"]
      scope = row["scope"] or (
          "workspace"
          if (slug or row["workspace_id"] is not None)
          else ("global" if ws_id_col is not None else "")
      )
      if workspace and slug != workspace:
        continue
      results.append({
          "store": "personalization",
          "workspace": slug or scope or "",
          "id": str(row["id"]),
          "scope": scope,
          "user_id": row["user_id"],
          "created_at": str(row["created_at"] or ""),
          "text": row["content"] or "",
      })
    return results


def delete_memories(
    ids: list[str],
    *,
    lancedb_dir: Path | None,
    db_path: Path | None,
    workspace: str | None = None,
    kind: str = "all",
    skip_sqlite: bool = False,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
  """Delete memories matching `ids`, returning (deleted_entries, missing_ids)."""
  requested = list(dict.fromkeys(item.strip() for item in ids if item.strip()))
  if not requested:
    return [], []

  deleted: list[dict[str, Any]] = []
  found_ids: set[str] = set()

  if kind in ("all", "rag") and lancedb_dir and lancedb_dir.is_dir():
    rag_rows = list_rag_memories(lancedb_dir, workspace=workspace)
    by_workspace: dict[str, list[dict[str, Any]]] = {}
    for row in rag_rows:
      if row["id"] in requested:
        by_workspace.setdefault(row["workspace"], []).append(row)
        found_ids.add(row["id"])

    if by_workspace:
      lancedb = _load_lancedb()
      db = lancedb.connect(str(lancedb_dir))
      vector_ids_to_clean: list[str] = []
      for table_name, rows in by_workspace.items():
        table = db.open_table(table_name)
        columns = _table_columns(table)
        guard = _rag_predicate_for_columns(columns)
        for row in rows:
          if not dry_run:
            predicate = f"id = {_sql_literal(row['id'])}"
            if guard:
              predicate = f"{predicate} AND {guard}"
            table.delete(predicate)
          vector_ids_to_clean.append(row["id"])
          deleted.append(row)

      if (
          not dry_run
          and not skip_sqlite
          and vector_ids_to_clean
          and db_path is not None
          and db_path.is_file()
      ):
        with closing(_connect_sqlite(db_path, readonly=False)) as conn:
          if _table_exists(conn, "document_vectors"):
            dv_cols = _sqlite_columns(conn, "document_vectors")
            vec_col = _pick_column(dv_cols, ("vectorId", "vector_id"))
            if vec_col is not None:
              conn.executemany(
                  f"DELETE FROM document_vectors WHERE {_quote_ident(vec_col)} = ?",
                  [(vid,) for vid in vector_ids_to_clean],
              )
              conn.commit()

  if (
      kind in ("all", "personalization")
      and not skip_sqlite
      and db_path is not None
      and db_path.is_file()
  ):
    remaining_ids = [item for item in requested if item not in found_ids]
    if remaining_ids:
      pers_rows = list_personalization_memories(db_path, workspace=workspace)
      matched = [row for row in pers_rows if row["id"] in remaining_ids]
      if matched:
        if not dry_run:
          with closing(_connect_sqlite(db_path, readonly=False)) as conn:
            mem_cols = _sqlite_columns(conn, "memories")
            id_col = _pick_column(mem_cols, ("id",))
            if id_col is not None:
              conn.executemany(
                  f"DELETE FROM memories WHERE {_quote_ident(id_col)} = ?",
                  [
                      (int(row["id"]) if row["id"].isdigit() else row["id"],)
                      for row in matched
                  ],
              )
              conn.commit()
        for row in matched:
          found_ids.add(row["id"])
          deleted.append(row)

  missing = [item for item in requested if item not in found_ids]
  return deleted, missing


def _resolve_and_validate_paths(
    args: argparse.Namespace, parser: argparse.ArgumentParser, kind: str
) -> tuple[Path | None, Path | None]:
  storage_dir = getattr(args, "storage_dir", None)
  if storage_dir is None:
    env_storage = os.environ.get("ANYTHINGLLM_STORAGE_DIR", "").strip()
    if env_storage:
      storage_dir = Path(env_storage)
  explicit_lancedb = getattr(args, "lancedb_dir", None)
  explicit_db = getattr(args, "db_path", None)

  if storage_dir is None and explicit_lancedb is None and explicit_db is None:
    parser.error(
        "Provide --storage-dir (or set ANYTHINGLLM_STORAGE_DIR), --lancedb-dir, or --db-path"
    )
  if storage_dir is not None and not storage_dir.is_dir():
    parser.error(f"--storage-dir must be an existing directory: {storage_dir}")
  if explicit_lancedb is not None and not explicit_lancedb.is_dir():
    parser.error(f"--lancedb-dir must be an existing directory: {explicit_lancedb}")
  if explicit_db is not None and not explicit_db.is_file():
    parser.error(f"--db-path must be an existing file: {explicit_db}")

  lancedb_dir = explicit_lancedb if explicit_lancedb is not None else (
      storage_dir / "lancedb" if storage_dir is not None else None
  )
  db_path = explicit_db if explicit_db is not None else (
      storage_dir / "anythingllm.db" if storage_dir is not None else None
  )

  has_rag = lancedb_dir is not None and lancedb_dir.is_dir()
  has_db = db_path is not None and db_path.is_file()
  if kind == "rag" and not has_rag:
    parser.error(f"LanceDB directory not found: {lancedb_dir or '(not specified)'}")
  if kind == "personalization" and not has_db:
    parser.error(f"SQLite database not found: {db_path or '(not specified)'}")
  if kind == "all" and not has_rag and not has_db:
    parser.error(f"Neither lancedb/ nor anythingllm.db found under: {storage_dir}")

  return lancedb_dir, db_path


def _print_memories(entries: list[dict[str, Any]], as_json: bool) -> None:
  if as_json:
    print(_safe_stdout(json.dumps(entries, indent=2, ensure_ascii=False)))
    return
  if not entries:
    print("No memories found.")
    return
  for entry in entries:
    stamp = entry.get("published") or entry.get("created_at") or ""
    header = f"[{entry['store']}] workspace={entry['workspace']} id={entry['id']}"
    if stamp:
      header += f" time={stamp}"
    print(_safe_stdout(header))
    print(_safe_stdout(entry["text"]))
    print("-" * 60)
  print(f"Total: {len(entries)} memory entry(s).")


def build_parser() -> argparse.ArgumentParser:
  common = argparse.ArgumentParser(add_help=False)
  common.add_argument(
      "--storage-dir",
      type=Path,
      default=argparse.SUPPRESS,
      help="AnythingLLM storage directory (defaults to $ANYTHINGLLM_STORAGE_DIR)",
  )
  common.add_argument(
      "--lancedb-dir",
      type=Path,
      default=argparse.SUPPRESS,
      help="Override LanceDB directory (default: <storage-dir>/lancedb)",
  )
  common.add_argument(
      "--db-path",
      type=Path,
      default=argparse.SUPPRESS,
      help="Override SQLite DB path (default: <storage-dir>/anythingllm.db)",
  )
  common.add_argument(
      "--workspace",
      default=argparse.SUPPRESS,
      help="Filter by workspace slug",
  )
  common.add_argument(
      "--kind",
      choices=("all", "rag", "personalization"),
      default=argparse.SUPPRESS,
      help="Which memory store to target (default: all)",
  )

  parser = argparse.ArgumentParser(
      description=__doc__,
      formatter_class=argparse.RawDescriptionHelpFormatter,
      parents=[common],
  )
  subparsers = parser.add_subparsers(dest="command", required=True)

  list_parser = subparsers.add_parser(
      "list",
      parents=[common],
      help="List stored memories",
  )
  list_parser.add_argument(
      "--json",
      action="store_true",
      help="Output memories as JSON",
  )

  delete_parser = subparsers.add_parser(
      "delete",
      parents=[common],
      help="Delete memories by ID",
  )
  delete_parser.add_argument(
      "ids",
      nargs="+",
      help="One or more memory IDs (UUID for rag-memory, integer for personalization)",
  )
  delete_parser.add_argument(
      "--skip-sqlite",
      action="store_true",
      help="Only delete from LanceDB; do not modify anythingllm.db",
  )
  delete_parser.add_argument(
      "--dry-run",
      action="store_true",
      help="Show which memories match without deleting them",
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  parser = build_parser()
  args = parser.parse_args(argv)
  workspace = getattr(args, "workspace", None)
  kind = getattr(args, "kind", "all")
  if args.command == "delete" and kind == "personalization" and args.skip_sqlite:
    parser.error("--skip-sqlite cannot be combined with --kind personalization")
  lancedb_dir, db_path = _resolve_and_validate_paths(args, parser, kind)

  try:
    if args.command == "list":
      entries: list[dict[str, Any]] = []
      if kind in ("all", "rag") and lancedb_dir is not None:
        entries.extend(list_rag_memories(lancedb_dir, workspace=workspace))
      if kind in ("all", "personalization") and db_path is not None:
        entries.extend(list_personalization_memories(db_path, workspace=workspace))
      _print_memories(entries, as_json=args.json)
      return 0

    if args.command == "delete":
      deleted, missing = delete_memories(
          args.ids,
          lancedb_dir=lancedb_dir,
          db_path=db_path,
          workspace=workspace,
          kind=kind,
          skip_sqlite=args.skip_sqlite,
          dry_run=args.dry_run,
      )
      verb = "Would delete" if args.dry_run else "Deleted"
      for entry in deleted:
        print(
            _safe_stdout(
                f"{verb} [{entry['store']}] workspace={entry['workspace']} id={entry['id']}"
            )
        )
      if missing:
        print(
            _safe_stdout(f"Not found: {', '.join(missing)}"),
            file=sys.stderr,
        )
        return 1
      return 0
  except RuntimeError as error:
    print(_safe_stdout(f"Error: {error}"), file=sys.stderr)
    return 2
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
