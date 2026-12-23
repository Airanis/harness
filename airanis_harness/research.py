"""Deep research: a pipeline led by the harness rather than left to the model with tools. It plans search queries,
searches, asks for follow-up queries on missing angles, lets the model pick the pages worth reading, reads them, then
streams a report with numbered, linked sources like a normal answer.

A /chat request with "research": true runs it. Events: {"status": "research", "text": …} while it works, then the
usual {"message": {"content": …}}, then {"sources": [{n, title, url}]}.

[research]
group = "web"              # MCP group that searches and reads (Airanis web server: search_web, read_page)
search_tool = "search_web"
read_tool = "read_page"
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date
from typing import AsyncIterator

from .texts import T

MAX_PLAN, MAX_FOLLOWUP, PER_QUERY, MAX_PAGES = 5, 3, 6, 8
PAGE_CHARS, SNIPPETS_CHARS = 2800, 9000
_STOP = set("a au aux avec ce ces dans de des du en et for in la le les of on ou par pour sur the to un une vs and"
            .split())
_URL = re.compile(r"https?://\S+")


def parse_results(text: str) -> list[dict]:
    """Results of a search tool, whatever its layout: a numbered line with a title, then the address, then an extract
    (Airanis web server: "1. Title\\n   https://…\\n   extract"; also "**Title**")."""
    out, current = [], None
    for line in text.splitlines():
        stripped = line.strip()
        head = re.match(r"^(\d+)\.\s+(.*)$", stripped)
        if head:
            current = {"title": head.group(2).strip("* "), "url": "", "snippet": ""}
            out.append(current)
            found = _URL.search(head.group(2))
            if found:
                current["url"] = found.group(0)
        elif current is not None and stripped:
            if not current["url"] and _URL.fullmatch(stripped):
                current["url"] = stripped
            elif not stripped.startswith("!["):
                current["snippet"] = (current["snippet"] + " " + stripped).strip()
    return [r for r in out if re.match(r"^https?://[^/\s]+\.[^/\s]+", r["url"])]


def _terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w']{3,}", text.lower()) if w not in _STOP}


def relevant(result: dict, query: str) -> bool:
    """No home pages, and at least some words of the query in the title or extract."""
    path = re.sub(r"^https?://[^/]+", "", result["url"]).strip("/")
    if not path or path.startswith("?"):
        return False
    terms = _terms(query)
    return not terms or len(terms & _terms(result["title"] + " " + result["snippet"])) >= min(2, len(terms))


def json_list(text: str, key: str) -> list:
    """A list from the model's answer: {"key": [...]} or a bare [...]; [] when there is none."""
    for start, end in (("{", "}"), ("[", "]")):
        i, j = text.find(start), text.rfind(end)
        if 0 <= i < j:
            try:
                data = json.loads(text[i:j + 1])
            except ValueError:
                continue
            items = data.get(key) if isinstance(data, dict) else data
            if isinstance(items, list):
                return items
    return []


class Research:
    def __init__(self, llm, toolbox, settings: dict | None = None):
        settings = settings or {}
        self.llm, self.toolbox = llm, toolbox
        self.group = settings.get("group", "web")
        self.search_tool = settings.get("search_tool", "search_web")
        self.read_tool = settings.get("read_tool", "read_page")

    def available(self, ctx) -> bool:
        return self.group in self.toolbox.groups(ctx)

    async def ask(self, prompt: str, model: str | None) -> str:
        out = ""
        async for event in self.llm.stream([{"role": "user", "content": prompt}], None, model=model, think=False):
            if event["type"] == "content":
                out += event["text"]
        return out

    async def queries(self, prompt: str, limit: int, model) -> list[str]:
        try:
            found = json_list(await self.ask(prompt, model), "queries")
        except Exception:
            return []
        seen, out = set(), []
        for q in found:
            q = re.sub(r"\s+", " ", str(q)).strip()
            if q and q.lower() not in seen:
                seen.add(q.lower())
                out.append(q)
        return out[:limit]

    async def tool(self, ctx, name: str, args: dict) -> str:
        _, _, text = await self.toolbox.call(f"{self.group}__{name}", args, ctx, {self.group})
        return text

    async def run(self, messages: list[dict], ctx, model: str | None = None) -> AsyncIterator[dict]:
        question = next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"), "").strip()
        recent = [m for m in messages if m.get("role") in ("user", "assistant") and m.get("content")][-6:]
        context = "\n\n".join(f"{m['role'].upper()}: {str(m['content'])[:1500]}" for m in recent)
        today = date.today().isoformat()
        status = lambda key, **v: {"status": "research", "text": T(f"research.{key}", **v)}
        yield status("planning")
        plan = await self.queries(T("research.plan", today=today, context=context, n=MAX_PLAN), MAX_PLAN, model) \
            or [question[:200]]
        results: dict[str, dict] = {}

        async def search(queries: list[str], offset: int, total: int):
            for i, q in enumerate(queries, 1):
                yield status("searching", i=offset + i, total=total, query=q)
                try:
                    found = parse_results(await self.tool(ctx, self.search_tool, {"query": q, "num_results": PER_QUERY}))
                except Exception:
                    found = []
                for rank, r in enumerate(r for r in found if relevant(r, q)):
                    results.setdefault(r["url"], {**r, "rank": rank})

        async for e in search(plan, 0, len(plan)):
            yield e
        if results:
            yield status("analysing")
            snippets = "\n".join(f"- {r['title']}: {r['snippet']}" for r in results.values())[:SNIPPETS_CHARS]
            more = await self.queries(T("research.followup", question=question, done=json.dumps(plan, ensure_ascii=False),
                                        snippets=snippets, n=MAX_FOLLOWUP), MAX_FOLLOWUP, model)
            more = [q for q in more if q.lower() not in {p.lower() for p in plan}]
            async for e in search(more, len(plan), len(plan) + len(more)):
                yield e
        if not results:
            yield {"message": {"content": T("research.nothing")}, "done": False}
            return
        candidates = sorted(results.values(), key=lambda r: r["rank"])[:30]
        yield status("choosing", n=len(candidates))
        listing = "\n".join(f"{i}. {r['title']} — {r['url']}\n   {r['snippet'][:220]}" for i, r in enumerate(candidates))
        try:
            picked = [i for i in json_list(await self.ask(T("research.pick", question=question, listing=listing, n=MAX_PAGES),
                                                          model), "sources")
                      if isinstance(i, int) and 0 <= i < len(candidates)]
        except Exception:
            picked = []
        chosen = [candidates[i] for i in dict.fromkeys(picked)][:MAX_PAGES] or candidates[:MAX_PAGES]
        yield status("reading", n=len(chosen))
        gate = asyncio.Semaphore(4)

        async def read(source: dict) -> str:
            async with gate:
                try:
                    text = await asyncio.wait_for(self.tool(ctx, self.read_tool, {"url": source["url"], "max_chars": 8000}), 30)
                except Exception:
                    text = ""
            text = re.sub(r"\s+", " ", text).strip()
            return text if len(text) > 200 and not text.startswith("Cannot read") else source["snippet"]

        pages = await asyncio.gather(*(read(s) for s in chosen))
        sources = "\n\n".join(f"[{n}] {s['title']} — {s['url']}\n{page[:PAGE_CHARS]}"
                              for n, (s, page) in enumerate(zip(chosen, pages), 1))
        yield status("writing")
        async for event in self.llm.stream(
                [{"role": "system", "content": T("research.report_system", today=today)},
                 {"role": "user", "content": T("research.report", context=context, question=question, sources=sources)}],
                None, model=model, think=False, max_tokens=4096):
            if event["type"] == "content":
                yield {"message": {"content": event["text"]}, "done": False}
        yield {"sources": [{"n": n, "title": s["title"], "url": s["url"]} for n, s in enumerate(chosen, 1)]}
