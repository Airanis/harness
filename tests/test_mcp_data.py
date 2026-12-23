import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from airanis_harness.config import McpGroupConfig
from airanis_harness.extensions import Context, Registry
from airanis_harness.mcp_data import Grants, memory_name, router
from airanis_harness.tools import McpGroup, ToolBox, device_request


class Store:
    def __init__(self):
        self.docs = {}

    async def list(self, kind, owner):
        return [d for (k, o, _), d in self.docs.items() if k == kind and o == owner]

    async def save(self, kind, entity_id, data, owner):
        self.docs[(kind, owner, entity_id)] = data

    async def delete(self, kind, entity_id, owner):
        self.docs.pop((kind, owner, entity_id), None)


def setup(tmp_path):
    grants, store = Grants(str(tmp_path / "k"), "http://h"), Store()
    app = FastAPI()
    app.include_router(router(grants, store, "", {"shopping"}))
    return grants, store, TestClient(app)


def test_documents_are_kept_under_the_server_and_the_person(tmp_path):
    grants, store, c = setup(tmp_path)
    alice = {"Authorization": "Bearer " + grants.issue("shopping", "alice", "user", ["family"])}
    assert c.put("/mcp-data/entities/list/main", headers=alice, json={"items": ["milk"]}).status_code == 200
    assert c.put("/mcp-data/entities/list/main?group=family", headers=alice, json={"items": ["bread"]}).status_code == 200
    assert ("mcp.shopping.list", "alice", "main") in store.docs
    assert ("mcp.shopping.list", "space:group.family", "main") in store.docs
    assert c.get("/mcp-data/entities/list", headers=alice).json()["items"][0]["items"] == ["milk"]
    bob = {"Authorization": "Bearer " + grants.issue("shopping", "bob", "user", [])}
    assert c.get("/mcp-data/entities/list", headers=bob).json()["items"] == []                    # not alice's
    assert c.get("/mcp-data/entities/list?group=family", headers=bob).status_code == 403          # not a member
    other = {"Authorization": "Bearer " + grants.issue("weather", "alice", "user", [])}
    assert c.get("/mcp-data/entities/list", headers=other).status_code == 403                     # not allowed
    forged = grants.issue("shopping", "alice", "user", []).replace(".", "x.", 1)
    assert c.get("/mcp-data/entities/list", headers={"Authorization": "Bearer " + forged}).status_code == 401
    assert c.get("/mcp-data/entities/Other.kind", headers=alice).status_code == 400                # no other prefix
    assert c.get("/mcp-data/whoami", headers=alice).json()["groups"] == ["family"]


def test_memory_names_never_meet():
    assert memory_name("shopping", "alice") != memory_name("shopping", "bob") != memory_name("notes", "alice")
    assert memory_name("shopping", "alice").startswith("m") and memory_name("shopping", "", "family").startswith("n")


def test_only_servers_with_data_get_a_grant(tmp_path):
    box = ToolBox({"shopping": McpGroup(McpGroupConfig("shopping", "http://x/sse", data=True)),
                   "web": McpGroup(McpGroupConfig("web", "http://y/sse"))}, Registry())
    box.grants = Grants(str(tmp_path / "k"))
    who = Context(user_id="alice", anonymous=False, groups=("family",))
    assert box.grant("shopping", who).count(".") == 1
    assert box.grant("web", who) == "" and box.grant("shopping", Context()) == ""


def test_device_request():
    text, ask = device_request(json.dumps({"airanis_ask": {"kind": "barcode", "prompt": "the product"}, "text": "ok"}))
    assert ask == {"kind": "barcode", "prompt": "the product"} and text.startswith("ok") and "scanner" in text
    assert device_request("plain answer") == ("plain answer", None)
    assert device_request(json.dumps({"airanis_ask": {"kind": "rocket"}}))[1] is None
