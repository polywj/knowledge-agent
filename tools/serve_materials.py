"""Serve materials/ and md/*_media/ over HTTP for source downloads and page images.

Usage:
    python tools/serve_materials.py --host 0.0.0.0 --port 8080

The default directories are relative to the repository, not the current
working directory. Relative directory overrides use the current directory.
The repository's index.html is served at / and /index.html when present.
Directories under /materials/ serve index.html or index.htm when present.
Otherwise, directory listings require --list-dirs.
"""

from __future__ import annotations

import argparse
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
from pathlib import Path
from urllib.parse import unquote, urlsplit

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
EXTRA_MIME_TYPES = {
    ".pptx": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ),
    ".ppt": "application/vnd.ms-powerpoint",
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    ".doc": "application/msword",
}


class MaterialsHTTPRequestHandler(SimpleHTTPRequestHandler):
  """Serves the root index, materials, and media images."""

  def __init__(
      self,
      *args,
      materials_root: Path,
      md_root: Path,
      workspace_root: Path | None = None,
      allow_directory_listing: bool = False,
      **kwargs,
  ) -> None:
    self.materials_root = materials_root.resolve()
    self.md_root = md_root.resolve()
    self.workspace_root = (
        workspace_root or Path(__file__).resolve().parent.parent
    ).resolve()
    self.allow_directory_listing = allow_directory_listing
    super().__init__(*args, directory=str(self.materials_root), **kwargs)

  def _resolve_target(self, raw_path: str) -> tuple[Path, bool] | None:
    """Return (resolved_file_path, is_media) or None if invalid/disallowed."""
    clean_path = unquote(urlsplit(raw_path).path)
    if clean_path in ("/", "/index.html"):
      index = (self.workspace_root / "index.html").resolve()
      if index.is_relative_to(self.workspace_root) and index.is_file():
        return index, False
      return None

    parts = [p for p in clean_path.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
      return None

    route = parts[0]
    rel_parts = parts[1:]

    if route == "materials":
      candidate = (self.materials_root.joinpath(*rel_parts)).resolve()
      if not candidate.is_relative_to(self.materials_root):
        return None
      return candidate, False

    if route == "media":
      # Enforce <rel_dir>/<name>_media/<image_file> under md_root
      if len(rel_parts) < 2:
        return None
      parent_dir_name = rel_parts[-2]
      if not parent_dir_name.endswith("_media"):
        return None
      candidate = (self.md_root.joinpath(*rel_parts)).resolve()
      if not candidate.is_relative_to(self.md_root):
        return None
      if candidate.suffix.lower() not in IMAGE_EXTENSIONS:
        return None
      return candidate, True

    return None

  def translate_path(self, path: str) -> str:
    resolved = self._resolve_target(path)
    if resolved is None:
      return str(self.materials_root / "__forbidden__")
    target, _ = resolved
    return str(target)

  def send_head(self):
    resolved = self._resolve_target(self.path)
    if resolved is None:
      self.send_error(HTTPStatus.NOT_FOUND, "Resource not found")
      return None

    target, is_media = resolved
    if not target.exists():
      self.send_error(HTTPStatus.NOT_FOUND, "File not found")
      return None

    if target.is_dir():
      if is_media:
        self.send_error(
            HTTPStatus.FORBIDDEN, "Directory listing is disabled"
        )
        return None
      for name in ("index.html", "index.htm"):
        index = target / name
        if index.is_file():
          if not index.resolve().is_relative_to(self.materials_root):
            self.send_error(HTTPStatus.NOT_FOUND, "Resource not found")
            return None
          break
      else:
        if not self.allow_directory_listing:
          self.send_error(
              HTTPStatus.FORBIDDEN, "Directory listing is disabled"
          )
          return None

    return super().send_head()

  def guess_type(self, path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in EXTRA_MIME_TYPES:
      return EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"

  def end_headers(self) -> None:
    self.send_header("Cache-Control", "public, max-age=3600")
    self.send_header("X-Content-Type-Options", "nosniff")
    super().end_headers()

  def log_message(self, format: str, *args) -> None:
    print(f"[http] {self.address_string()} - {format % args}")


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  workspace = Path(__file__).resolve().parent.parent
  parser.add_argument("--host", default="0.0.0.0", help="Bind address")
  parser.add_argument("--port", type=int, default=8080, help="Listen port")
  parser.add_argument(
      "--materials-dir",
      type=Path,
      default=workspace / "materials",
      help="Source materials directory",
  )
  parser.add_argument(
      "--md-dir",
      type=Path,
      default=workspace / "md",
      help="Markdown and *_media directory",
  )
  parser.add_argument(
      "--list-dirs",
      action="store_true",
      help="Allow directory listings under /materials/",
  )
  args = parser.parse_args()

  for option, path in (
      ("--materials-dir", args.materials_dir),
      ("--md-dir", args.md_dir),
  ):
    if not path.is_dir():
      parser.error(f"{option} must be an existing directory: {path}")

  handler = partial(
      MaterialsHTTPRequestHandler,
      materials_root=args.materials_dir,
      md_root=args.md_dir,
      workspace_root=workspace,
      allow_directory_listing=args.list_dirs,
  )
  server = ThreadingHTTPServer((args.host, args.port), handler)
  print(
      f"Serving materials/ at http://{args.host}:{args.port}/materials/ "
      f"and media at http://{args.host}:{args.port}/media/"
  )
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    print("\nShutting down HTTP server.")
  finally:
    server.server_close()


if __name__ == "__main__":
  main()
