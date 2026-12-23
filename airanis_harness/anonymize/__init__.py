"""Anonymizer: what leaves for a third-party model carries tokens (PERSON_1, EMAIL_2…), never the person's data.

Three layers find what to hide, strongest first:
  1. fixed rules (rules.json: emails, phones, IBAN, card and social security numbers, addresses, coordinates…);
  2. names the person lists (always hidden: family, home town, school…), one per line, "kind: name" or just "name";
  3. a local model, for what only context reveals ("my son's coach, Marc"), on the text the first two already masked.
The table of correspondence (token ↔ original) lives for one request on this machine and is never sent.

rules.json, the prompt (texts: anonymize.detect) and corpus.jsonl are shared word for word with the Android app's
implementation (org.airanis.core.anonymize), so both behave alike; only the local model differs (bigger on the server).

Fail closed: when the local model cannot be asked or answers nonsense, nothing is sent (Blocked).
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any, Optional

from ..texts import T

logger = logging.getLogger("airanis.anonymize")

HERE = Path(__file__).parent
RULES_FILE = HERE / "rules.json"
CORPUS_FILE = HERE / "corpus.jsonl"
CHUNK = 3000                    # characters the local model reads at once
MODEL_KINDS = {"person": "PERSON", "place": "PLACE", "org": "ORG", "address": "ADDRESS", "date": "DATE", "id": "ID",
               "email": "EMAIL", "phone": "PHONE", "other": "OTHER"}
WORD = r"\w"


def prompt_template(lang: str) -> str:
    """The local model's prompt ($text), shared with the Android app: prompt.<lang>.txt, else prompt.en.txt."""
    f = HERE / f"prompt.{lang}.txt"
    return (f if f.is_file() else HERE / "prompt.en.txt").read_text(encoding="utf-8")


class Blocked(RuntimeError):
    """The text cannot be made safe to send: nothing leaves."""


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total, alt = total + d, not alt
    return total % 10 == 0


def _iban(text: str) -> bool:
    s = text.replace(" ", "")
    if len(s) < 15:
        return False
    s = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in s)) % 97 == 1
    except ValueError:
        return False


def check(name: str, text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    if not name:
        return True
    if name == "luhn":
        return len(digits) >= 9 and _luhn(digits)
    if name == "iban":
        return _iban(text)
    if name.startswith("digits>="):
        return len(digits) >= int(name.split(">=")[1])
    raise ValueError(f"unknown check {name!r}")


@dataclass
class Rules:
    kinds: list[str]
    rules: list[tuple[str, re.Pattern, str]]

    @classmethod
    def load(cls, path: Path | str = RULES_FILE) -> "Rules":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        rules = [(r["kind"], re.compile(r["pattern"], re.IGNORECASE if "i" in r.get("flags", "") else 0), r.get("check", ""))
                 for r in data["rules"]]
        return cls(list(data["kinds"]), rules)

    def find(self, text: str) -> list[tuple[str, str]]:
        """(string, kind) for each match, longest first where they overlap."""
        spans = []
        for order, (kind, pattern, chk) in enumerate(self.rules):
            for m in pattern.finditer(text):
                if m.group(0).strip() and check(chk, m.group(0)):
                    spans.append((m.start(), m.end(), order, kind))
        spans.sort(key=lambda s: (s[0], -(s[1] - s[0]), s[2]))
        out, end = [], -1
        for start, stop, _, kind in spans:
            if start >= end:
                out.append((text[start:stop].strip(), kind))
                end = stop
        return out


def load_names(path: str | Path | None) -> list[tuple[str, str]]:
    """The names file: "Hélène", "place: Saint-Malo", "org: École des Érables"; # comments."""
    if not path or not Path(path).is_file():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        kind, sep, name = line.partition(":")
        if sep and kind.strip().lower() in MODEL_KINDS and name.strip():
            out.append((name.strip(), MODEL_KINDS[kind.strip().lower()]))
        else:
            out.append((line, "PERSON"))
    return out


class Table:
    """Token ↔ original for one request. Tokens are KIND_n; the same string (any case) keeps its token."""

    def __init__(self, kinds: list[str]):
        self.kinds = kinds
        self.by_key: dict[str, str] = {}
        self.by_token: dict[str, str] = {}
        self.counts: Counter = Counter()
        self._pattern: Optional[re.Pattern] = None
        self.restore_re = re.compile(r"\[?\b(" + "|".join(kinds) + r")_(\d+)\b\]?")

    def add(self, original: str, kind: str) -> str:
        original = original.strip()
        key = original.casefold()
        if key in self.by_key:
            return self.by_key[key]
        self.counts[kind] += 1
        token = f"{kind}_{self.counts[kind]}"
        self.by_key[key], self.by_token[token] = token, original
        self._pattern = None
        return token

    def is_token(self, text: str) -> bool:
        return bool(self.restore_re.fullmatch(text.strip()))

    def mask(self, text: str) -> str:
        if not self.by_key or not text:
            return text
        if self._pattern is None:
            keys = sorted(self.by_token.values(), key=len, reverse=True)
            self._pattern = re.compile("|".join(
                (r"(?<!\w)" if re.match(WORD, k[0]) else "") + re.escape(k) + (r"(?!\w)" if re.match(WORD, k[-1]) else "")
                for k in keys), re.IGNORECASE)
        return self._pattern.sub(lambda m: self.by_key.get(m.group(0).casefold(), m.group(0)), text)

    def restore(self, text: str) -> str:
        if not self.by_token or not text:
            return text
        return self.restore_re.sub(lambda m: self.by_token.get(f"{m.group(1)}_{m.group(2)}", m.group(0)), text)

    def restore_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore(value)
        if isinstance(value, list):
            return [self.restore_value(v) for v in value]
        if isinstance(value, dict):
            return {k: self.restore_value(v) for k, v in value.items()}
        return value

    def summary(self) -> dict[str, int]:
        return dict(self.counts)


class StreamRestorer:
    """Puts the originals back in a streamed answer; holds back a tail that may be the start of a token."""

    def __init__(self, table: Table):
        self.table = table
        self.buf = ""
        self.tail = re.compile(r"\[?([A-Z]{1,8})(_\d*)?$")

    def feed(self, chunk: str) -> str:
        self.buf += chunk
        m = self.tail.search(self.buf)
        if m and any(k.startswith(m.group(1)) for k in self.table.kinds) and (m.group(2) is None or m.group(1) in self.table.kinds):
            out, self.buf = self.buf[:m.start()], self.buf[m.start():]
        else:
            out, self.buf = self.buf, ""
        return self.table.restore(out)

    def flush(self) -> str:
        out, self.buf = self.buf, ""
        return self.table.restore(out)


def _chunks(text: str, size: int = CHUNK) -> list[str]:
    if len(text) <= size:
        return [text]
    pieces = []
    for part in re.split(r"(\n\s*\n)", text):
        while len(part) > size:             # a long paragraph: cut at a space, so no name is cut in two
            cut = part.rfind(" ", size // 2, size)
            cut = cut if cut > 0 else size
            pieces.append(part[:cut])
            part = part[cut:]
        pieces.append(part)
    out, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) > size:
            out.append(cur)
            cur = ""
        cur += p
    if cur:
        out.append(cur)
    return [c for c in out if c.strip()]


def parse_items(answer: str) -> list[tuple[str, str]]:
    """The local model's JSON: {"items": [{"text", "kind"}]}. Raises ValueError when it is not that."""
    m = re.search(r"\{.*\}", answer, re.DOTALL)
    if not m:
        if re.search(r"\[\s*\]", answer):
            return []
        raise ValueError("no JSON object")
    data = json.loads(m.group(0))
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("no items list")
    out = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            out.append((item["text"].strip(), MODEL_KINDS.get(str(item.get("kind", "")).lower(), "OTHER")))
        elif isinstance(item, str):
            out.append((item.strip(), "OTHER"))
    return out


class Anonymizer:
    """Finds what to hide and masks it. `llm` is a local Provider (never a remote one: it reads the clear text)."""

    def __init__(self, llm=None, model: str = "", names: list[tuple[str, str]] | None = None, rules: Rules | None = None,
                 passes: int = 2, fail_closed: bool = True, cache_size: int = 2000):
        if llm is not None and not getattr(llm, "local", True):
            raise ValueError("the anonymizer's model must be local: it reads the text in clear")
        self.llm = llm
        self.model = model
        self.names = names or []
        self.rules = rules or Rules.load()
        self.passes = max(1, passes)
        self.fail_closed = fail_closed
        self.cache: OrderedDict[str, list[tuple[str, str]]] = OrderedDict()
        self.cache_size = cache_size

    def table(self) -> Table:
        return Table(self.rules.kinds)

    async def _ask(self, text: str) -> list[tuple[str, str]]:
        prompt = Template(T.get("anonymize.detect") or prompt_template(T.lang)).safe_substitute(text=text)
        answer = ""
        async for event in self.llm.stream([{"role": "user", "content": prompt}], None, model=self.model or None,
                                           temperature=0, max_tokens=800):
            if event["type"] == "content":
                answer += event["text"]
        return parse_items(answer)

    async def _model_finds(self, masked: str, table: Table) -> list[tuple[str, str]]:
        found = []
        for chunk in _chunks(masked):
            try:
                items = await self._ask(chunk)
            except Exception as exc:
                if self.fail_closed:
                    raise Blocked(f"local model: {type(exc).__name__}: {exc}") from exc
                logger.warning("anonymizer model failed (%s): rules and names only", type(exc).__name__)
                return found
            for text, kind in items:
                # Only what is really in the text, not yet masked, and long enough to mean something.
                if len(text) < 2 or table.is_token(text) or text.casefold() not in chunk.casefold():
                    continue
                if re.fullmatch(r"[\W\d_]*", text) and kind not in ("ID", "PHONE", "DATE"):
                    continue
                found.append((text, kind))
        return found

    async def detect(self, text: str, table: Table) -> None:
        """Registers in `table` everything to hide in `text` (cached by text)."""
        if not text or not text.strip():
            return
        hit = self.cache.get(text)
        if hit is None:
            local = Table(self.rules.kinds)
            hit = []
            for original, kind in [*self.rules.find(text), *self._names_in(text)]:
                local.add(original, kind)
                hit.append((original, kind))
            if self.llm is not None:
                for _ in range(self.passes):
                    new = [(o, k) for o, k in await self._model_finds(local.mask(text), local)
                           if o.casefold() not in local.by_key]
                    if not new:
                        break
                    for original, kind in new:
                        local.add(original, kind)
                        hit.append((original, kind))
            self.cache[text] = hit
            while len(self.cache) > self.cache_size:
                self.cache.popitem(last=False)
        else:
            self.cache.move_to_end(text)
        for original, kind in hit:
            table.add(original, kind)

    def _names_in(self, text: str) -> list[tuple[str, str]]:
        folded = text.casefold()
        out = []
        for name, kind in self.names:
            if name.casefold() in folded and re.search(
                    (r"(?<!\w)" if re.match(WORD, name[0]) else "") + re.escape(name) + (r"(?!\w)" if re.match(WORD, name[-1]) else ""),
                    text, re.IGNORECASE):
                out.append((name, kind))
        return out

    async def text(self, text: str, table: Table | None = None) -> tuple[str, Table]:
        table = table or self.table()
        await self.detect(text, table)
        return table.mask(text), table

    async def messages(self, messages: list[dict], table: Table, images: str = "drop") -> list[dict]:
        """The conversation as it may leave: every text and tool argument masked, images withheld (or Blocked)."""
        texts: list[str] = []

        def strings(value):
            if isinstance(value, str):
                texts.append(value)
            elif isinstance(value, list):
                for v in value:
                    strings(v)
            elif isinstance(value, dict):
                for v in value.values():
                    strings(v)
        for m in messages:
            if isinstance(m.get("content"), str):
                texts.append(m["content"])
            for call in m.get("tool_calls") or []:
                strings((call.get("function") or {}).get("arguments"))
        for t in texts:                 # everything first, so a name found late is masked everywhere
            await self.detect(t, table)

        def masked(value):
            if isinstance(value, str):
                return table.mask(value)
            if isinstance(value, list):
                return [masked(v) for v in value]
            if isinstance(value, dict):
                return {k: masked(v) for k, v in value.items()}
            return value
        out = []
        for m in messages:
            m = dict(m)
            if isinstance(m.get("content"), str):
                m["content"] = table.mask(m["content"])
            if m.get("tool_calls"):
                m["tool_calls"] = [{**c, "function": {**(c.get("function") or {}),
                                                      "arguments": masked((c.get("function") or {}).get("arguments"))}}
                                   for c in m["tool_calls"]]
            if m.get("images"):
                if images != "drop":
                    raise Blocked("images cannot be anonymized")
                m.pop("images")
                m["content"] = (m.get("content") or "") + "\n\n" + T("anonymize.image_withheld")
            out.append(m)
        return out


def corpus(path: Path | str = CORPUS_FILE) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
