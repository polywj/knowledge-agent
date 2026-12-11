"""Sync Markdown to an AnythingLLM workspace.

Run from the workspace root with ANYTHINGLLM_API_KEY and ANYTHINGLLM_WORKSPACE
set. Progress is reported per file and sync stage; filenames are escaped when
they cannot be displayed in the output encoding. If an embedding request has an
uncertain outcome and its document is not in the workspace, verify the server
has finished that request before using --retry-uncertain. Purging replaced or
deleted documents affects all workspaces.

Uploads require a materials-relative source path in the Markdown provenance
header and use it as docSource. Use --resync to replace all existing uploads,
including unchanged files. Each use of --resync starts a new full replacement
and records progress in the manifest so --resync-continue can resume if
interrupted. If an upload loses its source metadata, the rejected document is
removed; failed cleanup is recorded in the manifest and retried on the next
run. Duplicate filenames require a complete listing of the upload folder to
verify cleanup.
"""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
import tempfile
from urllib.parse import quote
import requests

MD_ROOT = Path("md")
MANIFEST_PATH = Path("md/.anythingllm_manifest.json")
SOURCE_RE = re.compile(r"^> - Source: `([^`\r\n]+)`(?:\s+.*)?$")


@dataclass(frozen=True)
class Config:
  base_url: str
  api_key: str
  workspace_slug: str

  @property
  def headers(self) -> dict[str, str]:
    return {"Authorization": f"Bearer {self.api_key}"}


def load_config() -> Config:
  api_key = os.environ.get("ANYTHINGLLM_API_KEY", "").strip()
  workspace_slug = os.environ.get("ANYTHINGLLM_WORKSPACE", "").strip()
  if not api_key:
    raise RuntimeError("ANYTHINGLLM_API_KEY environment variable is required")
  if not workspace_slug:
    raise RuntimeError("ANYTHINGLLM_WORKSPACE environment variable is required")
  base_url = os.environ.get(
      "ANYTHINGLLM_URL", "http://localhost:3001/api/v1"
  ).rstrip("/")
  return Config(base_url=base_url, api_key=api_key, workspace_slug=workspace_slug)


def load_manifest() -> dict:
  if MANIFEST_PATH.exists():
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
  return {"docs": {}}


def save_manifest(data: dict) -> None:
  MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
  temp_path = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=MANIFEST_PATH.parent,
        prefix=".anythingllm_manifest_",
        suffix=".tmp",
        delete=False,
    ) as f:
      temp_path = Path(f.name)
      json.dump(data, f, indent=2)
      f.flush()
      os.fsync(f.fileno())
    os.replace(temp_path, MANIFEST_PATH)
  finally:
    if temp_path is not None:
      temp_path.unlink(missing_ok=True)


def source_path(content: bytes, rel_key: str) -> str:
  try:
    lines = content.decode("utf-8-sig").splitlines()
  except UnicodeDecodeError as error:
    raise RuntimeError(f"Markdown is not valid UTF-8: {rel_key}") from error

  if not lines or lines[0] != "> **Provenance**":
    raise RuntimeError(f"Missing provenance header in {rel_key}")
  sources = []
  for line in lines[1:]:
    if not line.startswith(">"):
      break
    if line.startswith("> - Source:"):
      match = SOURCE_RE.fullmatch(line)
      if not match:
        raise RuntimeError(f"Invalid provenance source in {rel_key}")
      sources.append(match.group(1))

  if len(sources) != 1:
    raise RuntimeError(f"Expected one provenance source in {rel_key}")
  source = sources[0]
  path = PurePosixPath(source)
  if (
      not source.strip()
      or "\x00" in source
      or "\\" in source
      or path.is_absolute()
      or PureWindowsPath(source).drive
      or ".." in path.parts
      or not path.name
  ):
    raise RuntimeError(f"Invalid materials-relative source in {rel_key}: {source}")
  return source


def upload_md(
    cfg: Config, md_path: Path, rel_key: str, content: bytes, source: str
) -> tuple[str, bool]:
  char_count = len(content.decode("utf-8-sig").replace("\r\n", "\n"))
  metadata = {
      "title": rel_key,
      "docSource": source,
      "description": f"{char_count:,} chars",
  }
  resp = requests.post(
      f"{cfg.base_url}/document/upload",
      headers=cfg.headers,
      files={"file": (md_path.name, content, "text/markdown")},
      data={"metadata": json.dumps(metadata)},
      timeout=120,
  )
  resp.raise_for_status()
  payload = resp.json()
  docs = payload.get("documents") or []
  if not docs or "location" not in docs[0]:
    raise RuntimeError(f"Unexpected upload response for {rel_key}: {payload}")
  location = docs[0]["location"]
  if (
      not isinstance(location, str)
      or "\\" in location
      or len(PurePosixPath(location).parts) != 2
      or PurePosixPath(location).parts[0] != "custom-documents"
      or not location.endswith(".json")
      or str(PurePosixPath(location)) != location
  ):
    raise RuntimeError(
        f"Unexpected upload location for {rel_key}: {location!r}"
    )
  return location, docs[0].get("docSource") == source


def update_workspace_embeddings(
    cfg: Config, adds: list[str], deletes: list[str]
) -> None:
  if not adds and not deletes:
    return
  resp = requests.post(
      f"{cfg.base_url}/workspace/{cfg.workspace_slug}/update-embeddings",
      headers={**cfg.headers, "Content-Type": "application/json"},
      json={"adds": adds, "deletes": deletes},
      timeout=1800,
  )
  resp.raise_for_status()


def _extract_workspace(payload: dict, slug: str) -> dict:
  raw_workspace = payload.get("workspace")
  if isinstance(raw_workspace, dict):
    workspace = raw_workspace
  elif isinstance(raw_workspace, list) and len(raw_workspace) == 1 and isinstance(raw_workspace[0], dict):
    workspace = raw_workspace[0]
  else:
    raise RuntimeError(f"Unexpected workspace response: {payload}")

  if workspace.get("slug") != slug:
    raise RuntimeError(f"Workspace slug mismatch in response: {payload}")
  return workspace


def workspace_documents(cfg: Config) -> set[str]:
  resp = requests.get(
      f"{cfg.base_url}/workspace/{cfg.workspace_slug}",
      headers=cfg.headers,
      timeout=120,
  )
  resp.raise_for_status()
  payload = resp.json()
  workspace = _extract_workspace(payload, cfg.workspace_slug)
  documents = workspace.get("documents")
  if not isinstance(documents, list):
    raise RuntimeError(f"Unexpected workspace documents payload: {payload}")

  locations: set[str] = set()
  for document in documents:
    if not isinstance(document, dict):
      raise RuntimeError(f"Unexpected workspace document entry: {document}")
    location = document.get("docpath") or document.get("name")
    if not isinstance(location, str) or not location:
      raise RuntimeError(f"Missing document location in entry: {document}")
    locations.add(location)
  return locations


def remove_system_documents(cfg: Config, doc_locations: list[str]) -> None:
  if not doc_locations:
    return
  resp = requests.delete(
      f"{cfg.base_url}/system/remove-documents",
      headers={**cfg.headers, "Content-Type": "application/json"},
      json={"names": doc_locations},
      timeout=120,
  )
  resp.raise_for_status()


def display_key(rel_key: str) -> str:
  encoding = getattr(sys.stdout, "encoding", None)
  if not encoding:
    return rel_key
  return rel_key.encode(encoding, errors="backslashreplace").decode(encoding)


def verify_cleanup(cfg: Config, location: str) -> None:
  path = PurePosixPath(location)
  resp = requests.get(
      f"{cfg.base_url}/document/{quote(path.name, safe='')}",
      headers=cfg.headers,
      timeout=120,
  )
  if resp.status_code == 404:
    return
  resp.raise_for_status()

  folder = str(path.parent)
  resp = requests.get(
      f"{cfg.base_url}/documents/folder/{quote(folder, safe='')}",
      headers=cfg.headers,
      params={"limit": "all"},
      timeout=120,
  )
  resp.raise_for_status()
  payload = resp.json()
  if not isinstance(payload, dict):
    raise RuntimeError(f"Cannot confirm cleanup of {location}: invalid folder listing")
  documents = payload.get("documents")
  if (
      payload.get("folder") != folder
      or payload.get("error") is not None
      or not isinstance(documents, list)
      or type(payload.get("totalCount")) is not int
      or payload["totalCount"] != len(documents)
      or payload.get("hasMore") is not False
      or any(
          not isinstance(doc, dict)
          or not isinstance(doc.get("name"), str)
          or not doc["name"]
          for doc in documents
      )
  ):
    raise RuntimeError(f"Cannot confirm cleanup of {location}: incomplete folder listing")
  names = [doc["name"] for doc in documents]
  if len(set(names)) != len(names):
    raise RuntimeError(f"Cannot confirm cleanup of {location}: duplicate folder entries")
  if path.name in names:
    raise RuntimeError(f"AnythingLLM did not remove rejected upload: {location}")


def finish_pending_cleanup(cfg: Config, manifest: dict) -> None:
  cleanup = manifest.get("pending_cleanup")
  if not cleanup:
    return
  if (
      cleanup["base_url"] != cfg.base_url
      or cleanup["workspace"] != cfg.workspace_slug
  ):
    raise RuntimeError(
        "Pending cleanup belongs to a different AnythingLLM server or workspace"
    )

  location = cleanup["doc_location"]
  print(f"Cleaning up rejected upload: {display_key(location)}", flush=True)
  if any(doc.get("doc_location") == location for doc in manifest["docs"].values()):
    raise RuntimeError(f"Cannot clean up a tracked document: {location}")
  if location in workspace_documents(cfg):
    raise RuntimeError(f"Cannot clean up a document in the workspace: {location}")

  try:
    remove_system_documents(cfg, [location])
    verify_cleanup(cfg, location)
  except requests.RequestException as error:
    raise RuntimeError(
        f"Could not confirm cleanup of {location}; rerun to retry"
    ) from error

  del manifest["pending_cleanup"]
  save_manifest(manifest)


def _validate_resync_state(cfg: Config, resync_state: object) -> list[str]:
  if not isinstance(resync_state, dict):
    raise RuntimeError("Invalid resync checkpoint in manifest")
  if (
      resync_state.get("base_url") != cfg.base_url
      or resync_state.get("workspace") != cfg.workspace_slug
  ):
    raise RuntimeError(
        "Resync checkpoint belongs to a different AnythingLLM server or workspace"
    )
  completed = resync_state.get("completed")
  if not isinstance(completed, list) or any(
      not isinstance(item, str) for item in completed
  ):
    raise RuntimeError("Invalid resync checkpoint completed list in manifest")
  return completed


def _seed_legacy_resync(
    cfg: Config,
    manifest: dict,
    pending: dict,
    current_files: dict[str, Path],
) -> list[str]:
  """Infer completed files before an interrupted legacy --resync pending entry."""
  if (
      pending.get("base_url") != cfg.base_url
      or pending.get("workspace") != cfg.workspace_slug
  ):
    raise RuntimeError(
        "Pending sync belongs to a different AnythingLLM server or workspace"
    )
  tracked: dict = manifest["docs"]
  rel_key = pending["rel_key"]
  if pending.get("new"):
    if rel_key not in current_files:
      raise RuntimeError(
          f"Cannot infer resync checkpoint because pending file is missing: {rel_key}. "
          "Run --resync to start a new full resync."
      )
    seeded = []
    for key in current_files:
      if key == rel_key:
        break
      if key in tracked:
        seeded.append(key)
  else:
    seeded = [key for key in current_files if key in tracked]

  manifest["resync"] = {
      "base_url": cfg.base_url,
      "workspace": cfg.workspace_slug,
      "completed": seeded,
  }
  save_manifest(manifest)
  print(
      f"No resync checkpoint in manifest; seeded {len(seeded)} completed file(s) "
      f"before pending sync: {display_key(rel_key)}",
      flush=True,
  )
  return seeded


def finish_pending(cfg: Config, manifest: dict, retry_uncertain: bool) -> None:
  pending = manifest.get("pending")
  if not pending:
    return
  if (
      pending["base_url"] != cfg.base_url
      or pending["workspace"] != cfg.workspace_slug
  ):
    raise RuntimeError(
        "Pending sync belongs to a different AnythingLLM server or workspace"
    )

  rel_key = pending["rel_key"]
  shown_key = display_key(rel_key)
  new = pending["new"]
  old_location = pending["old_location"]
  new_location = new["doc_location"] if new else None
  if new_location and new_location == old_location:
    raise RuntimeError(
        f"Replacement has the same document location for {rel_key}"
    )

  print(f"  Checking workspace: {shown_key}", flush=True)
  locations = workspace_documents(cfg)
  if new_location and new_location not in locations:
    if pending["add_in_flight"] and not retry_uncertain:
      raise RuntimeError(
          f"Embedding outcome is uncertain for {rel_key}. Verify the previous "
          "request has finished before retrying with --retry-uncertain."
      )
    pending["add_in_flight"] = True
    save_manifest(manifest)
    print(f"  Embedding: {shown_key}", flush=True)
    update_workspace_embeddings(cfg, adds=[new_location], deletes=[])
    pending["add_in_flight"] = False
    save_manifest(manifest)
    locations = workspace_documents(cfg)
    if new_location not in locations:
      raise RuntimeError(f"AnythingLLM did not embed {rel_key}: {new_location}")

  if old_location:
    if old_location in locations:
      print(f"  Removing previous document from workspace: {shown_key}", flush=True)
      update_workspace_embeddings(cfg, adds=[], deletes=[old_location])
      locations = workspace_documents(cfg)
      if old_location in locations:
        raise RuntimeError(
            f"AnythingLLM did not remove {rel_key}: {old_location}"
        )
    print(f"  Purging previous document: {shown_key}", flush=True)
    remove_system_documents(cfg, [old_location])

  if new:
    manifest["docs"][rel_key] = new
  else:
    manifest["docs"].pop(rel_key, None)
  resync_state = manifest.get("resync")
  if (
      isinstance(resync_state, dict)
      and resync_state.get("base_url") == cfg.base_url
      and resync_state.get("workspace") == cfg.workspace_slug
      and isinstance(resync_state.get("completed"), list)
  ):
    completed = resync_state["completed"]
    if new:
      if rel_key not in completed:
        completed.append(rel_key)
    elif rel_key in completed:
      completed.remove(rel_key)
  del manifest["pending"]
  save_manifest(manifest)


def is_hidden(rel_key: str) -> bool:
  return any(part.startswith(".") for part in PurePosixPath(rel_key).parts)


def discover_markdown() -> dict[str, Path]:
  if not MD_ROOT.is_dir():
    raise RuntimeError(f"Markdown root is not a directory: {MD_ROOT}")

  def raise_walk_error(error: OSError) -> None:
    raise error

  files: dict[str, Path] = {}
  for directory, dirs, names in os.walk(MD_ROOT, onerror=raise_walk_error):
    dirs[:] = sorted(name for name in dirs if not name.startswith("."))
    for name in sorted(names):
      if name.startswith(".") or not name.endswith(".md"):
        continue
      path = Path(directory) / name
      if path.is_file():
        files[path.relative_to(MD_ROOT).as_posix()] = path
  return files


def sync(
    retry_uncertain: bool = False,
    resync: bool = False,
    resync_continue: bool = False,
) -> None:
  if resync and resync_continue:
    raise ValueError("Cannot combine resync and resync_continue")

  cfg = load_config()
  manifest = load_manifest()
  tracked: dict = manifest["docs"]
  finish_pending_cleanup(cfg, manifest)
  pending = manifest.get("pending")
  resync_mode = resync or resync_continue
  current_files: dict[str, Path] | None = None

  if resync_continue:
    resync_state = manifest.get("resync")
    if resync_state is not None:
      completed_list = _validate_resync_state(cfg, resync_state)
      print(
          f"Continuing resync ({len(completed_list)} completed file(s) recorded).",
          flush=True,
      )
    elif pending:
      print("Discovering Markdown files...", flush=True)
      current_files = discover_markdown()
      print(f"Found {len(current_files)} Markdown files.", flush=True)
      _seed_legacy_resync(cfg, manifest, pending, current_files)
    else:
      raise RuntimeError(
          "No interrupted --resync found in manifest; run --resync to start a new full resync."
      )

  added = 0
  updated = 0
  removed = 0
  resumed_key = None

  if pending:
    shown_key = display_key(pending["rel_key"])
    print(f"Resuming pending sync: {shown_key}", flush=True)
    was_replacement = bool(pending.get("new") and pending.get("old_location"))
    was_add = bool(pending.get("new") and not pending.get("old_location"))
    was_remove = bool(not pending.get("new"))
    finish_pending(cfg, manifest, retry_uncertain)
    if pending.get("new"):
      resumed_key = pending["rel_key"]
    print(f"Completed pending sync: {shown_key}", flush=True)
    if was_add:
      added += 1
    elif was_replacement:
      updated += 1
    elif was_remove:
      removed += 1

  if resync:
    initial_completed = [resumed_key] if resumed_key else []
    manifest["resync"] = {
        "base_url": cfg.base_url,
        "workspace": cfg.workspace_slug,
        "completed": initial_completed,
    }
    save_manifest(manifest)

  resync_completed: set[str] = (
      set(_validate_resync_state(cfg, manifest["resync"]))
      if resync_mode
      else set()
  )

  if current_files is None:
    print("Discovering Markdown files...", flush=True)
    current_files = discover_markdown()
    print(f"Found {len(current_files)} Markdown files.", flush=True)

  for index, (rel_key, md_path) in enumerate(current_files.items(), start=1):
    shown_key = display_key(rel_key)
    print(f"Checking [{index}/{len(current_files)}]: {shown_key}", flush=True)
    content = md_path.read_bytes()
    source = source_path(content, rel_key)
    digest = hashlib.sha256(content).hexdigest()
    prev = tracked.get(rel_key)
    if prev and prev.get("md_sha256") == digest and (
        not resync_mode
        or (rel_key in resync_completed and prev.get("doc_source") == source)
    ):
      continue

    is_update = prev is not None
    print(
        f"  Uploading {'updated' if is_update else 'new'} document: {shown_key}",
        flush=True,
    )
    new_loc, metadata_preserved = upload_md(cfg, md_path, rel_key, content, source)
    if not metadata_preserved:
      manifest["pending_cleanup"] = {
          "base_url": cfg.base_url,
          "workspace": cfg.workspace_slug,
          "doc_location": new_loc,
      }
      try:
        save_manifest(manifest)
      except OSError as error:
        raise RuntimeError(
            f"Could not record cleanup of rejected upload: {new_loc}"
        ) from error
      finish_pending_cleanup(cfg, manifest)
      raise RuntimeError(
          f"AnythingLLM did not preserve docSource for {rel_key}; "
          f"the rejected upload was removed: {new_loc}"
      )
    manifest["pending"] = {
        "base_url": cfg.base_url,
        "workspace": cfg.workspace_slug,
        "rel_key": rel_key,
        "new": {
            "md_sha256": digest,
            "doc_location": new_loc,
            "doc_source": source,
        },
        "old_location": prev.get("doc_location") if prev else None,
        "add_in_flight": False,
    }
    save_manifest(manifest)
    finish_pending(cfg, manifest, retry_uncertain=False)
    if resync_mode:
      resync_completed.add(rel_key)
    print(f"  Completed: {shown_key}", flush=True)
    if is_update:
      updated += 1
    else:
      added += 1

  removed_keys = [
      k for k in tracked if k not in current_files and not is_hidden(k)
  ]
  for index, rel_key in enumerate(removed_keys, start=1):
    shown_key = display_key(rel_key)
    print(f"Removing [{index}/{len(removed_keys)}]: {shown_key}", flush=True)
    manifest["pending"] = {
        "base_url": cfg.base_url,
        "workspace": cfg.workspace_slug,
        "rel_key": rel_key,
        "new": None,
        "old_location": tracked[rel_key].get("doc_location"),
        "add_in_flight": False,
    }
    save_manifest(manifest)
    finish_pending(cfg, manifest, retry_uncertain=False)
    print(f"  Completed removal: {shown_key}", flush=True)
    removed += 1

  if resync_mode and "resync" in manifest:
    del manifest["resync"]
    save_manifest(manifest)

  print(f"Synced: +{added} added, ~{updated} updated, -{removed} removed.")


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
      "--retry-uncertain",
      action="store_true",
      help=(
          "Retry an uncertain embedding only after confirming the prior request"
          " has finished"
      ),
  )
  resync_group = parser.add_mutually_exclusive_group()
  resync_group.add_argument(
      "--resync",
      action="store_true",
      help=(
          "Replace all uploaded documents, including unchanged files; "
          "purging old documents affects all workspaces"
      ),
  )
  resync_group.add_argument(
      "--resync-continue",
      action="store_true",
      help=(
          "Resume an interrupted --resync from the manifest checkpoint "
          "without re-replacing already completed files"
      ),
  )
  args = parser.parse_args()
  sync(
      retry_uncertain=args.retry_uncertain,
      resync=args.resync,
      resync_continue=args.resync_continue,
  )
  