"""Anonymous Chainlit frontend for an existing AnythingLLM workspace."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import re
import time
import unicodedata
from urllib.parse import quote, unquote, urlsplit
import uuid
from weakref import WeakKeyDictionary

import chainlit as cl
import httpx

try:
  from tools.anythingllm.update_anythingllm import load_config
except ModuleNotFoundError as error:
  if error.name not in ("tools", "tools.anythingllm"):
    raise
  from update_anythingllm import load_config

logger = logging.getLogger(__name__)
DEFAULT_MAX_CONCURRENT = 2
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_SOURCE_ITEMS = 12
MAX_CHUNKS_PER_SOURCE = 5
MAX_EXCERPT_CHARS = 12000
MAX_SESSION_SOURCES = 200
MAX_ACTION_LABEL_CHARS = 48
ACTIVITY_STEP_NAME = "Agent activity"
REASONING_STEP_NAME = "Reasoning"
MAX_STEP_PREVIEW_COLS = 60
REASONING_PREVIEW_INTERVAL = 0.35
_PREVIEW_TAIL_SCAN_CHARS = 2000
_LEADING_MD_RE = re.compile(r"^(?:(?:#{1,6}|[>+*-]|\d+[.)])\s+)+")
SOURCE_ACTION_NAME = "open_source"
SOURCE_ICONS = {
    "text": "file-text",
    "pdf": "book-open",
    "image": "image",
}


def _clean_label(value: str) -> str:
  return " ".join(value.split())


def _utc_now() -> str:
  return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def _char_cols(ch: str) -> int:
  return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_cols(text: str) -> int:
  return sum(_char_cols(ch) for ch in text)


def _clean_preview_text(text: str) -> str:
  cleaned = " ".join(text.split())
  cleaned = _LEADING_MD_RE.sub("", cleaned)
  cleaned = cleaned.replace("**", "").replace("`", "")
  return " ".join(cleaned.split())


def _truncate_head(text: str, max_cols: int = MAX_STEP_PREVIEW_COLS) -> str:
  if _display_cols(text) <= max_cols:
    return text
  limit = max(1, max_cols - 1)
  cols = 0
  end = 0
  for idx, ch in enumerate(text):
    w = _char_cols(ch)
    if cols + w > limit:
      break
    cols += w
    end = idx + 1
  prefix = text[:end]
  if end < len(text) and not text[end].isspace():
    space = prefix.rfind(" ")
    if space > 0 and len(prefix) - space <= 12:
      prefix = prefix[:space]
  return prefix.rstrip() + "…"


def _truncate_tail(text: str, max_cols: int = MAX_STEP_PREVIEW_COLS) -> str:
  if _display_cols(text) <= max_cols:
    return text
  limit = max(1, max_cols - 1)
  cols = 0
  start = len(text)
  for idx in range(len(text) - 1, -1, -1):
    w = _char_cols(text[idx])
    if cols + w > limit:
      break
    cols += w
    start = idx
  suffix = text[start:]
  if start > 0 and not text[start - 1].isspace():
    space = suffix.find(" ")
    if 0 <= space <= 12 and space + 1 < len(suffix):
      suffix = suffix[space + 1:]
  return "…" + suffix.lstrip()


def _activity_preview(thought: str) -> str:
  cleaned = _clean_preview_text(thought)
  return _truncate_head(cleaned) if cleaned else ""


def _pick_latest_line(text: str) -> str:
  fallback = ""
  for raw_line in reversed(text.splitlines()):
    cleaned = _clean_preview_text(raw_line)
    if not cleaned:
      continue
    if not fallback:
      fallback = cleaned
    if any(ch.isalnum() for ch in cleaned):
      return cleaned
  return fallback


def _reasoning_preview(text: str) -> str:
  if not text:
    return ""
  tail = text[-_PREVIEW_TAIL_SCAN_CHARS:] if len(text) > _PREVIEW_TAIL_SCAN_CHARS else text
  chosen = _pick_latest_line(tail)
  if not any(ch.isalnum() for ch in chosen) and len(text) > _PREVIEW_TAIL_SCAN_CHARS:
    chosen = _pick_latest_line(text)
  return _truncate_tail(chosen) if chosen else ""


def _format_step_name(base: str, preview: str) -> str:
  return f"{base}: {preview}" if preview else base


def _is_allowed_local_origin(parsed) -> bool:
  """Allow relative URLs, private/loopback/single-label hosts, or configured origin."""
  if not parsed.netloc:
    return True
  configured = os.environ.get("ANYTHINGLLM_MATERIALS_ORIGIN", "").strip()
  if configured:
    expected = urlsplit(configured)
    if (
        expected.scheme
        and expected.netloc
        and parsed.scheme.lower() == expected.scheme.lower()
        and parsed.netloc.lower() == expected.netloc.lower()
    ):
      return True
  host = (parsed.hostname or "").lower()
  if not host:
    return False
  if host == "localhost" or ("." not in host and ":" not in host):
    return True
  try:
    addr = ipaddress.ip_address(host)
  except ValueError:
    return False
  return addr.is_private or addr.is_loopback or addr.is_link_local


def _normalize_local_url(raw_url: str) -> tuple[str, str, int | None] | None:
  """Return (route, relative_url, page) for safe /materials/ or /media/ URLs."""
  raw_url = raw_url.strip()
  if not raw_url:
    return None
  parsed = urlsplit(raw_url)
  if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
    return None
  if not _is_allowed_local_origin(parsed):
    return None
  clean_path = unquote(parsed.path)
  if "\\" in clean_path or "\x00" in clean_path:
    return None
  parts = [part for part in clean_path.split("/") if part and part != "."]
  if len(parts) < 2 or any(part == ".." for part in parts):
    return None
  route = parts[0]
  if route not in ("materials", "media"):
    return None
  if route == "media":
    if len(parts) < 3 or not parts[-2].endswith("_media"):
      return None
    suffix = "." + parts[-1].rsplit(".", 1)[-1].lower() if "." in parts[-1] else ""
    if suffix not in IMAGE_EXTENSIONS:
      return None
  page = None
  if parsed.fragment:
    match = re.fullmatch(r"page=(\d+)", parsed.fragment, re.IGNORECASE)
    if match:
      page_num = int(match.group(1))
      if page_num >= 1:
        page = page_num
  rel_url = "/" + "/".join(quote(part, safe="") for part in parts)
  return route, rel_url, page


PROVENANCE_SOURCE_RE = re.compile(r"^> - Source: `([^`\r\n]+)`(?:\s+.*)?$")


def _extract_provenance_source(text: str) -> str:
  """Extract materials-relative source path from a leading Provenance header."""
  lines = text.lstrip("\ufeff").splitlines()
  if not lines or lines[0].strip() != "> **Provenance**":
    return ""
  for line in lines[1:]:
    if not line.startswith(">"):
      break
    if line.startswith("> - Source:"):
      match = PROVENANCE_SOURCE_RE.fullmatch(line.strip())
      if match:
        return match.group(1)
  return ""


def _normalize_doc_source(raw_source: str) -> tuple[str, str, int | None] | None:
  """Normalize an AnythingLLM docSource (materials-relative path or URL)."""
  raw_source = raw_source.strip()
  if not raw_source or "\\" in raw_source or "\x00" in raw_source:
    return None
  if raw_source.startswith(("http://", "https://", "/")):
    return _normalize_local_url(raw_source)
  if re.match(r"^[A-Za-z]:", raw_source):
    return None
  parts = [part for part in raw_source.split("/") if part and part != "."]
  if not parts or any(part == ".." for part in parts):
    return None
  if not re.search(r"\.[A-Za-z0-9]{1,8}$", parts[-1]):
    return None
  rel_url = "/materials/" + "/".join(quote(part, safe="") for part in parts)
  return "materials", rel_url, None


def extract_markdown_links(text: str) -> list[tuple[str, str]]:
  """Extract [label](url) links from Markdown, handling balanced parens and <url>."""
  links: list[tuple[str, str]] = []
  index = 0
  length = len(text)
  while index < length:
    if text[index] == "\\":
      index += 2
      continue
    if text[index] != "[":
      index += 1
      continue
    label_end = index + 1
    bracket_depth = 1
    while label_end < length and bracket_depth > 0:
      ch = text[label_end]
      if ch == "\\":
        label_end += 2
        continue
      if ch == "[":
        bracket_depth += 1
      elif ch == "]":
        bracket_depth -= 1
      elif ch == "\n":
        break
      label_end += 1
    if bracket_depth != 0 or label_end >= length or text[label_end] != "(":
      index += 1
      continue
    label = text[index + 1:label_end - 1].strip()
    url_start = label_end + 1
    while url_start < length and text[url_start] in " \t":
      url_start += 1
    if url_start >= length:
      break
    if text[url_start] == "<":
      url_end = text.find(">", url_start + 1)
      if url_end < 0:
        index = label_end
        continue
      raw_url = text[url_start + 1:url_end].strip()
      cursor = url_end + 1
      while cursor < length and text[cursor] in " \t":
        cursor += 1
    else:
      cursor = url_start
      paren_depth = 0
      while cursor < length:
        ch = text[cursor]
        if ch == "\\":
          cursor += 2
          continue
        if ch == "(":
          paren_depth += 1
        elif ch == ")":
          if paren_depth == 0:
            break
          paren_depth -= 1
        elif ch in " \t\r\n":
          break
        cursor += 1
      raw_url = text[url_start:cursor].strip()
      while cursor < length and text[cursor] not in ")\n":
        cursor += 1
    if cursor >= length or text[cursor] != ")":
      index = label_end
      continue
    if raw_url:
      links.append((label, raw_url))
    index = cursor + 1
  return links


def _truncate_label(text: str) -> str:
  if len(text) <= MAX_ACTION_LABEL_CHARS:
    return text
  return text[:MAX_ACTION_LABEL_CHARS - 1].rstrip() + "…"


def _short_title(label: str) -> str:
  cleaned = _clean_label(label)
  if "/" in cleaned:
    cleaned = cleaned.rsplit("/", 1)[-1]
  return cleaned or label


def _display_name_for_url(rel_url: str, fallback: str = "") -> str:
  fallback = _clean_label(fallback)
  parts = [unquote(part) for part in rel_url.split("/") if part]
  if not parts:
    return fallback or rel_url
  if parts[0] == "media" and len(parts) >= 3 and parts[-2].endswith("_media"):
    doc_name = _clean_label(parts[-2][:-len("_media")])
    if fallback:
      return f"{fallback} ({doc_name})"
    return f"{doc_name} / {_clean_label(parts[-1])}"
  return fallback or _clean_label(parts[-1])


def _truncate_excerpt(text: str) -> str:
  if len(text) <= MAX_EXCERPT_CHARS:
    return text
  suffix = "\n\n... (truncated)"
  return text[:MAX_EXCERPT_CHARS - len(suffix)].rstrip() + suffix


def build_source_entries(base_content: str, sources: list[dict]) -> list[dict]:
  """Build normalized source preview entries from structured sources and cited links."""
  seen_urls: set[str] = set()
  entries: list[dict] = []

  def add_entry(kind: str, prefix: str, title: str, **extra) -> None:
    entries.append({
        "kind": kind,
        "title": title,
        "button_label": _truncate_label(f"{prefix}: {_short_title(title)}"),
        **extra,
    })

  # 1. Group structured AnythingLLM sources by document.
  grouped: dict[str, dict] = {}
  for source in sources:
    if not isinstance(source, dict):
      continue
    title = _clean_label(source["title"]) if isinstance(source.get("title"), str) else ""
    doc_source = source.get("docSource") if isinstance(source.get("docSource"), str) else ""
    text = source.get("text") if isinstance(source.get("text"), str) else ""
    if not doc_source and text:
      doc_source = _extract_provenance_source(text)
    raw_score = source.get("score")
    score = raw_score if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else None
    normalized = _normalize_doc_source(doc_source) if doc_source else None
    is_agent_memory = (
        title == "agent-memory.txt"
        or source.get("docAuthor") == "@agent"
        or source.get("url") == "file://embed-via-agent.txt"
    )
    key = normalized[1] if normalized else (title or text[:80].strip())
    if not key:
      continue
    entry = grouped.get(key)
    if entry is None:
      if len(grouped) >= MAX_SOURCE_ITEMS:
        continue
      entry = {
          "title": title,
          "normalized": normalized,
          "chunks": [],
          "best_score": score,
          "is_agent_memory": is_agent_memory,
      }
      grouped[key] = entry
    else:
      entry["is_agent_memory"] = entry["is_agent_memory"] or is_agent_memory
      if score is not None and (entry["best_score"] is None or score > entry["best_score"]):
        entry["best_score"] = score
    stripped_text = text.strip()
    if (
        stripped_text
        and len(entry["chunks"]) < MAX_CHUNKS_PER_SOURCE
        and stripped_text not in entry["chunks"]
    ):
      entry["chunks"].append(stripped_text)

  item_count = 0
  for entry in grouped.values():
    normalized = entry["normalized"]
    rel_url = normalized[1] if normalized else None
    page = normalized[2] if normalized else None
    label = entry["title"] or (_display_name_for_url(rel_url) if rel_url else "Source")
    has_pdf = bool(rel_url and rel_url.lower().endswith(".pdf"))
    if not entry["chunks"] and not has_pdf:
      continue
    if rel_url:
      seen_urls.add(rel_url)
    item_count += 1

    if entry["chunks"]:
      header_parts = [f"### {label}"]
      if entry["is_agent_memory"]:
        header_parts.append("*Warning: User-provided memory (not from the reference library).*")
      if entry["best_score"] is not None:
        header_parts.append(f"*Relevance score: {entry['best_score']:.2f}*")
      if rel_url:
        header_parts.append(f"[Open source file]({rel_url})")
      body = _truncate_excerpt("\n\n---\n\n".join(entry["chunks"]))
      add_entry("text", "Excerpt", label, content="\n\n".join(header_parts) + "\n\n---\n\n" + body)
    if has_pdf:
      add_entry("pdf", "PDF", label, url=rel_url, page=page)

  # 2. Extract /materials/*.pdf and /media/* links already cited in the answer.
  for link_label, raw_url in extract_markdown_links(base_content):
    if item_count >= MAX_SOURCE_ITEMS:
      break
    normalized = _normalize_local_url(raw_url)
    if normalized is None:
      continue
    route, rel_url, page = normalized
    if rel_url in seen_urls:
      continue
    if route == "materials" and rel_url.lower().endswith(".pdf"):
      seen_urls.add(rel_url)
      item_count += 1
      add_entry("pdf", "PDF", _display_name_for_url(rel_url, fallback=link_label), url=rel_url, page=page)
    elif route == "media":
      seen_urls.add(rel_url)
      item_count += 1
      add_entry("image", "Image", _display_name_for_url(rel_url, fallback=link_label), url=rel_url)

  return entries


def build_source_actions(base_content: str, sources: list[dict]) -> list[cl.Action]:
  """Store source entries in the session and return on-click Chainlit action pills."""
  entries = build_source_entries(base_content, sources)
  if not entries:
    return []
  store = cl.user_session.get("anythingllm_sources")
  if not isinstance(store, dict):
    store = {}
    cl.user_session.set("anythingllm_sources", store)
  actions: list[cl.Action] = []
  for entry in entries:
    source_id = str(uuid.uuid4())
    store[source_id] = entry
    while len(store) > MAX_SESSION_SOURCES:
      store.pop(next(iter(store)))
    actions.append(
        cl.Action(
            name=SOURCE_ACTION_NAME,
            payload={"source_id": source_id},
            label=entry["button_label"],
            tooltip=entry["title"],
            icon=SOURCE_ICONS.get(entry["kind"]),
        )
    )
  return actions


class _Limiter:
  def __init__(self, limit: int):
    self.limit = limit
    self.semaphore = asyncio.Semaphore(limit)
    self.active_sessions: set[str] = set()


_limiters: WeakKeyDictionary[asyncio.AbstractEventLoop, _Limiter] = WeakKeyDictionary()


def max_concurrent_requests() -> int:
  raw = os.environ.get("ANYTHINGLLM_MAX_CONCURRENT", "").strip()
  if not raw:
    return DEFAULT_MAX_CONCURRENT
  try:
    value = int(raw)
    if value >= 1:
      return value
  except ValueError:
    pass
  logger.warning(
      "Invalid ANYTHINGLLM_MAX_CONCURRENT=%r; using default %d",
      raw,
      DEFAULT_MAX_CONCURRENT,
  )
  return DEFAULT_MAX_CONCURRENT


def _get_limiter() -> _Limiter:
  loop = asyncio.get_running_loop()
  limit = max_concurrent_requests()
  limiter = _limiters.get(loop)
  if limiter is None or (limiter.limit != limit and not limiter.active_sessions):
    limiter = _Limiter(limit)
    _limiters[loop] = limiter
  return limiter


class AnythingLLMError(Exception):
  pass


class ReasoningParser:
  """Split streamed text into answer and reasoning, including split tags."""

  def __init__(self):
    self.pending = ""
    self.in_reasoning = False
    self.inline_ticks = 0
    self.inline_scan = 0
    self.fence_char = ""
    self.fence_length = 0
    self.fence_quotes = 0
    self.fence_indent = 0
    self.line_indent: int | None = 0
    self.line_quotes = 0
    self.quote_space = False
    self.line_prefix: str | None = ""
    self.indented_line = False
    self.escaped = False

  def feed(self, text: str) -> list[tuple[bool, str]]:
    return self._parse(text, final=False)

  def _parse(self, text: str, final: bool) -> list[tuple[bool, str]]:
    self.pending += text
    parts: list[tuple[bool, str]] = []
    segment: list[str] = []
    index = 0

    def emit(value: str) -> None:
      segment.append(value)
      if self.in_reasoning:
        return
      for char in value:
        if char == "\n":
          self.line_indent = 0
          self.line_quotes = 0
          self.quote_space = False
          self.line_prefix = ""
          self.indented_line = False
          continue
        if self.line_prefix is not None:
          self.line_prefix = (self.line_prefix + char if len(self.line_prefix) < 100 else None)
        if self.line_indent is not None:
          if self.quote_space and char == " ":
            self.quote_space = False
          elif char == " ":
            self.quote_space = False
            self.line_indent += 1
          elif char == "\t":
            self.quote_space = False
            self.line_indent += 4 - self.line_indent % 4
          else:
            self.quote_space = False
            self.indented_line = self.line_indent >= 4
            self.line_indent = None

    while index < len(self.pending):
      if self.inline_ticks:
        start = self.pending.find("`", self.inline_scan)
        if start < 0:
          if not final:
            self.inline_scan = len(self.pending)
            break
          emit(self.pending[:self.inline_ticks])
          index = self.inline_ticks
          self.inline_ticks = 0
          continue
        end = start
        while end < len(self.pending) and self.pending[end] == "`":
          end += 1
        if end == len(self.pending) and not final:
          self.inline_scan = start
          break
        if end - start == self.inline_ticks:
          emit(self.pending[:end])
          index = end
          self.inline_ticks = 0
        else:
          self.inline_scan = end
        continue

      char = self.pending[index]
      if not self.in_reasoning:
        if self.escaped:
          self.escaped = False
          emit(char)
          index += 1
          continue
        if not self.fence_char and char == "\\":
          self.escaped = True
          emit(char)
          index += 1
          continue

        indent_limit = 3 + (self.fence_indent if self.fence_char else 0)
        at_line_start = self.line_indent is not None and self.line_indent <= indent_limit
        if (at_line_start and char == ">"
            and (not self.fence_char or self.line_quotes < self.fence_quotes)):
          emit(char)
          self.line_indent = 0
          self.line_quotes += 1
          self.quote_space = True
          index += 1
          continue
        if self.fence_char and self.line_quotes != self.fence_quotes:
          at_line_start = False
        list_prefix = None
        if char in "`~" and not self.fence_char and self.line_prefix is not None:
          list_prefix = re.fullmatch(
              r"(?: {0,3}> ?)*(?P<item> {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]{1,4})",
              self.line_prefix,
          )
        if char == "`" or (char == "~" and (at_line_start or self.fence_char or list_prefix)):
          end = index
          while end < len(self.pending) and self.pending[end] == char:
            end += 1
          if end == len(self.pending) and not final:
            break
          count = end - index
          if self.fence_char:
            if at_line_start and char == self.fence_char and count >= self.fence_length:
              tail = end
              while tail < len(self.pending) and self.pending[tail] in " \t\r":
                tail += 1
              if tail == len(self.pending) and not final:
                break
              if tail == len(self.pending) or self.pending[tail] == "\n":
                self.fence_char = ""
                self.fence_length = 0
          elif not self.indented_line and (self.line_indent is None or self.line_indent < 4):
            if (at_line_start or list_prefix) and count >= 3:
              self.fence_char = char
              self.fence_length = count
              self.fence_quotes = self.line_quotes
              self.fence_indent = len(list_prefix["item"].expandtabs(4)) if list_prefix else 0
            elif char == "`":
              self.pending = self.pending[index:]
              index = 0
              self.inline_ticks = count
              self.inline_scan = count
              continue
          emit(self.pending[index:end])
          index = end
          continue

      in_code = (
          not self.in_reasoning
          and (self.fence_char or self.indented_line
               or (self.line_indent is not None and self.line_indent >= 4))
      )
      if not in_code and char == "<":
        tag = "</think>" if self.in_reasoning else "<think>"
        remaining_length = len(self.pending) - index
        if (not final and remaining_length < len(tag)
            and tag.startswith(self.pending[index:])):
          break
        if self.pending.startswith(tag, index):
          if segment:
            parts.append((self.in_reasoning, "".join(segment)))
            segment = []
          self.in_reasoning = not self.in_reasoning
          index += len(tag)
          continue
      emit(char)
      index += 1

    if segment:
      parts.append((self.in_reasoning, "".join(segment)))
    self.pending = self.pending[index:]
    return parts

  def finish(self) -> list[tuple[bool, str]]:
    return self._parse("", final=True)


async def events(response: httpx.Response) -> AsyncIterator[dict]:
  """Decode SSE data fields, including multiline events and a final partial event."""
  fields = []
  async for line in response.aiter_lines():
    if not line:
      if fields:
        yield parse_event(fields)
        fields = []
    elif line.startswith("data:"):
      fields.append(line[5:].removeprefix(" "))
  if fields:
    yield parse_event(fields)


def parse_event(fields: list[str]) -> dict:
  try:
    result = json.loads("\n".join(fields))
  except json.JSONDecodeError as error:
    raise AnythingLLMError("Invalid event from AnythingLLM") from error
  if not isinstance(result, dict):
    raise AnythingLLMError("Invalid event from AnythingLLM")
  return result


@cl.on_chat_start
async def on_chat_start() -> None:
  cl.user_session.set("anythingllm_session_id", str(uuid.uuid4()))
  cl.user_session.set("anythingllm_sources", {})


@cl.action_callback(SOURCE_ACTION_NAME)
async def on_open_source(action: cl.Action) -> None:
  store = cl.user_session.get("anythingllm_sources")
  source_id = action.payload.get("source_id") if isinstance(action.payload, dict) else None
  entry = store.get(source_id) if isinstance(store, dict) and isinstance(source_id, str) else None
  if not entry:
    return
  kind = entry["kind"]
  title = entry["title"]
  if kind == "text":
    element = cl.Text(name=title, content=entry["content"], display="page")
  elif kind == "pdf":
    element = cl.Pdf(name=title, url=entry["url"], page=entry.get("page"), display="page")
  elif kind == "image":
    element = cl.Image(name=title, url=entry["url"], display="page")
  else:
    return
  await cl.ElementSidebar.set_elements([element], key=str(uuid.uuid4()))
  await cl.ElementSidebar.set_title(title)


@cl.on_message
async def on_message(message: cl.Message) -> None:
  session_id = cl.user_session.get("anythingllm_session_id")
  if not session_id:
    logger.error("Chainlit session has no AnythingLLM session identifier")
    await cl.Message(content="Unable to start this chat. Please start a new chat.").send()
    return

  limiter = _get_limiter()
  if session_id in limiter.active_sessions:
    await cl.Message(
        content="A previous request is still running in this chat. Please wait for it to finish."
    ).send()
    return

  limiter.active_sessions.add(session_id)
  acquired = False
  queue_notice = None
  try:
    config = load_config()
    url = f"{config.base_url}/workspace/{quote(config.workspace_slug, safe='')}/stream-chat"
    output = cl.Message(content="")
    step_parent_id = getattr(output, "parent_id", None)
    content = ""
    parser = ReasoningParser()
    reasoning = None
    reasoning_preview_at = 0.0
    activity = None
    thoughts = []
    sources: list[dict] = []
    output_started = False
    completed = False
    file_output = False

    async def finish_step(step: cl.Step | None, base_name: str, *, send: bool = False) -> None:
      if step is None:
        return
      was_open = getattr(step, "end", None) is None
      was_streaming = getattr(step, "streaming", False)
      changed = step.name != base_name or was_open
      step.name = base_name
      if was_open:
        step.end = _utc_now()
      if send:
        await step.send()
      elif changed or was_streaming:
        await step.update()

    async def display(parts: list[tuple[bool, str]]) -> None:
      nonlocal output_started, reasoning, reasoning_preview_at
      for is_reasoning, text in parts:
        if is_reasoning:
          if activity is not None and getattr(activity, "end", None) is None:
            await finish_step(activity, ACTIVITY_STEP_NAME)
          now = time.monotonic()
          if reasoning is None:
            reasoning = cl.Step(
                name=REASONING_STEP_NAME,
                type="tool",
                parent_id=step_parent_id,
                default_open=False,
                metadata={"avatarName": REASONING_STEP_NAME},
            )
            reasoning.start = _utc_now()
            reasoning.name = _format_step_name(REASONING_STEP_NAME, _reasoning_preview(text))
            await reasoning.stream_token(text)
            reasoning_preview_at = now
          else:
            reopened = getattr(reasoning, "end", None) is not None
            if reopened:
              reasoning.end = None
            needs_initial = reasoning.name == REASONING_STEP_NAME
            due = reopened or needs_initial or (now - reasoning_preview_at >= REASONING_PREVIEW_INTERVAL)
            if not reasoning.streaming:
              if due:
                preview = _reasoning_preview(reasoning.output + text)
                new_name = _format_step_name(REASONING_STEP_NAME, preview)
                if new_name != reasoning.name:
                  reasoning.name = new_name
                  reasoning_preview_at = now
              await reasoning.stream_token(text)
            else:
              await reasoning.stream_token(text)
              if due:
                preview = _reasoning_preview(reasoning.output)
                new_name = _format_step_name(REASONING_STEP_NAME, preview)
                if new_name != reasoning.name or reopened:
                  reasoning.name = new_name
                  await reasoning.update()
                  reasoning_preview_at = now
        else:
          if activity is not None and getattr(activity, "end", None) is None:
            await finish_step(activity, ACTIVITY_STEP_NAME)
          if reasoning is not None and getattr(reasoning, "end", None) is None:
            await finish_step(reasoning, REASONING_STEP_NAME)
          await output.stream_token(text)
          output_started = True

    async def display_thought(thought: str) -> None:
      nonlocal activity
      new_name = _format_step_name(ACTIVITY_STEP_NAME, _activity_preview(thought))
      token = ("\n\n" if thoughts else "") + thought
      if activity is None:
        activity = cl.Step(
            name=ACTIVITY_STEP_NAME,
            type="tool",
            parent_id=step_parent_id,
            default_open=False,
            metadata={"avatarName": ACTIVITY_STEP_NAME},
        )
        activity.start = _utc_now()
        activity.name = new_name
        await activity.stream_token(token)
      else:
        reopened = getattr(activity, "end", None) is not None
        if reopened:
          activity.end = None
        if not activity.streaming:
          activity.name = new_name
          await activity.stream_token(token)
        else:
          await activity.stream_token(token)
          if new_name != activity.name or reopened:
            activity.name = new_name
            await activity.update()
      thoughts.append(thought)

    if limiter.semaphore.locked():
      notice = cl.Message(content="Server is busy. Waiting for an available slot...")
      await notice.send()
      queue_notice = notice
    await limiter.semaphore.acquire()
    acquired = True
    if queue_notice is not None:
      await queue_notice.remove()
      queue_notice = None

    try:
      timeout = httpx.Timeout(connect=10, read=1800, write=30, pool=10)
      async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST", url, headers=config.headers,
            json={"message": message.content, "mode": "automatic", "sessionId": session_id},
        ) as response:
          response.raise_for_status()
          async for event in events(response):
            if event.get("error") or event.get("type") == "abort":
              raise AnythingLLMError(f"AnythingLLM rejected the request: {event.get('error')}")
            kind = event.get("type")
            text = event.get("textResponse")
            if kind == "finalizeResponseStream" and isinstance(event.get("thoughts"), list):
              final_thoughts = event["thoughts"]
              if any(not isinstance(item, str) or not item.strip() for item in final_thoughts):
                logger.warning("AnythingLLM sent invalid agent activity in its final response")
                final_thoughts = [
                    item for item in final_thoughts if isinstance(item, str) and item.strip()
                ]
              if final_thoughts[:len(thoughts)] == thoughts:
                for thought in final_thoughts[len(thoughts):]:
                  await display_thought(thought)
              elif final_thoughts and activity is not None:
                logger.warning("AnythingLLM's final agent activity differed from the stream")
                thoughts = final_thoughts
                activity.output = "\n\n".join(thoughts)
                await activity.update()
            if kind == "agentThought":
              thought = event.get("thought")
              if isinstance(thought, str) and thought.strip():
                await display_thought(thought)
              else:
                logger.warning("AnythingLLM sent an invalid or empty agent activity event")
            elif kind == "textResponseChunk" and isinstance(text, str) and text:
              content += text
              await display(parser.feed(text))
            elif kind in ("textResponse", "finalizeResponseStream") and isinstance(text, str):
              if text.startswith(content):
                await display(parser.feed(text[len(content):]))
              elif text != content:
                if reasoning is not None:
                  await reasoning.remove()
                  reasoning = None
                  reasoning_preview_at = 0.0
                parser = ReasoningParser()
                if output_started:
                  await output.remove()
                  output = cl.Message(content="")
                  output_started = False
                await display(parser.feed(text))
              content = text
            elif kind == "fileDownload":
              file_output = True
            if isinstance(event.get("sources"), list) and event["sources"]:
              sources = [item for item in event["sources"] if isinstance(item, dict)]
            if event.get("outputs"):
              file_output = True
            if event.get("close") is True or kind == "finalizeResponseStream":
              completed = True
      if not completed:
        raise AnythingLLMError("AnythingLLM stream ended before completion")
      await display(parser.finish())
      await finish_step(reasoning, REASONING_STEP_NAME, send=True)
      await finish_step(activity, ACTIVITY_STEP_NAME, send=True)
      if not output.content and not file_output:
        raise AnythingLLMError("AnythingLLM returned an empty response")
      if file_output:
        notice = "\n\nFiles generated by the AnythingLLM agent are not supported in this interface."
        await output.stream_token(notice)
      source_actions = build_source_actions(output.content, sources)
      if source_actions:
        output.actions = [*getattr(output, "actions", []), *source_actions]
      await output.send()
    except (httpx.HTTPError, AnythingLLMError) as error:
      logger.error("AnythingLLM chat failed: %s", error)
      await display(parser.finish())
      await finish_step(reasoning, REASONING_STEP_NAME, send=True)
      await finish_step(activity, ACTIVITY_STEP_NAME, send=True)
      if output_started:
        await output.send()
      await cl.Message(content="AnythingLLM could not complete the response. Check the server logs.").send()
  finally:
    if acquired:
      limiter.semaphore.release()
    limiter.active_sessions.discard(session_id)
    if queue_notice is not None:
      try:
        await queue_notice.remove()
      except Exception as error:
        logger.debug("Failed to remove queue notice: %s", error)
