"""Every language says what English says, with the same values in it."""
import re
import tomllib
from pathlib import Path

import pytest

HERE = Path(__file__).parents[1] / "airanis_harness"
FOLDERS = [HERE / "texts", HERE / "builtin" / "texts"]


def flat(table, prefix=""):
    out = {}
    for name, value in table.items():
        out |= flat(value, f"{prefix}{name}.") if isinstance(value, dict) else {prefix + name: value}
    return out


def read(folder, lang):
    return flat(tomllib.loads((folder / f"{lang}.toml").read_text(encoding="utf-8")))


@pytest.mark.parametrize("lang", ["fr", "de", "es", "it"])
@pytest.mark.parametrize("folder", FOLDERS, ids=str)
def test_same_texts(folder, lang):
    english, texts = read(folder, "en"), read(folder, lang)
    for name, value in english.items():
        if value and name not in ():
            assert texts.get(name), f"{lang} {name} is missing"
            assert set(re.findall(r"\$\w+", value)) == set(re.findall(r"\$\w+", texts[name])), f"{lang} {name}"


@pytest.mark.parametrize("lang", ["fr", "de", "es", "it"])
def test_each_group_is_reached_in_its_language(lang):
    """A group with a pattern: most of its examples say it, and the examples of no group call none of them."""
    texts = read(FOLDERS[1], lang)
    none = read(FOLDERS[0], lang)["routing.none"].strip().split("\n")
    for name, pattern in texts.items():
        if name.endswith(".request"):
            examples = texts.get(name.replace(".request", ".routing"), "").strip().split("\n")
            said = [e for e in examples if re.search(pattern, e, re.I)]
            assert examples == [""] or len(said) * 2 >= len(examples), f"{lang} {name}: {[e for e in examples if e not in said]}"
            assert not [e for e in none if re.search(pattern, e, re.I)], f"{lang} {name}"


@pytest.mark.parametrize("lang", ["fr", "de", "es", "it"])
def test_what_the_assistant_may_not_claim(lang):
    pattern = read(FOLDERS[0], lang)["loop.claims"]
    said = {"fr": "J'ai lancé la génération de la vidéo.", "de": "Ich habe die Erstellung des Videos gestartet.",
            "es": "He iniciado la creación del vídeo.", "it": "Ho avviato la creazione del video."}[lang]
    not_said = {"fr": "Voici comment lancer une vidéo.", "de": "So startest du ein Video.", "es": "Así se inicia un vídeo.", "it": "Ecco come avviare un video."}[lang]
    shown = {"fr": "Voici ton image !", "de": "Hier ist dein Bild!", "es": "¡Aquí tienes tu imagen!", "it": "Ecco la tua immagine!"}[lang]
    assert re.search(pattern, shown, re.I)
    done = {"fr": "L'image est générée.", "de": "Das Bild wurde erstellt.", "es": "La imagen ha sido generada.", "it": "L'immagine è stata generata."}[lang]
    not_yet = {"fr": "L'image n'est pas encore générée.", "de": "Das Bild ist noch nicht erstellt.", "es": "La imagen todavía no está generada.",
               "it": "L'immagine non è ancora stata generata."}[lang]
    assert re.search(pattern, done, re.I) and not re.search(pattern, not_yet, re.I)
    assert re.search(pattern, said, re.I) and not re.search(pattern, not_said, re.I)
