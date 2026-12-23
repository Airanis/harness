"""Answers that survive a lost connection. A phone changing networks cut the stream: the answer, and what the tools
did meanwhile, was lost to the person even though the harness went on. With a "turn" id in the /chat request, the
answer runs on its own (a disconnection no longer stops it) and its events are kept for an hour; the client asks
GET /chat/turns/{id} after reconnecting: {"done", "text", "creations", "widgets", "sources", "error"}.
Kept in memory only, for the person who asked.
"""
from __future__ import annotations

import asyncio
import time

TTL = 3600


class Turns:
    def __init__(self):
        self.items: dict[str, dict] = {}

    def prune(self) -> None:
        now = time.time()
        for key in [k for k, v in self.items.items() if now - v["at"] > TTL]:
            self.items.pop(key, None)

    def start(self, turn: str, user: str, events) -> asyncio.Queue:
        """Runs the answer in a task of its own; returns the queue the stream reads (None ends it)."""
        self.prune()
        state = self.items[turn] = {"user": user, "at": time.time(), "done": False, "text": "", "creations": [],
                                    "widgets": [], "sources": [], "error": ""}
        queue: asyncio.Queue = asyncio.Queue()

        async def run():
            try:
                async for event in events:
                    if "message" in event:
                        state["text"] += event["message"].get("content") or ""
                    if "creation" in event:
                        state["creations"].append(event["creation"])
                    if "widget" in event:
                        state["widgets"].append(event["widget"])
                    if "sources" in event:
                        state["sources"] = event["sources"]
                    if event.get("done"):
                        state["error"] = event.get("error", "")
                    queue.put_nowait(event)
            except Exception as exc:
                state["error"] = f"internal error ({type(exc).__name__})"
                queue.put_nowait({"done": True, "error": "internal error, see the harness logs"})
                raise
            finally:
                state["done"] = True
                state["at"] = time.time()
                queue.put_nowait(None)
        asyncio.get_running_loop().create_task(run())
        return queue

    def get(self, turn: str, user: str) -> dict | None:
        state = self.items.get(turn)
        if state is None or state["user"] != user:
            return None
        return {k: v for k, v in state.items() if k not in ("user", "at")}
