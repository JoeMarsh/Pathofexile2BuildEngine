"""The headless calculator skips work that only the desktop window reads. Every answer must stay the same."""
import copy
import json

import pytest

from poe2_engine.pob_runtime import PoBWorker

ITEMS = [
    dict(slot="Weapon 1", raw="Rarity: RARE\nTest Wand\nAttuned Wand\nImplicits: 0\n+4 to Level of all Cold Spell Skills\n80% increased Cold Damage"),
    dict(slot="Helmet", raw="Rarity: RARE\nTest Helm\nAncestral Tiara\nImplicits: 0\n+120 to maximum Life\n+40% to Fire Resistance"),
    dict(slot="Belt", raw="Rarity: RARE\nTest Belt\nHeavy Belt\nImplicits: 0\n+150 to maximum Life"),
    dict(slot="Flask 1", raw="Rarity: MAGIC\nUltimate Life Flask\nUltimate Life Flask"),
]
SPEC = dict(classId=2, ascendancyId=1, level=92, mainSocketGroup=1, nodes=[], items=ITEMS, skills=[
    dict(gems=[dict(name="Comet", level=20)]), dict(gems=[dict(name="Frost Bomb", level=18)])])
CANDIDATES = [
    dict(id="wand", slot="Weapon 1", raw=ITEMS[0]["raw"].replace("80%", "120%")),
    dict(id="life", slot="Helmet", raw=ITEMS[1]["raw"].replace("120", "180")),
    dict(id="spirit", slot="Helmet", raw=ITEMS[1]["raw"] + "\n+30 to Spirit"),
    dict(id="belt", slot="Belt", raw=ITEMS[2]["raw"].replace("150", "20")),
]


def canon(value, key=""):
    if isinstance(value, dict):
        return {k: canon(v, k) for k, v in value.items() if k != "elapsedMs"}
    if key in ("pobXml", "poe2BuildJson") and value:
        return sorted(value.splitlines())  # tables without a fixed order are written in any order
    return [canon(v) for v in value] if isinstance(value, list) else value


@pytest.fixture(scope="module")
def worker():
    worker = PoBWorker()
    yield worker
    worker.close()


def answers(worker, tree):
    call = lambda name, payload: canon(worker._call_json(name, json.dumps(payload)))
    out = [call("ENGINE_EVAL_SPEC", SPEC)]
    assert out[0]["ok"], out[0]
    out.append(call("ENGINE_SCORE_ITEMS", dict(candidates=CANDIDATES)))
    out.append(call("ENGINE_EVAL_TREE_FAST", dict(classId=2, ascendancyId=1, nodes=tree)))
    out.append(call("ENGINE_SCORE_ITEMS", dict(candidates=CANDIDATES[::-1])))
    out.append(call("ENGINE_EVAL_SKILLS_FAST", dict(skills=[dict(gems=[dict(name="Comet", level=12)])], mainSocketGroup=1)))
    out.append(call("ENGINE_EVAL_SPEC", dict(copy.deepcopy(SPEC), nodes=tree, includeExports=True)))
    return out


def test_every_answer_is_the_same_with_and_without_the_savings(worker):
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.config import CACHE_DIR
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    start = next(int(n) for n, node in gd.nodes.items() if node.get("isClassStart") and 2 in (node.get("classIds") or [2]))
    tree, seen = [], {start}
    layer = [start]
    while layer and len(tree) < 25:  # a connected patch beside the class start
        layer = [int(m) for n in layer for m in gd.nodes[n].get("linkedId", gd.nodes[n].get("links", [])) if int(m) not in seen][:6]
        seen.update(layer)
        tree += layer
    fast = answers(worker, tree)
    worker._call_json("ENGINE_SET_SAVINGS", "off")
    try:
        slow = answers(worker, tree)
    finally:
        worker._call_json("ENGINE_SET_SAVINGS", "on")
    assert fast == slow
    assert fast == answers(worker, tree)
    assert set(fast[1]["scores"]) == {c["id"] for c in CANDIDATES}
    assert fast[1]["scores"] == fast[3]["scores"] or fast[2] != fast[0]
