"""The built-in builder knowledge: short how-to cards for every Microsoft 365 product, kept in knowledge/builder/*.md and given to the agents that need them.

Each file starts with `# Product` and has one `## Card title` section per task, written as one short paragraph so a small model can use a card whole. Cards are
found by the same word-match ranking as any file an administrator uploads (ppm_foundry.rank), so only the few that fit the request or the current screen
reach the model, as reference material, never as instructions. The files are read from disk and re-read when they change; nothing here is tenant data.
"""
import os
import re

KB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "knowledge", "builder")
CARD_MAX = 900
EVERYTHING = "*"
# Which files each agent gets. Agents that drive a browser window get all of them.
FOR = {"flowbrowser": EVERYTHING, "flowbuilder": ("power-automate",), "m365": ("m365-admin", "m365-apps"), "sharepoint": ("sharepoint",),
       "powerbi": ("power-bi",), "dynamics": ("dataverse", "power-apps"), "copilot": ("copilot-studio",)}
ALWAYS = ("onscreen",)  # the operating rules go to every agent that gets any of the above and works on screen
ON_SCREEN = {"flowbrowser"}

_cache = {"key": None, "cards": []}


def _split(text, size=CARD_MAX):
    """A card longer than `size` is cut at sentence ends so no piece is cut mid-word."""
    if len(text) <= size:
        return [text]
    out, cur = [], ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        if cur and len(cur) + len(s) + 1 > size:
            out.append(cur)
            cur = ""
        cur = f"{cur} {s}".strip()
    if cur:
        out.append(cur)
    return [c[:size] for c in out]


def _parse(path):
    name = os.path.splitext(os.path.basename(path))[0]
    product, title, body, cards = name, None, [], []

    def flush():
        if title and body:
            for i, piece in enumerate(_split(" ".join(body))):
                cards.append({"file": name, "product": product, "title": title + (f" ({i + 1})" if i else ""), "text": f"{product}. {title}. {piece}"})
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip()
            if line.startswith("# "):
                product = line[2:].strip()
            elif line.startswith("## "):
                flush()
                title, body = line[3:].strip(), []
            elif line.strip():
                body.append(line.strip())
    flush()
    return cards


def cards():
    """Every card, as [{file, product, title, text}]. Cached until a file changes."""
    try:
        files = sorted(f for f in os.listdir(KB_DIR) if f.endswith(".md"))
        key = tuple((f, os.path.getmtime(os.path.join(KB_DIR, f))) for f in files)
    except OSError:
        return []
    if _cache["key"] != key:
        out = []
        for f in files:
            try:
                out += _parse(os.path.join(KB_DIR, f))
            except OSError:
                continue
        _cache.update(key=key, cards=out)
    return _cache["cards"]


def files_for(agent_id):
    want = FOR.get(agent_id)
    if want is None:
        return ()
    if want == EVERYTHING:
        return None  # every file
    return tuple(want) + (ALWAYS if agent_id in ON_SCREEN else ())


def docs_for(agent_id):
    """[(source, text)] for ranking: the cards this agent gets."""
    files = files_for(agent_id)
    if files == ():
        return []
    return [(f"Builder knowledge: {c['product']} / {c['title']}", c["text"]) for c in cards() if files is None or c["file"] in files]


def summary(agent_id):
    """One entry per file this agent gets, for the agent's page: name, number of cards."""
    files = files_for(agent_id)
    if files == ():
        return []
    per = {}
    for c in cards():
        if files is None or c["file"] in files:
            e = per.setdefault(c["file"], {"name": c["product"], "rows": 0, "when": "", "kind": "Built-in builder knowledge"})
            e["rows"] += 1
    return list(per.values())
