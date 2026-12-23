import asyncio

from test_mcp import free_port, serve

from airanis_harness.config import McpGroupConfig
from airanis_harness.extensions import Context, Registry
from airanis_harness.jobs import Jobs
from airanis_harness.tools import McpGroup, ToolBox
from airanis_mcp import McpService, tool


class Slow(McpService):
    name = "slow"

    @tool
    async def render(self, steps: int = 3) -> str:
        """Long work."""
        async def work(report):
            for i in range(steps):
                await asyncio.sleep(0.05)
                report((i + 1) / steps, f"step {i + 1}")
            return "video.mp4"
        return self.start_job("Video", work, "Started.")

    @tool
    def quick(self) -> str:
        """Short work."""
        return "done at once"


def test_tool_calls_and_long_jobs_are_followed(tmp_path):
    port = free_port()
    server = serve(Slow(port=port))
    try:
        jobs = Jobs(str(tmp_path / "jobs.json"), follow_seconds=0.05)
        box = ToolBox({"slow": McpGroup(McpGroupConfig(name="slow", url=f"http://127.0.0.1:{port}/sse"))},
                      Registry(), jobs=jobs)
        alice = Context(user_id="alice", anonymous=False, conversation="c1")

        async def scenario():
            assert [s["name"] for s in await box.schemas(["slow"])] == ["slow__quick", "slow__render"] or \
                sorted(s["name"] for s in await box.schemas(["slow"])) == ["slow__quick", "slow__render"]
            _, _, quick = await box.call("slow__quick", {}, alice, {"slow"})
            _, _, text = await box.call("slow__render", {}, alice, {"slow"})
            assert quick == "done at once" and text == "Started." and "AIRANIS_JOB" not in text
            running = [j for j in jobs.of("alice") if j["status"] == "running"]
            assert len(running) == 1 and running[0]["label"] == "Video" and running[0]["conversation"] == "c1"
            for _ in range(100):
                await asyncio.sleep(0.05)
                if not [j for j in jobs.of("alice") if j["status"] == "running"]:
                    break
            await box.call("slow__quick", {}, Context(anonymous=True), {"slow"})   # anonymous: not recorded
        asyncio.run(scenario())
        items = jobs.of("alice")
        assert {j["status"] for j in items} == {"done"} and len(items) == 2
        video = next(j for j in items if j["label"] == "Video")
        assert video["result"] == "video.mp4" and video["progress"] == 1.0
        assert jobs.of("bob") == []
        assert Jobs(str(tmp_path / "jobs.json")).of("alice")[0]["status"] == "done"   # kept across a restart
        assert jobs.clear("alice") == 2 and jobs.of("alice") == []
    finally:
        server.should_exit = True


def test_interrupted_jobs_are_failed_on_restart(tmp_path):
    jobs = Jobs(str(tmp_path / "j.json"))
    jobs.start("alice", "g", "t")
    jobs.save()
    assert Jobs(str(tmp_path / "j.json")).of("alice")[0]["status"] == "failed"


def test_results_meta_clear_by_status_and_admin_view(tmp_path):
    from airanis_harness.jobs import Jobs
    jobs = Jobs(str(tmp_path / "j.json"), results_pattern=r"/gen/[\w.-]+")
    a = jobs.start("u1", "img", "make", meta={"temporary": True})
    jobs.finish(a, True, "Done: /gen/a.png and /gen/a.png, /gen/b.mp4")
    b = jobs.start("u1", "img", "make")
    jobs.finish(b, False, "Error")
    c = jobs.start("u2", "img", "make")
    mine = {j["id"]: j for j in jobs.of("u1")}
    assert mine[a]["results"] == ["/gen/a.png", "/gen/b.mp4"] and mine[a]["meta"] == {"temporary": True}
    assert "user" not in mine[a] and len(jobs.of(None)) == 3 and jobs.of(None, with_user=True)[0]["user"]
    assert jobs.clear("u1", status="failed") == 1 and [j["id"] for j in jobs.of("u1")] == [a]
    assert "failed" in jobs.cleared_at("u1")
    again = Jobs(str(tmp_path / "j.json"))           # saved with its clear times, running c survives as failed
    assert "failed" in again.cleared_at("u1") and again.items[c]["status"] == "failed"


def test_follow_tolerates_unknown_and_reads_hours(tmp_path):
    import asyncio
    from airanis_harness.jobs import Jobs

    async def run():
        jobs = Jobs("", follow_seconds=0)
        answers = iter(['{"status":"unknown"}', '{"status":"running","progress":0.5}', '{"status":"unknown"}',
                        '{"status":"done","result":"ok"}'])

        async def status(group, tool, args):
            assert tool == "job_status" and args == {"job": "s1"}
            return next(answers)
        jobs.status_caller = status
        j = jobs.start("u", "g", "t")
        text = jobs.after_tool(j, "g", 'Started.\n[AIRANIS_JOB]{"id": "s1", "title": "Swap", "hours": 30}', False)
        assert text == "Started." and jobs.items[j]["followMs"] == 30 * 3600_000 and jobs.items[j]["label"] == "Swap"
        for _ in range(50):
            await asyncio.sleep(0)
            if jobs.items[j]["status"] != "running":
                break
        assert jobs.items[j]["status"] == "done" and jobs.items[j]["result"] == "ok"
    asyncio.run(run())


def test_files_of_a_long_job_become_creations():
    import asyncio
    import base64
    import json as _json

    from airanis_harness import creations
    from airanis_harness.extensions import Context

    class Store:
        def __init__(self):
            self.files, self.docs = {}, {}

        async def attach(self, owner, ident, data, name, kind):
            self.files[ident] = (owner, data)

        async def save(self, kind, ident, data, owner):
            self.docs[ident] = (owner, data)

    async def run():
        store = Store()
        jobs = Jobs("", follow_seconds=0)

        async def keep(job, result):
            text, made = await creations.extract(result, store, Context(user_id=job["user"], anonymous=False,
                                                                        conversation=job["conversation"]), job["group"])
            job["creations"] = [d["id"] for d in made]
            return text
        jobs.on_result = keep
        mark = "[AIRANIS_FILE]" + _json.dumps({"name": "v.mp3", "type": "audio/mpeg", "data": base64.b64encode(b"ID3").decode()})

        async def status(group, tool, args):
            return _json.dumps({"status": "done", "result": "Voice:\n" + mark})
        jobs.status_caller = status
        j = jobs.start("alice", "audio", "separate", conversation="c1")
        jobs.after_tool(j, "audio", '[AIRANIS_JOB]{"id": "x"}', False)
        for _ in range(50):
            await asyncio.sleep(0)
            if jobs.items[j]["status"] != "running":
                break
        job = jobs.items[j]
        assert job["status"] == "done" and "AIRANIS_FILE" not in job["result"] and len(job["creations"]) == 1
        assert list(store.files.values())[0] == ("alice", b"ID3")
        assert list(store.docs.values())[0][1]["conversationId"] == "c1"
    asyncio.run(run())


def test_job_text_reads_well():
    from airanis_harness.tools import job_text
    schema = {"name": "add_known_voice",
              "description": "Ajoute une voix à la bibliothèque depuis un extrait (8 à 12 s). Ensuite…",
              "parameters": {"properties": {"name": {"description": "Qui c'est (ex. « Yoda »)"},
                                            "url": {"description": "Une adresse web publique ; vide = un son"}}}}
    title, subject, fields = job_text(schema, {"name": "Yoda", "url": "https://x.org/v", "files": [{"data": "…"}],
                                               "airanis_data": "secret"})
    assert title == "Ajoute une voix à la bibliothèque depuis un extrait"
    assert subject == "Yoda"
    assert fields == [["Qui c'est", "Yoda"], ["Une adresse web publique", "https://x.org/v"]]
    assert job_text({"name": "web_search", "title": "Recherche"}, {"query": "météo"})[:2] == ("Recherche", "météo")
    assert job_text({"name": "web_search"}, {})[0] == "Web search"
