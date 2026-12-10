"""Serve an anonymous AnythingLLM chat, source materials, and page images.

Usage:
    python tools/anythingllm/serve_materials.py --host 0.0.0.0 --port 8080

The default directories are relative to the repository, not the current
working directory. Relative directory overrides use the current directory.
Directories under /materials/ serve index.html or index.htm when present.
Otherwise, directory listings require --list-dirs. See tools/CHAINLIT.txt.
"""

from __future__ import annotations

import argparse
import copy
import html
import mimetypes
import os
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

try:
  from .update_anythingllm import load_config
except ImportError:
  from update_anythingllm import load_config

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
EXTRA_MIME_TYPES = {
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
}
FILE_HEADERS = {
    "Cache-Control": "public, max-age=3600",
    "X-Content-Type-Options": "nosniff",
}


def resolve_target(
    raw_path: str, materials_root: Path, md_root: Path
) -> tuple[Path, bool] | None:
  """Resolve an allowed materials or page-image URL within its configured root."""
  clean_path = unquote(urlsplit(raw_path).path)
  parts = [part for part in clean_path.split("/") if part and part != "."]
  if not parts or any(part == ".." for part in parts):
    return None
  route, *relative = parts
  if route == "materials":
    root = materials_root
    is_media = False
  elif route == "media":
    if len(relative) < 2 or not relative[-2].endswith("_media"):
      return None
    root = md_root
    is_media = True
  else:
    return None
  candidate = root.joinpath(*relative).resolve()
  if not candidate.is_relative_to(root):
    return None
  if is_media and candidate.suffix.lower() not in IMAGE_EXTENSIONS:
    return None
  return candidate, is_media


def directory_listing(target: Path, request: Request) -> HTMLResponse:
  try:
    names = sorted(os.listdir(target), key=str.lower)
  except OSError as error:
    raise HTTPException(status_code=404, detail="Directory cannot be listed") from error
  title = f"Directory listing for {request.url.path}"
  entries = []
  for name in names:
    path = target / name
    display = name + ("/" if path.is_dir() else "@" if path.is_symlink() else "")
    link = quote(name, errors="surrogatepass") + ("/" if path.is_dir() else "")
    entries.append(f'<li><a href="{link}">{html.escape(display)}</a></li>')
  body = (
      "<!DOCTYPE HTML><html><head><meta charset=\"utf-8\">"
      f"<title>{html.escape(title)}</title></head><body>"
      f"<h1>{html.escape(title)}</h1><hr><ul>{''.join(entries)}</ul><hr></body></html>"
  )
  return HTMLResponse(body, headers=FILE_HEADERS)


def create_app(materials_root: Path, md_root: Path, list_dirs: bool = False) -> FastAPI:
  load_config()
  materials_root = materials_root.resolve()
  md_root = md_root.resolve()
  app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

  @app.api_route("/materials", methods=["GET", "HEAD"])
  @app.api_route("/materials/{relative:path}", methods=["GET", "HEAD"])
  @app.api_route("/media", methods=["GET", "HEAD"])
  @app.api_route("/media/{relative:path}", methods=["GET", "HEAD"])
  def serve_file(request: Request, relative: str = ""):
    raw_path = request.scope.get("raw_path")
    path = raw_path.decode("utf-8", errors="replace") if raw_path else request.url.path
    resolved = resolve_target(path, materials_root, md_root)
    if resolved is None:
      raise HTTPException(status_code=404, detail="Resource not found")
    target, is_media = resolved
    if not target.exists():
      raise HTTPException(status_code=404, detail="File not found")
    if target.is_dir():
      if is_media:
        raise HTTPException(status_code=403, detail="Directory listing is disabled")
      index = None
      for name in ("index.html", "index.htm"):
        candidate = target / name
        if candidate.is_file():
          index = candidate.resolve()
          if not index.is_relative_to(materials_root):
            raise HTTPException(status_code=404, detail="Resource not found")
          break
      if index is None and not list_dirs:
        raise HTTPException(status_code=403, detail="Directory listing is disabled")
      if not path.endswith("/"):
        redirect_path = path if raw_path else quote(request.scope["path"], safe="/")
        return RedirectResponse(
            str(request.url.replace(path=redirect_path + "/")),
            status_code=301,
            headers=FILE_HEADERS,
        )
      if index is None:
        return directory_listing(target, request)
      target = index
    mime = EXTRA_MIME_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0]
    return FileResponse(
        target, media_type=mime or "application/octet-stream", headers=FILE_HEADERS
    )

  workspace = Path(__file__).resolve().parent.parent.parent
  os.environ["CHAINLIT_APP_ROOT"] = str(workspace)
  from chainlit.utils import mount_chainlit
  mount_chainlit(app=app, target=str(Path(__file__).with_name("anythingllm_chat.py")), path="/")
  return app


def build_log_config() -> dict:
  import uvicorn.config
  log_config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
  log_config["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
  log_config["formatters"]["default"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
  log_config["formatters"]["access"]["fmt"] = (
      '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
  )
  log_config["formatters"]["access"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
  return log_config


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  workspace = Path(__file__).resolve().parent.parent.parent
  parser.add_argument("--host", default="0.0.0.0", help="Bind address")
  parser.add_argument("--port", type=int, default=8080, help="Listen port")
  parser.add_argument(
      "--materials-dir", type=Path, default=workspace / "materials",
      help="Source materials directory",
  )
  parser.add_argument(
      "--md-dir", type=Path, default=workspace / "md",
      help="Markdown and *_media directory",
  )
  parser.add_argument(
      "--list-dirs", action="store_true",
      help="Allow directory listings under /materials/",
  )
  args = parser.parse_args()
  for option, path in (
      ("--materials-dir", args.materials_dir),
      ("--md-dir", args.md_dir),
  ):
    if not path.is_dir():
      parser.error(f"{option} must be an existing directory: {path}")

  import uvicorn
  uvicorn.run(
      create_app(args.materials_dir, args.md_dir, args.list_dirs),
      host=args.host,
      port=args.port,
      log_config=build_log_config(),
  )


if __name__ == "__main__":
  main()
