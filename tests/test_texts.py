"""Texts sent to the model come from texts/<lang>.toml, and the user's files win."""
import asyncio

from airanis_harness.extensions import Context, Extension, Registry, tool
from airanis_harness.memory import context_message
from airanis_harness.texts import T
from airanis_harness.tools import ToolBox


class Games(Extension):
    group = "games"
    description = "Board games."
    request_re = None

    @tool
    async def find(self, ctx: Context, name: str) -> str:
        """Find a game."""
        return name


def test_languages_and_overrides(tmp_path):
    try:
        T.configure("fr")
        assert context_message(["aime le thé"])["content"].startswith("Ce que tu sais")
        (tmp_path / "fr.toml").write_text('''
system = "Tu es l'assistant de la maison."
[groups.games]
description = "Jeux de société."
request = "\\\\bjeux?\\\\b"
[tools.games.find]
description = "Trouve un jeu."
params.name = "Nom du jeu"
''', encoding="utf-8")
        T.configure("fr", [str(tmp_path)])
        assert T("system") == "Tu es l'assistant de la maison."
        reg = Registry()
        reg.register(Games())
        box = ToolBox({}, reg)
        assert box.describe("games") == ("games", "Jeux de société.")
        schema = asyncio.run(box.schemas(["games"]))[0]
        assert schema["description"] == "Trouve un jeu."
        assert schema["parameters"]["properties"]["name"]["description"] == "Nom du jeu"
        assert reg.autoload("on joue à un jeu ?", Context(anonymous=False)) == ["games"]
        assert asyncio.run(box.call("nope__x", {}, Context(), {"games"}))[2] == "Outil inconnu : 'nope__x'."
    finally:
        T.configure("en")
    assert T("tool.unknown", name="x") == "Unknown tool x."
