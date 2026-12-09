"""Anonymous Chainlit frontend for an existing AnythingLLM workspace."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ipaddress
import json
import logging
import os
import re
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


def _clean_label(value: str) -> str:
  return " ".join(value.split())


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
  if host == "localhost" or "." not in host:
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
      close_paren = url_end + 1
      while close_paren < length and text[close_paren] in " \t":
        close_paren += 1
      if close_paren >= length or text[close_paren] != ")":
        index = label_end
        continue
      end_pos = close_paren + 1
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
      close_paren = cursor
      while close_paren < length and text[close_paren] != ")":
        if text[close_paren] == "\n":
          break
        close_paren += 1
      if close_paren >= length or text[close_paren] != ")":
        index = label_end
        continue
      end_pos = close_paren + 1
    if raw_url:
      links.append((label, raw_url))
    index = end_pos
  return links


def _unique_pill_name(prefix: str, start: int, base_content: str, used: set[str]) -> tuple[str, int]:
  number = start
  while True:
    candidate = f"{prefix} {number}"
    if candidate not in base_content and candidate not in used:
      used.add(candidate)
      return candidate, number + 1
    number += 1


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


def build_source_elements(
    base_content: str, sources: list[dict]
) -> tuple[list[cl.Element], str]:
  """Build Chainlit side-panel elements and a matching Markdown footer."""
  seen_urls: set[str] = set()
  candidates: list[dict] = []

  # 1. Group structured AnythingLLM sources by document.
  grouped: dict[str, dict] = {}
  for source in sources:
    if not isinstance(source, dict):
      continue
    title = _clean_label(source["title"]) if isinstance(source.get("title"), str) else ""
    doc_source = source.get("docSource") if isinstance(source.get("docSource"), str) else ""
    text = source.get("text") if isinstance(source.get("text"), str) else ""
    score = source.get("score") if isinstance(source.get("score"), (int, float)) else None
    normalized = _normalize_doc_source(doc_source) if doc_source else None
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
      }
      grouped[key] = entry
    elif score is not None and (entry["best_score"] is None or score > entry["best_score"]):
      entry["best_score"] = score
    stripped_text = text.strip()
    if (
        stripped_text
        and len(entry["chunks"]) < MAX_CHUNKS_PER_SOURCE
        and stripped_text not in entry["chunks"]
    ):
      entry["chunks"].append(stripped_text)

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
    candidates.append({
        "kind": "source",
        "label": label,
        "rel_url": rel_url,
        "page": page,
        "chunks": entry["chunks"],
        "best_score": entry["best_score"],
        "has_pdf": has_pdf,
    })

  # 2. Extract /materials/*.pdf and /media/* links already cited in the answer.
  for link_label, raw_url in extract_markdown_links(base_content):
    if len(candidates) >= MAX_SOURCE_ITEMS:
      break
    normalized = _normalize_local_url(raw_url)
    if normalized is None:
      continue
    route, rel_url, page = normalized
    if rel_url in seen_urls:
      continue
    if route == "materials" and rel_url.lower().endswith(".pdf"):
      seen_urls.add(rel_url)
      candidates.append({
          "kind": "pdf",
          "label": _display_name_for_url(rel_url, fallback=link_label),
          "rel_url": rel_url,
          "page": page,
      })
    elif route == "media":
      seen_urls.add(rel_url)
      candidates.append({
          "kind": "image",
          "label": _display_name_for_url(rel_url, fallback=link_label),
          "rel_url": rel_url,
      })

  if not candidates:
    return [], ""

  # Avoid colliding with any text in either the answer or the footer labels.
  avoid_text = base_content + "\n" + "\n".join(item["label"] for item in candidates)
  elements: list[cl.Element] = []
  lines: list[str] = []
  used_names: set[str] = set()
  excerpt_idx = 1
  pdf_idx = 1
  image_idx = 1

  for item in candidates:
    label = item["label"]
    if item["kind"] == "source":
      pills: list[str] = []
      rel_url = item["rel_url"]
      if item["chunks"]:
        name, excerpt_idx = _unique_pill_name("Excerpt", excerpt_idx, avoid_text, used_names)
        header_parts = [f"### {label}"]
        if item["best_score"] is not None:
          header_parts.append(f"*Relevance score: {item['best_score']:.2f}*")
        if rel_url:
          header_parts.append(f"[Open source file]({rel_url})")
        body = _truncate_excerpt("\n\n---\n\n".join(item["chunks"]))
        snippet = "\n\n".join(header_parts) + "\n\n---\n\n" + body
        elements.append(cl.Text(name=name, content=snippet, display="side"))
        pills.append(name)
      if item["has_pdf"]:
        name, pdf_idx = _unique_pill_name("PDF", pdf_idx, avoid_text, used_names)
        elements.append(cl.Pdf(name=name, url=rel_url, page=item["page"], display="side"))
        pills.append(name)
      lines.append(f"- {' · '.join(pills)} — {label}")
    elif item["kind"] == "pdf":
      name, pdf_idx = _unique_pill_name("PDF", pdf_idx, avoid_text, used_names)
      elements.append(cl.Pdf(name=name, url=item["rel_url"], page=item["page"], display="side"))
      lines.append(f"- {name} — {label}")
    elif item["kind"] == "image":
      name, image_idx = _unique_pill_name("Image", image_idx, avoid_text, used_names)
      elements.append(cl.Image(name=name, url=item["rel_url"], display="side"))
      lines.append(f"- {name} — {label}")

  footer = "\n\n---\n**Sources**\n" + "\n".join(lines)
  return elements, footer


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
  except ValueError:
    logger.warning(
        "Invalid ANYTHINGLLM_MAX_CONCURRENT=%r; using default %d",
        raw,
        DEFAULT_MAX_CONCURRENT,
    )
    return DEFAULT_MAX_CONCURRENT
  if value < 1:
    logger.warning(
        "Invalid ANYTHINGLLM_MAX_CONCURRENT=%r; using default %d",
        raw,
        DEFAULT_MAX_CONCURRENT,
    )
    return DEFAULT_MAX_CONCURRENT
  return value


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
        if not self.inline_ticks and not self.fence_char and char == "\\":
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
          and (self.inline_ticks or self.fence_char or self.indented_line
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
    activity = None
    thoughts = []
    sources: list[dict] = []
    output_started = False
    completed = False
    file_output = False

    async def display(parts: list[tuple[bool, str]]) -> None:
      nonlocal output_started, reasoning
      for is_reasoning, text in parts:
        if is_reasoning:
          if reasoning is None:
            reasoning = cl.Step(
                name="Reasoning", type="tool", parent_id=step_parent_id, default_open=False
            )
          await reasoning.stream_token(text)
        else:
          await output.stream_token(text)
          output_started = True

    async def display_thought(thought: str) -> None:
      nonlocal activity
      if activity is None:
        activity = cl.Step(
            name="Agent activity", type="tool", parent_id=step_parent_id, default_open=False
        )
      await activity.stream_token(("\n\n" if thoughts else "") + thought)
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
      if reasoning is not None:
        await reasoning.send()
      if activity is not None:
        await activity.send()
      if not output.content and not file_output:
        raise AnythingLLMError("AnythingLLM returned an empty response")
      if file_output:
        notice = "\n\nFiles generated by the AnythingLLM agent are not supported in this interface."
        await output.stream_token(notice)
      source_elements, source_footer = build_source_elements(output.content, sources)
      if source_elements:
        output.elements = [*getattr(output, "elements", []), *source_elements]
        await output.stream_token(source_footer)
      await output.send()
    except (httpx.HTTPError, AnythingLLMError) as error:
      logger.error("AnythingLLM chat failed: %s", error)
      await display(parser.finish())
      if reasoning is not None and reasoning.streaming:
        await reasoning.send()
      if activity is not None and activity.streaming:
        await activity.send()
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
