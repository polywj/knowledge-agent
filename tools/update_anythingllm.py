"""Sync Markdown to an AnythingLLM workspace.

Run from the workspace root with ANYTHINGLLM_API_KEY and ANYTHINGLLM_WORKSPACE
set. Progress is reported per file and sync stage; filenames are escaped when
they cannot be displayed in the output encoding. If an embedding request has an
uncertain outcome and its document is not in the workspace, verify the server
has finished that request before using --retry-uncertain. Purging replaced or
deleted documents affects all workspaces.
"""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
import requests

MD_ROOT = Path("md")
MANIFEST_PATH = Path("md/.anythingllm_manifest.json")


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


def upload_md(cfg: Config, md_path: Path, rel_key: str, content: bytes) -> str:
  resp = requests.post(
      f"{cfg.base_url}/document/upload",
      headers=cfg.headers,
      files={"file": (md_path.name, content, "text/markdown")},
      data={"metadata": json.dumps({"title": rel_key, "docSource": rel_key})},
      timeout=120,
  )
  resp.raise_for_status()
  payload = resp.json()
  docs = payload.get("documents") or []
  if not docs or "location" not in docs[0]:
    raise RuntimeError(f"Unexpected upload response for {rel_key}: {payload}")
  return docs[0]["location"]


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


def sync(retry_uncertain: bool = False) -> None:
  cfg = load_config()
  manifest = load_manifest()
  tracked: dict = manifest["docs"]
  pending = manifest.get("pending")

  added = 0
  updated = 0
  removed = 0

  if pending:
    shown_key = display_key(pending["rel_key"])
    print(f"Resuming pending sync: {shown_key}", flush=True)
    was_replacement = bool(pending.get("new") and pending.get("old_location"))
    was_add = bool(pending.get("new") and not pending.get("old_location"))
    was_remove = bool(not pending.get("new"))
    finish_pending(cfg, manifest, retry_uncertain)
    print(f"Completed pending sync: {shown_key}", flush=True)
    if was_add:
      added += 1
    elif was_replacement:
      updated += 1
    elif was_remove:
      removed += 1

  print("Discovering Markdown files...", flush=True)
  current_files = discover_markdown()
  print(f"Found {len(current_files)} Markdown files.", flush=True)

  for index, (rel_key, md_path) in enumerate(current_files.items(), start=1):
    shown_key = display_key(rel_key)
    print(f"Checking [{index}/{len(current_files)}]: {shown_key}", flush=True)
    content = md_path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    prev = tracked.get(rel_key)
    if prev and prev.get("md_sha256") == digest:
      continue

    is_update = prev is not None
    print(
        f"  Uploading {'updated' if is_update else 'new'} document: {shown_key}",
        flush=True,
    )
    new_loc = upload_md(cfg, md_path, rel_key, content)
    manifest["pending"] = {
        "base_url": cfg.base_url,
        "workspace": cfg.workspace_slug,
        "rel_key": rel_key,
        "new": {"md_sha256": digest, "doc_location": new_loc},
        "old_location": prev.get("doc_location") if prev else None,
        "add_in_flight": False,
    }
    save_manifest(manifest)
    finish_pending(cfg, manifest, retry_uncertain=False)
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
  args = parser.parse_args()
  sync(retry_uncertain=args.retry_uncertain)
  