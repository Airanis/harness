"""Measures the anonymizer on the shared corpus with a real local model.

    python -m airanis_harness.anonymize.eval --url http://127.0.0.1:11434 --model qwen3:8b [--lang fr] [--passes 2]

For each sentence: the strings to hide must be gone, the strings to keep must stay. Prints what failed, then
recall (hidden / to hide) and kept (kept / to keep) by layer, and the time. Nothing is sent anywhere but the model.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import time

from ..llm import OllamaProvider
from ..texts import T
from . import CORPUS_FILE, HERE, Anonymizer, corpus, load_names


def score(entry: dict, masked: str) -> tuple[list[str], list[str]]:
    """(strings to hide still there, strings to keep that are gone)."""
    leaked = [h for h in entry["hide"] if re.search(r"(?<!\w)" + re.escape(h) + r"(?!\w)", masked, re.IGNORECASE)]
    lost = [k for k in entry["keep"] if k not in masked]
    return leaked, lost


async def run(args) -> int:
    T.configure(args.lang)
    llm = OllamaProvider(args.url, args.model) if args.model else None
    anonymizer = Anonymizer(llm, args.model, load_names(HERE / "corpus-names.txt"), passes=args.passes)
    totals: dict[str, list[int]] = {}
    started = time.monotonic()
    for entry in corpus(args.corpus):
        if args.layer and entry["layer"] != args.layer:
            continue
        t0 = time.monotonic()
        masked, _ = await anonymizer.text(entry["text"])
        leaked, lost = score(entry, masked)
        t = totals.setdefault(entry["layer"], [0, 0, 0, 0])
        t[0] += len(entry["hide"]) - len(leaked); t[1] += len(entry["hide"])
        t[2] += len(entry["keep"]) - len(lost); t[3] += len(entry["keep"])
        flag = "ok " if not (leaked or lost) else "BAD"
        print(f"{flag} {entry['id']} {time.monotonic() - t0:5.1f}s  {masked}")
        if leaked:
            print(f"      leaked: {leaked}")
        if lost:
            print(f"      over-masked: {lost}")
    print()
    for layer, (h, nh, k, nk) in totals.items():
        print(f"{layer:6} hidden {h}/{nh} ({100 * h / max(nh, 1):.0f} %)   kept {k}/{nk} ({100 * k / max(nk, 1):.0f} %)")
    print(f"{time.monotonic() - started:.0f} s")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:11434", help="Ollama")
    p.add_argument("--model", default="", help="local model; empty = rules and names only")
    p.add_argument("--lang", default="fr")
    p.add_argument("--passes", type=int, default=2)
    p.add_argument("--layer", default="", help="rules, names or model")
    p.add_argument("--corpus", default=str(CORPUS_FILE))
    raise SystemExit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
