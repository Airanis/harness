"""Long conversations: past a size, the oldest messages are summarised once by the model and the summary replaces
them; the latest stay word for word. Done here, so every client has it.

The cut moves by steps of STEP messages, so a summary is reused for several turns before the next one is written.
Summaries are kept in memory only (a restart writes them again when needed).

[chat]
compress_at = 9000        # estimated tokens of the conversation before compressing (0: never); default 60 % of num_ctx
keep_recent = 8           # messages always kept word for word
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict

from .texts import T

logger = logging.getLogger("airanis.compress")
STEP = 10
CHARS_PER_TOKEN = 3.5
IMAGE_TOKENS = 800
MAX_QUOTE = 3968          # characters of one message given to the summary


def tokens(messages: list[dict]) -> int:
    chars = sum(len(str(m.get("content") or "")) for m in messages)
    return int(chars / CHARS_PER_TOKEN) + IMAGE_TOKENS * sum(len(m.get("images") or []) for m in messages)


class Compressor:
    def __init__(self, llm, compress_at: int, keep_recent: int = 8, model: str = ""):
        self.llm, self.limit, self.keep, self.model = llm, compress_at, max(2, keep_recent), model
        self.cache: OrderedDict[str, str] = OrderedDict()

    def cut(self, messages: list[dict]) -> int:
        """How many of the first messages to summarise (0: none)."""
        if self.limit <= 0 or len(messages) <= self.keep or tokens(messages) <= self.limit:
            return 0
        n = (len(messages) - self.keep) // STEP * STEP or len(messages) - self.keep
        return n if n > 0 else 0

    async def summary(self, head: list[dict]) -> str:
        key = hashlib.sha256(json.dumps(head, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        lines = []
        for m in head:
            text = str(m.get("content") or "").strip()
            if m.get("role") in ("user", "assistant") and text:
                who = T("compress.user") if m["role"] == "user" else T("compress.assistant")
                lines.append(f"{who}: {text[:MAX_QUOTE]}" + (" […]" if len(text) > MAX_QUOTE else ""))
        out = ""
        async for event in self.llm.stream([{"role": "system", "content": T("compress.system")},
                                            {"role": "user", "content": T("compress.prompt", transcript="\n\n".join(lines))}],
                                           None, model=self.model or None, think=False):
            if event["type"] == "content":
                out += event["text"]
        out = out.strip()
        if out:
            self.cache[key] = out
            while len(self.cache) > 200:
                self.cache.popitem(last=False)
        return out

    def needs_work(self, messages: list[dict]) -> bool:
        n = self.cut(messages)
        if not n:
            return False
        key = hashlib.sha256(json.dumps(messages[:n], ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        return key not in self.cache

    async def apply(self, messages: list[dict]) -> list[dict]:
        """The conversation to send: a summary of the oldest messages, then the latest ones. System messages the
        client sent first stay first; on any failure the conversation goes as it is."""
        lead = [m for m in messages[:1] if m.get("role") == "system"]
        rest = messages[len(lead):]
        n = self.cut(rest)
        if not n:
            return messages
        try:
            text = await self.summary(rest[:n])
        except Exception as exc:
            logger.warning("compression failed: %s", type(exc).__name__)
            return messages
        if not text:
            return messages
        logger.info("compressed %d of %d messages", n, len(rest))
        return lead + [{"role": "system", "content": T("compress.context", summary=text)}] + rest[n:]
