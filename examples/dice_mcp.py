"""Example MCP server: dice. Copy this file to start a real MCP server.

    python examples/dice_mcp.py            # serves http://127.0.0.1:8401/sse

Then declare it in harness.toml:

    [mcp.dice]
    url = "http://127.0.0.1:8401/sse"
    label = "Dice"
    description = "Roll dice for board games."
"""
import random
from typing import Annotated

from airanis_mcp import McpService, tool


class Dice(McpService):
    name = "dice"
    instructions = "Dice for board games. Results are random; never invent them."
    port = 8401

    def setup(self) -> None:
        self.rng = random.SystemRandom()

    @tool
    def roll(self, sides: Annotated[int, "Faces of each die"] = 6,
             count: Annotated[int, "How many dice"] = 1) -> str:
        """Roll dice and give each result and the total."""
        if not (2 <= sides <= 1000 and 1 <= count <= 50):
            return "Between 1 and 50 dice of 2 to 1000 faces."
        results = [self.rng.randint(1, sides) for _ in range(count)]
        return f"{results} (total {sum(results)})" if count > 1 else str(results[0])


if __name__ == "__main__":
    Dice().run()
