"""POST /tool_call: files chosen on the device reach the tool's hidden parameters."""
import dataclasses

from airanis_harness.extensions import Context
from airanis_harness.tools import FILLED, FILES, IMAGES


def test_files_given_to_a_call_fill_files_and_images():
    ctx = Context(user_id="u", profile="admin")
    sent = [{"name": "card.png", "type": "image/png", "data": "QUJD"}, {"name": "c.json", "type": "application/json", "data": "e30="}]
    ctx = dataclasses.replace(ctx, files=sent, images=[f["data"] for f in sent if f["type"].startswith("image/")])
    assert FILLED[FILES](ctx) == sent
    assert FILLED[IMAGES](ctx) == ["QUJD"]
