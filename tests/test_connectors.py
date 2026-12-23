import asyncio
import base64
import json

from airanis_harness.builtin import connectors as conn
from airanis_harness.builtin import printer
from airanis_harness.extensions import Context


class Store:
    def __init__(self):
        self.docs, self.files = {}, {}

    async def list(self, kind, owner):
        return [d for (k, o, _), d in self.docs.items() if k == kind and o == owner]

    async def save(self, kind, entity_id, data, owner):
        self.docs[(kind, owner, entity_id)] = data

    async def delete(self, kind, entity_id, owner):
        self.docs.pop((kind, owner, entity_id), None)

    async def attach(self, owner, attachment_id, data, filename, content_type):
        self.files[attachment_id] = (owner, data, filename)


class Fake(conn.Connector):
    id, label, accepts = "pedal", "Pedal", ("text",)

    def __init__(self):
        self.got = []

    async def send(self, ctx, item):
        self.got.append(item)
        return "ok"


def make():
    ext, store = conn.Connectors(), Store()
    ext.store, ext.server = store, {}
    now = conn._ms()
    store.docs[("device", "alice", "tab")] = {"id": "tab", "name": "Tablette salon", "seenAt": now, "screen": True,
                                              "connectors": [{"id": "looper", "label": "Looper", "accepts": ["text"]}]}
    store.docs[("device", "alice", "old")] = {"id": "old", "name": "Old phone", "seenAt": now - 400 * 86_400_000}
    return ext, store


def test_targets_and_delivery_to_a_device():
    ext, store = make()
    fake = Fake()
    ext.server = {"pedal": fake}
    alice = Context(user_id="alice", anonymous=False, images=[base64.b64encode(b"jpg").decode()])
    targets = {t["target"] for t in json.loads(asyncio.run(ext.connectors_list(alice)))}
    assert targets == {"pedal", "device:tab", "device:tab/looper"}                  # old device left out
    assert "Tablette" in asyncio.run(ext.send_to(alice, "tablette salon", text="Dinner!", action="show", attach=True))
    d = next(v for (k, _, _), v in store.docs.items() if k == "delivery")
    assert d["to"] == "tab" and d["action"] == "show" and d["files"][0]["attachment"] in store.files
    asyncio.run(ext.send_to(alice, "Looper (Tablette salon)", text="C major"))
    assert any(v.get("connector") == "looper" for (k, _, _), v in store.docs.items() if k == "delivery")
    assert asyncio.run(ext.send_to(alice, "pedal", text="go")) == "ok" and fake.got[0].text == "go"
    assert "connectors_list" in asyncio.run(ext.send_to(alice, "moon", text="x"))
    assert json.loads(asyncio.run(ext.connectors_list(Context(user_id="bob", anonymous=False)))) == [
        {"target": "pedal", "label": "Pedal", "accepts": ["text"], "where": "server"}]


def test_ipp_round_trip_and_pages():
    body = printer.request(printer.OP_GET_ATTRIBUTES, "ipp://p/ipp/print",
                           [printer.attr(printer.T_KEYWORD, "requested-attributes", "document-format-supported")])
    status, attrs = printer.response(body)
    assert attrs["printer-uri"] == ["ipp://p/ipp/print"] and attrs["requested-attributes"] == ["document-format-supported"]
    assert printer.http_url("ipp://10.0.0.5/ipp/print") == "http://10.0.0.5:631/ipp/print"
    pages = printer._text_pages("List", "milk\n" * 400)
    assert len(pages) >= 2 and pages[0][:2] == b"\xff\xd8"
