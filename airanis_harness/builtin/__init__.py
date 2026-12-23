"""Extensions shipped with the harness, enabled by their module name in harness.toml:

    [extensions]
    enabled = ["airanis_harness.builtin.tasks", "airanis_harness.builtin.calendar"]

They keep their data in the account's documents (see airanis_harness.entities): set `[store] url`.
Their texts live in builtin/texts/<lang>.toml, which [texts] dirs can override like any other text.
"""
from pathlib import Path

from ..texts import T

T.add(Path(__file__).parent / "texts")
