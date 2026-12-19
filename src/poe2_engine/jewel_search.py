"""Test socket-specific rolls using the verified endgame rotation."""
from copy import deepcopy
from math import isfinite
import xml.etree.ElementTree as ET

from .economy import CHASE_UNIQUE_FLOOR_DIVINES
from .uniques import format_unique_for_pob
from .verifier import verify_build_spec


def jewel_offers(gd, gem, economy):
    """Exact priced inventory may include different rolls of a single jewel."""
    for row in economy.jewel_offers:
        raw = row["raw"]
        if raw.startswith("Rarity: UNIQUE\n") and len(raw.splitlines()) >= 3:
            yield raw, row["divines"], "inventory"
    # Ordinary price snapshots lack exact rolls. Only construct a skill match
    # present in the exported variant table and label its conservative estimate.
    for item in gd.uniques:
        raw = item.get("raw", "")
        if (item.get("base") == "Diamond" and f"Variant: {gem.name}\n" in raw
                and f"to Level of all {gem.name} Skills" in raw):
            resolved = format_unique_for_pob(raw, main_gem_name=gem.name, slot="Unique Jewel")
            name = item["name"]
            if resolved and "Variant:" not in resolved:
                floor = CHASE_UNIQUE_FLOOR_DIVINES.get(name.lower(), 0.)
                if floor:
                    yield resolved, max(floor, economy.price_of_unique(name)), "estimated minimum roll"


def verify_sockets(xml, expected):
    root = ET.fromstring(xml)
    items = {i.get("id"):i.text.strip().splitlines() for i in root.findall("Items/Item") if i.text}
    tree = root.find("Tree")
    active = tree.findall("Spec")[int(tree.get("activeSpec", 1))-1]
    slots = {x.get("nodeId"):items.get(x.get("itemId"), []) for x in active.findall("Sockets/Socket")}
    return all(slots.get(str(node), [])[1:3] == raw.splitlines()[1:3] for node, raw in expected.items())


def nearby_sockets(gd, spec, *, hops=4):
    """Order reachable shared socket exchanges by path length and notables lost."""
    from .tree_recovery import exchange_path
    used = set(map(int, spec["nodes"]))
    paths = []
    for node, meta in gd.nodes.items():
        if node in used or not meta.get("isJewelSocket") or meta.get("ascendancyName"):
            continue
        path = exchange_path(gd, spec, node, max_hops=hops)
        if path:
            _, add, removed = path
            paths.append((len(add), sum(bool(gd.nodes[n].get("isNotable")) for n in removed), node, path))
    for _, _, node, path in sorted(paths):
        yield node, path


def challenge_jewels(worker, gd, spec, gem, tier, economy, remaining, baseline, log, *, socket_trials=0,
                     replace_name=None):
    if tier.is_ssf or not tier.allow_uniques or not baseline.valid or not baseline.charge_payment:
        return None
    sockets = sorted(int(n) for n in spec["nodes"] if gd.nodes[int(n)].get("isJewelSocket")
                     and not gd.nodes[int(n)].get("ascendancyName")
                     and str(n) not in spec.get("weaponSets", {}))
    occupied = dict(spec.get("socketJewels", {}))
    if spec.get("uniqueJewel") and sockets:
        occupied[str(spec.get("uniqueJewelSocketNodeId") or sockets[0])] = spec["uniqueJewel"]
    free = [str(n) for n in sockets if str(n) not in occupied]
    if not free:
        log.append(dict(status="no_shared_socket"))
        if not socket_trials or not any(0 < price <= min(remaining, tier.max_unique_divines)
                                       for _, price, _ in jewel_offers(gd, gem, economy)):
            return None
        from itertools import islice
        from .tree_recovery import repair_tree
        def score(path):
            return path[1].witnessed_effective_dps, path[1].total_ehp, -path[2]

        winner = selected = None
        for node, (trial, add, remove) in islice(nearby_sockets(gd, spec), socket_trials):
            row = dict(target=node, added=add, removed=remove, offers=[], status="no_improvement")
            log.append(row)
            repair = repair_tree(worker, gd, trial)
            if not repair.spec:
                row["status"] = repair.error
                continue
            # Compare the path and the jewel together to the untouched build.
            result = challenge_jewels(worker, gd, repair.spec, gem, tier, economy, remaining, baseline, row["offers"])
            if result:
                if winner and score(result) <= score(winner):
                    row["status"] = "outscored"
                    continue
                if selected:
                    selected["status"] = "outscored"
                winner, selected = result, row
                row["status"] = "selected"
        return winner
    spent = 0.
    original = spec
    used = {raw.splitlines()[1] for raw in occupied.values()}
    offers = list(jewel_offers(gd, gem, economy))
    if replace_name:
        offers = [o for o in offers if o[0].splitlines()[1] == replace_name]
    acquired = {}
    # Reprice all eligible rolls against the same paid baseline at each socket.
    # Earlier choices can change thresholds for an entirely different jewel.
    while free and offers:
        challengers = []
        for index, (raw, price, source) in enumerate(offers):
            name = raw.splitlines()[1]
            row = dict(name=name, price=price, source=source, offer=index, round=len(used))
            log.append(row)
            if name in used:
                row["status"] = "occupied"
                continue
            if not isfinite(price) or price <= 0 or price > min(remaining - spent, tier.max_unique_divines):
                row["status"] = "budget"
                continue
            trial = deepcopy(spec)
            trial.setdefault("socketJewels", {})[free[0]] = raw
            trial["config"] = {k:v for k,v in spec["config"].items()
                               if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
            r = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
            row.update(issues=r.hard_violations, dps=r.witnessed_effective_dps, ehp=r.total_ehp)
            if (not r.valid or not r.xml_roundtrip_checked or not r.xml_roundtrip_ok or r.dropped_nodes
                    or r.dropped_slots or not r.charge_payment or any(x.startswith("xml_roundtrip_dps_drift") for x in r.warnings)):
                row["status"] = "failed_verification"
            elif r.witnessed_effective_dps <= baseline.witnessed_effective_dps or (
                r.total_ehp < baseline.total_ehp
                and not (
                    r.total_ehp >= 0.97 * baseline.total_ehp
                    and r.witnessed_effective_dps >= 1.05 * baseline.witnessed_effective_dps
                )
            ):
                row["status"] = "tradeoff"
            else:
                row["status"] = "outscored"
                rank = (-r.witnessed_effective_dps, -r.total_ehp, price, raw, source)
                challengers.append((rank, trial, r, row))
        for _, trial, r, row in sorted(challengers, key=lambda candidate: candidate[0]):
            trial["config"] = r.witnessed_config
            ev = worker.evaluate_spec(dict(trial, includeExports=True))
            if not ev.ok or not verify_sockets(ev.pob_xml, trial["socketJewels"]):
                row["status"] = "socket_mismatch"
                continue
            row.update(status="selected", socket=free.pop(0))
            acquired[row["socket"]] = row
            spent += row['price']
            used.add(row['name'])
            spec, baseline = trial, r
            break
        else:
            break
    if spec is not original:
        if len(acquired) > 1 and economy.jewel_offers:
            spec, baseline, spent = refine_rolls(worker, gd, spec, gem, tier, economy, remaining,
                                                 baseline, spent, acquired, log)
        return spec, baseline, spent


def refine_rolls(worker, gd, spec, gem, tier, economy, remaining, baseline, spent, acquired, log):
    """Revisit a roll once its complementary items are equipped, retaining the other slots."""
    offers = list(jewel_offers(gd, gem, economy))
    for socket, previous in acquired.items():
        name = previous["name"]
        if not any(raw.splitlines()[1] == name and raw != spec["socketJewels"][socket]
                   for raw, _, _ in offers):
            continue
        trial = deepcopy(spec)
        del trial["socketJewels"][socket]
        fixed_cost = spent - previous["price"]
        row = dict(status="retained", name=name, socket=socket, alternatives=[])
        log.append(row)
        better = challenge_jewels(worker, gd, trial, gem, tier, economy, remaining - fixed_cost,
                                  baseline, row["alternatives"], replace_name=name)
        if better:
            spec, baseline, price = better
            spent = fixed_cost + price
            previous["status"] = "replaced"
            row["status"] = "upgraded"
    return spec, baseline, spent
