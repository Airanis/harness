"""The page of artifacts.checklist: things to find, see or do, ticked one by one, the explanation shown once ticked.

The model gives the items only; the page is always this one, so it works whatever the model. The data stay readable in
the page, one item per line, for artifacts.edit to change them. What is ticked goes through window.airanis (the apps
keep it with the artifact, see artifacts.py) under an id made from the item's title: changing the list loses nothing.
"""
from __future__ import annotations

import html as htmllib
import json
import re
import unicodedata

MAX_ITEMS = 200


def _id(title: str, used: set[str]) -> str:
    t = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:60] or "item"
    ident, n = base, 2
    while ident in used:
        ident, n = f"{base}-{n}", n + 1
    used.add(ident)
    return ident


def items_of(raw: list) -> list[dict]:
    """The items as the page wants them; those without a title are left out."""
    out, used = [], set()
    for r in (raw or [])[:MAX_ITEMS]:
        r = {"title": r} if isinstance(r, str) else r
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        if not title:
            continue
        item = {"id": _id(title, used), "title": title}
        for key in ("hint", "explanation", "group"):
            value = str(r.get(key) or "").strip()
            if value:
                item[key] = value
        out.append(item)
    return out


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


def page(title: str, intro: str, items: list[dict], labels: dict[str, str]) -> str:
    data = "[\n" + ",\n".join(_json(i) for i in items) + "\n]"
    return (PAGE.replace("@TITLE@", htmllib.escape(title)).replace("@INTRO@", htmllib.escape(intro))
            .replace("@LABELS@", _json(labels)).replace("@ITEMS@", data))


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>@TITLE@</title>
<style>
*{box-sizing:border-box}
body{font:16px/1.5 system-ui,sans-serif;margin:0;padding:18px 16px 40px;color:#1d1b2e;background:#fff}
h1{font-size:22px;line-height:1.25;margin:0 0 4px}
h2{font-size:14px;color:#5d5a70;margin:22px 0 8px}
.intro{color:#5d5a70;margin:0 0 12px}
.intro:empty{display:none}
.top{position:sticky;top:0;background:#fff;padding:10px 0;z-index:1}
.count{font-weight:600;font-size:14px}
.bar{height:6px;border-radius:3px;background:#e8e6ef;margin-top:6px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:#2e7d5b;transition:width .25s}
.item{border:1px solid #e2e0ea;border-radius:14px;margin:8px 0}
.item.on{background:#f1f8f4;border-color:#bfdccd}
label{display:flex;gap:12px;padding:14px;cursor:pointer}
input{width:22px;height:22px;margin:1px 0 0;flex:none;accent-color:#2e7d5b}
.name{font-weight:600;display:block}
.hint{color:#5d5a70;font-size:14px;display:block;white-space:pre-line}
.why{padding:0 14px 14px 48px;white-space:pre-line}
</style></head><body>
<h1>@TITLE@</h1>
<p class="intro">@INTRO@</p>
<div class="top"><div class="count" id="count" role="status"></div><div class="bar"><i id="bar"></i></div></div>
<div id="list"></div>
<script type="application/json" id="labels">@LABELS@</script>
<script type="application/json" id="items">@ITEMS@</script>
<script>
(function () {
  var read = function (id) { return JSON.parse(document.getElementById(id).textContent); };
  var labels = read("labels"), items = read("items"), app = window.airanis;
  var found = (app && app.state && app.state.found) || {};
  var list = document.getElementById("list"), group = "", shows = [];
  function el(tag, cls, text) { var e = document.createElement(tag); e.className = cls; e.textContent = text || ""; return e; }
  function count() {
    var n = items.filter(function (i) { return found[i.id]; }).length;
    document.getElementById("count").textContent = n === items.length ? labels.all : n + " / " + items.length + " " + labels.found;
    document.getElementById("bar").style.width = (items.length ? 100 * n / items.length : 0) + "%";
  }
  items.forEach(function (i) {
    if ((i.group || "") !== group) { group = i.group || ""; if (group) list.append(el("h2", "", group)); }
    var card = el("div", "item"), row = el("label", ""), box = document.createElement("input"), words = el("span", "");
    box.type = "checkbox";
    words.append(el("span", "name", i.title));
    if (i.hint) words.append(el("span", "hint", i.hint));
    row.append(box, words);
    card.append(row);
    var why = i.explanation ? el("div", "why", i.explanation) : null;
    if (why) card.append(why);
    function show() { box.checked = !!found[i.id]; card.classList.toggle("on", box.checked); if (why) why.hidden = !box.checked; }
    box.addEventListener("change", function () {
      if (box.checked) found[i.id] = true; else delete found[i.id];
      show(); count();
      if (app) app.save({ found: found });
    });
    show();
    shows.push(show);
    list.append(card);
  });
  count();
  // Someone else ticked something in a list held in common.
  if (app) app.onchange = function (state) { found = (state && state.found) || {}; shows.forEach(function (s) { s(); }); count(); };
})();
</script>
</body></html>
"""
