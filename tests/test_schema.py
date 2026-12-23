from typing import Annotated, Literal, Optional

from airanis_harness.schema import function_schema


def test_schema_from_hints():
    def search(self, ctx, query: Annotated[str, "Words"], limit: int = 5, mode: Literal["a", "b"] = "a",
               tags: Optional[list[str]] = None) -> str:
        """Search things.

        Longer explanation not sent to the model."""
    s = function_schema(search)
    assert s["name"] == "search" and s["description"] == "Search things."
    props = s["parameters"]["properties"]
    assert set(props) == {"query", "limit", "mode", "tags"}     # self and ctx are hidden
    assert props["query"] == {"type": "string", "description": "Words"}
    assert props["limit"] == {"type": "integer", "default": 5}
    assert props["mode"]["enum"] == ["a", "b"]
    assert props["tags"] == {"type": "array", "items": {"type": "string"}}
    assert s["parameters"]["required"] == ["query"]
