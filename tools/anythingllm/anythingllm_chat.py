"""Anonymous Chainlit frontend for an existing AnythingLLM workspace."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import logging
import os
import re
from urllib.parse import quote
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
