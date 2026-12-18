"""Use synthetic market payloads to exercise the public PoE 2 overview format."""

import json

import httpx

from poe2_engine import economy


def install_feed(monkeypatch, responses):
    calls = []

    def handler(request):
        kind = request.url.params["type"]
        assert request.url.params["league"] == "Example League"
        calls.append((kind, request.url.path))
        payload = responses.get(kind)
        if payload == "timeout":
            raise httpx.ReadTimeout("offline")
        if isinstance(payload, int):
            return httpx.Response(payload)
        return httpx.Response(200, json=payload) if payload else httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    return calls


def test_public_overview_and_lineage_prices(tmp_path, monkeypatch):
    responses = {
        "Currency": {"core": {"primary": "divine", "rates": {"exalted": 215}}, "lines": []},
        "LineageSupportGems": {
            "items": [{"id": "gem", "name": "Example Support"}],
            "lines": [{"id": "gem", "primaryValue": 11}, {"id": "missing", "primaryValue": 42}],
        },
        "UniqueWeapons": {"lines": [
            {"name": "Example", "baseType": "Sword", "primaryValue": 2},
            {"name": "Example", "baseType": "Runemastered Sword", "primaryValue": 1},
            {"name": "Example", "baseType": "Runeforged Sword", "primaryValue": 3},
        ]},
        "UniqueJewels": {"lines": [{"name": "Prism of Belief", "baseType": "Diamond",
                                    "primaryValue": 0.005, "explicitModifiers": [{"optional": True}]}]},
    }
    calls = install_feed(monkeypatch, responses)
    economy.fetch_economy_snapshot("Example League", tmp_path)
    data = economy.load_economy_snapshot("Example League", tmp_path)
    assert {kind for kind, url in calls if "/stash/" in url} == {
        "UniqueWeapons", "UniqueFlasks", "UniqueAccessories", "UniqueArmours", "UniqueJewels", "UniqueCharms",
    }
    assert {kind for kind, url in calls if "/exchange/" in url} == {"Currency", "LineageSupportGems"}
    assert data.divine_in_exalts == 215
    assert data.price_of_unique("Example") == 2
    assert data.price_of_unique("Example|Runemastered Sword") == 1
    assert data.price_of_unique("Example|Runeforged Sword") == 3
    assert data.price_of_lineage_support("Example Support") == 11
    assert data.unique_prices_divine["Prism of Belief"] == 0.005
    assert data.price_of_unique("prism of belief|diamond") == economy.CHASE_UNIQUE_FLOOR_DIVINES["prism of belief"]
    assert not data.jewel_offers
    assert "missing" not in data.unique_prices_divine


def test_partial_refresh_keeps_same_league_quotes_and_exact_inventory(tmp_path, monkeypatch):
    old = economy.EconomySnapshot(
        league="Example League", fetched_at=1, unique_prices_divine={"Sword": 15, "Ring": 5},
        jewel_offers=[{"raw": "Jewel", "divines": 40}],
    )
    economy._cache_path(old.league, tmp_path).write_text(json.dumps(old.to_dict()))
    install_feed(monkeypatch, {
        "Currency": "timeout",
        "UniqueWeapons": "timeout",
        "UniqueAccessories": {
            "core": {"primary": "exalted", "rates": {"divine": 0.004}},
            "lines": [None, {"name": "Bad", "primaryValue": "NaN"}, {"name": "No listings", "listingCount": 0,
                     "primaryValue": 100}, {"name": "Ring", "primaryValue": 20}],
        },
    })
    updated = economy.fetch_economy_snapshot(old.league, tmp_path)
    assert updated.unique_prices_divine == {"Sword": 15, "Ring": 0.08}
    assert updated.source == "poe.ninja (partial)"
    assert updated.divine_in_exalts == 250
    assert updated.jewel_offers == old.jewel_offers
    assert economy._market_snapshot(old.league, {}, updated) is updated
    mismatch = economy._market_snapshot("Another League", {}, updated)
    assert not mismatch.jewel_offers and not mismatch.unique_prices_divine


def test_throttling_stops_requests(monkeypatch, tmp_path):
    calls = install_feed(monkeypatch, {"Currency": 429})
    data = economy.fetch_economy_snapshot("Example League", tmp_path)
    assert len(calls) == 1
    assert data.source == "offline_fallback"


def test_cache_name_collision_must_not_mix_leagues(tmp_path):
    old = economy.EconomySnapshot("Example League", 1, unique_prices_divine={"Example": 200})
    economy._cache_path(old.league, tmp_path).write_text(json.dumps(old.to_dict()))
    snapshot = economy.load_economy_snapshot("Example_League", tmp_path)
    assert snapshot.league == "Example_League"
    assert snapshot.unique_prices_divine == {}
