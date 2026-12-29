"""L'enrichissement OSM de CI reste sur la base jetable et n'invente pas de score."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "enrich_ci_osm.py"
_spec = importlib.util.spec_from_file_location("enrich_ci_osm", _SCRIPT)
enrich = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["enrich_ci_osm"] = enrich
_spec.loader.exec_module(enrich)


def test_refuses_non_ci_targets():
    with pytest.raises(SystemExit):
        enrich.assert_ci_target("mongodb+srv://<user>:<REDACTED>@cluster.mongodb.net/app", "bi_ci")
    with pytest.raises(SystemExit):
        enrich.assert_ci_target("mongodb://135.125.226.16:27017", "bi_ci")
    with pytest.raises(SystemExit):
        enrich.assert_ci_target("mongodb://127.0.0.1:27017", "blue_intelligence")


def test_zero_match_stores_a_real_zero_without_touching_identity():
    port = {
        "_id": "p1",
        "name": "Nowhere Dock",
        "lat": 1.25,
        "lon": -2.5,
        "source_urls": [],
    }
    updates = enrich.osm_updates(port, [])
    assert updates["osm_confidence"] == 0.0
    assert updates["osm_tags"] == []
    assert updates["osm_matches"] == 0
    assert updates["osm_checked_at"]
    assert "name" not in updates
    assert "lat" not in updates
    assert "lon" not in updates
    assert port["name"] == "Nowhere Dock"


def test_harbour_tag_uses_the_product_score():
    updates = enrich.osm_updates(
        {"_id": "p2", "name": "Harbour", "lat": 10.0, "lon": 20.0, "source_urls": []},
        [{"tags": {"harbour": "yes"}}],
    )
    assert updates["osm_confidence"] == 0.5
    assert "harbour" in updates["osm_tags"]


def test_cache_rejects_a_moved_port():
    cache = {"p1": {"lat": 1.0, "lon": 2.0, "elements": [{"tags": {"harbour": "yes"}}]}}
    assert enrich._cached_elements({"_id": "p1", "lat": 1.0, "lon": 2.0}, cache) == [
        {"tags": {"harbour": "yes"}},
    ]
    assert enrich._cached_elements({"_id": "p1", "lat": 9.0, "lon": 2.0}, cache) is None
    assert enrich._cached_elements({"_id": "absent", "lat": 1.0, "lon": 2.0}, cache) is None


# ---------------------------------------------------------------- mode offline (CI_OSM_OFFLINE=1)
class TestOfflineMode:
    def test_offline_missing_port_counts_as_failed_no_network(self, monkeypatch):
        """En mode offline, un port absent du cache est un échec et
        aucune fonction réseau n'est appelée."""
        called = []

        def fake_overpass(lat, lon):
            called.append((lat, lon))
            raise AssertionError("overpass_around ne doit pas être appelé en offline")

        monkeypatch.setattr(enrich, "overpass_around", fake_overpass)
        monkeypatch.setenv("CI_OSM_OFFLINE", "1")

        cache = {}  # cache vide : tous les ports sont absents
        stats = {"checked": 0, "failed": 0, "cache": 0, "missing": 0, "errors": []}

        import asyncio

        async def run():
            await enrich._validate_port(
                None, {"_id": "p1", "name": "X", "lat": 1.0, "lon": 2.0},
                None, cache, stats, offline=True,
            )

        asyncio.run(run())

        assert called == [], "aucune requête Overpass en mode offline"
        assert stats["missing"] == 1
        assert stats["checked"] == 0
        assert cache == {}, "rien n'est ajouté au cache en offline"

    def test_offline_cached_port_is_validated(self, monkeypatch):
        """En mode offline, un port présent dans le cache est validé."""
        called = []

        def fake_overpass(lat, lon):
            called.append((lat, lon))
            raise AssertionError("overpass_around ne doit pas être appelé en offline")

        monkeypatch.setattr(enrich, "overpass_around", fake_overpass)
        monkeypatch.setenv("CI_OSM_OFFLINE", "1")

        cache = {
            "p1": {
                "lat": 1.0,
                "lon": 2.0,
                "elements": [{"tags": {"harbour": "yes"}}],
            }
        }
        stats = {"checked": 0, "failed": 0, "cache": 0, "missing": 0, "errors": []}

        import asyncio

        class FakePorts:
            async def update_one(self, *a, **k):
                pass

        class FakeDb:
            poe_ports = FakePorts()

        async def run():
            await enrich._validate_port(
                FakeDb(), {"_id": "p1", "name": "X", "lat": 1.0, "lon": 2.0},
                None, cache, stats, offline=True,
            )

        asyncio.run(run())

        assert called == [], "aucune requête Overpass en mode offline"
        assert stats["cache"] == 1
        assert stats["checked"] == 1

    def test_enrich_keeps_mongo_open_through_scan(self, tmp_path, monkeypatch):
        """Le client Mongo reste ouvert pour le contrôle de complétude et le scan."""
        import asyncio
        import types

        cache_file = tmp_path / "osm-ports.json"
        cache_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "ports": {
                        "p1": {
                            "lat": 1.0,
                            "lon": 2.0,
                            "elements": [{"tags": {"harbour": "yes"}}],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("CI_OSM_OFFLINE", "1")
        monkeypatch.setenv("CI_OSM_CACHE", str(cache_file))

        class FakeCursor:
            def __init__(self, docs):
                self.docs = docs

            async def to_list(self, _n):
                return list(self.docs)

        class FakePorts:
            def __init__(self, owner):
                self.owner = owner
                self.docs = [
                    {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0}
                ]

            def _check(self):
                if self.owner.closed:
                    raise RuntimeError("Cannot use MongoClient after close")

            def find(self, filt):
                self._check()
                if filt.get("osm_checked_at") == {"$exists": False}:
                    docs = [d for d in self.docs if "osm_checked_at" not in d]
                else:
                    docs = self.docs
                return FakeCursor(docs)

            async def update_one(self, query, update):
                self._check()
                for doc in self.docs:
                    if doc["_id"] == query["_id"]:
                        doc.update(update["$set"])

            async def count_documents(self, filt):
                self._check()
                if not filt:
                    return len(self.docs)
                if filt.get("osm_checked_at") == {"$exists": False}:
                    return sum(1 for d in self.docs if "osm_checked_at" not in d)
                if "osm_confidence" in filt:
                    return sum(1 for d in self.docs if d.get("osm_confidence") is not None)
                return len(self.docs)

        class FakeDb:
            def __init__(self, owner):
                self.poe_ports = FakePorts(owner)

        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.closed = False
                self.admin = self
                self.db = FakeDb(self)

            async def command(self, *_a, **_k):
                if self.closed:
                    raise RuntimeError("Cannot use MongoClient after close")

            def __getitem__(self, _name):
                return self.db

            def close(self):
                self.closed = True

        holder = {}

        def factory(*args, **kwargs):
            client = FakeClient()
            holder["client"] = client
            return client

        motor_asyncio = types.ModuleType("motor.motor_asyncio")
        motor_asyncio.AsyncIOMotorClient = factory
        motor = types.ModuleType("motor")
        motor.motor_asyncio = motor_asyncio
        monkeypatch.setitem(sys.modules, "motor", motor)
        monkeypatch.setitem(sys.modules, "motor.motor_asyncio", motor_asyncio)

        async def fake_scan(db):
            await db.poe_ports.count_documents({})
            return {"anomalies_flagged": 2}

        ml = types.ModuleType("app.core.ml")
        ml.scan_poe_anomalies = fake_scan
        monkeypatch.setitem(sys.modules, "app.core.ml", ml)

        summary = asyncio.run(enrich._enrich("mongodb://127.0.0.1:27017", "bi_ci"))
        assert summary == {
            "poe_ports": 1,
            "osm_confidence": 1,
            "anomalies_flagged": 2,
        }
        assert holder["client"].closed is True


# ---------------------------------------------------------------- build_osm_snapshot (pas de réseau)
def _load_build_script():
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_osm_snapshot.py"
    spec = importlib.util.spec_from_file_location("build_osm_snapshot", script)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_osm_snapshot"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


build = _load_build_script()


def test_build_snapshot_does_not_store_failures(tmp_path, monkeypatch):
    """build_osm_snapshot ne stocke rien pour un port en échec."""
    cache_file = tmp_path / "cache.json"

    calls = []

    async def fake_overpass(lat, lon):
        calls.append((lat, lon))
        raise RuntimeError("overpass down")

    monkeypatch.setattr(build, "overpass_around", fake_overpass)
    monkeypatch.setattr(build, "POLITE_DELAY_S", 0)
    monkeypatch.setattr(
        build,
        "load_ports",
        lambda: [
            {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0},
            {"_id": "p2", "name": "Port 2", "lat": 3.0, "lon": 4.0},
        ],
    )

    import asyncio

    async def run():
        return await asyncio.wait_for(
            build.main(cache_file, budget_s=1), timeout=5
        )

    rc = asyncio.run(run())

    assert rc == 2  # incomplet -> exit 2
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["ports"] == {}, "aucun port stocké en cas d'échec"


def test_build_snapshot_resumes_skips_cached(tmp_path, monkeypatch):
    """Un port déjà présent dans le cache n'est pas re-interrogé."""
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "version": 1,
                "ports": {
                    "p1": {"lat": 1.0, "lon": 2.0, "elements": [{"tags": {"harbour": "yes"}}]}
                },
            }
        ),
        encoding="utf-8",
    )

    # On ne teste que sur 3 ports (dont p1 deja en cache) pour rester rapide.
    monkeypatch.setattr(
        build,
        "load_ports",
        lambda: [
            {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0},
            {"_id": "p2", "name": "Port 2", "lat": 3.0, "lon": 4.0},
            {"_id": "p3", "name": "Port 3", "lat": 5.0, "lon": 6.0},
        ],
    )

    calls = []

    async def fake_overpass(lat, lon):
        calls.append((lat, lon))
        return [{"tags": {"leisure": "marina"}}]

    monkeypatch.setattr(build, "overpass_around", fake_overpass)
    monkeypatch.setattr(build, "POLITE_DELAY_S", 0)

    import asyncio

    async def run():
        return await asyncio.wait_for(
            build.main(cache_file, budget_s=60), timeout=10
        )

    rc = asyncio.run(run())

    assert rc == 0
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "p1" in data["ports"]
    assert data["ports"]["p1"]["elements"] == [{"tags": {"harbour": "yes"}}]
    # p2 et p3 ont ete interroges (mockes), p1 pas re-interroge
    assert sorted(calls) == [(3.0, 4.0), (5.0, 6.0)], calls


def test_seed_identity_rejects_count_only_cache():
    """1169 entrées avec lat/lon/elements ne suffisent pas : l'identité seed compte."""
    ports = [
        {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0},
        {"_id": "p2", "name": "Port 2", "lat": 3.0, "lon": 4.0},
    ]
    poisoned = {
        "other-a": {"lat": 1.0, "lon": 2.0, "elements": []},
        "other-b": {"lat": 3.0, "lon": 4.0, "elements": [{"tags": {"harbour": "yes"}}]},
    }
    count_only = sum(
        1 for v in poisoned.values()
        if isinstance(v, dict) and v.get("lat") and v.get("lon")
        and isinstance(v.get("elements"), list)
    )
    assert count_only == 2
    errors = build.seed_identity_errors(poisoned, ports)
    assert errors
    assert not build.cache_matches_seed(poisoned, ports)

    moved = {
        "p1": {"lat": 9.0, "lon": 2.0, "elements": []},
        "p2": {"lat": 3.0, "lon": 4.0, "elements": []},
    }
    assert build.seed_identity_errors(moved, ports)
    assert not build.cache_matches_seed(moved, ports)

    good = {
        "p1": {"lat": 1.0, "lon": 2.0, "elements": []},
        "p2": {"lat": 3.0, "lon": 4.0, "elements": [{"tags": {"harbour": "yes"}}]},
        "extra": {"lat": 0.1, "lon": 0.2, "elements": []},
    }
    assert build.seed_identity_errors(good, ports) == []
    assert build.cache_matches_seed(good, ports)


def test_check_only_rejects_poisoned_cache(tmp_path, monkeypatch):
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "version": 1,
                "ports": {
                    "poison-1": {"lat": 1.0, "lon": 2.0, "elements": []},
                    "poison-2": {"lat": 3.0, "lon": 4.0, "elements": []},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        build,
        "load_ports",
        lambda: [
            {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0},
            {"_id": "p2", "name": "Port 2", "lat": 3.0, "lon": 4.0},
        ],
    )
    assert build.check_cache(cache_file) == 1


def test_build_snapshot_requeries_moved_coords(tmp_path, monkeypatch):
    """Un port en cache avec d'autres coords n'est pas considéré comme déjà fait."""
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "version": 1,
                "ports": {
                    "p1": {"lat": 9.0, "lon": 2.0, "elements": [{"tags": {"harbour": "yes"}}]},
                    "p2": {"lat": 3.0, "lon": 4.0, "elements": []},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        build,
        "load_ports",
        lambda: [
            {"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0},
            {"_id": "p2", "name": "Port 2", "lat": 3.0, "lon": 4.0},
        ],
    )
    calls = []

    async def fake_overpass(lat, lon):
        calls.append((lat, lon))
        return [{"tags": {"leisure": "marina"}}]

    monkeypatch.setattr(build, "overpass_around", fake_overpass)
    monkeypatch.setattr(build, "POLITE_DELAY_S", 0)

    import asyncio

    rc = asyncio.run(asyncio.wait_for(build.main(cache_file, budget_s=60), timeout=10))
    assert rc == 0
    assert calls == [(1.0, 2.0)]
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["ports"]["p1"]["lat"] == 1.0
    assert data["ports"]["p1"]["lon"] == 2.0
    assert data["ports"]["p1"]["elements"] == [{"tags": {"leisure": "marina"}}]


def test_build_snapshot_retries_failed_ports(tmp_path, monkeypatch):
    """Un port en echec au premier passage est reinterroge avant la fin du budget."""
    cache_file = tmp_path / "cache.json"
    monkeypatch.setattr(
        build,
        "load_ports",
        lambda: [{"_id": "p1", "name": "Port 1", "lat": 1.0, "lon": 2.0}],
    )
    calls = {"n": 0}

    async def fake_overpass(lat, lon):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("overpass down")
        return [{"tags": {"harbour": "yes"}}]

    monkeypatch.setattr(build, "overpass_around", fake_overpass)
    monkeypatch.setattr(build, "POLITE_DELAY_S", 0)

    import asyncio

    rc = asyncio.run(asyncio.wait_for(build.main(cache_file, budget_s=30), timeout=5))
    assert rc == 0
    assert calls["n"] == 2
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["ports"]["p1"]["elements"] == [{"tags": {"harbour": "yes"}}]


def test_parse_overpass_payload_rejects_html_and_remarks():
    from app.services.osm_validate import parse_overpass_payload

    assert parse_overpass_payload({"elements": [{"tags": {"harbour": "yes"}}]}) == [
        {"tags": {"harbour": "yes"}},
    ]
    assert parse_overpass_payload({"elements": []}) == []
    try:
        parse_overpass_payload("<html>Error</html>")
        raise AssertionError("HTML must be rejected")
    except ValueError:
        pass
    try:
        parse_overpass_payload({"remark": "runtime error: open64", "elements": []})
        raise AssertionError("remark error must be rejected")
    except ValueError:
        pass
    try:
        parse_overpass_payload({"version": 0.6})
        raise AssertionError("missing elements must be rejected")
    except ValueError:
        pass


def test_overpass_endpoints_are_global_only():
    from app.services.osm_validate import OVERPASS_ENDPOINTS

    joined = " ".join(OVERPASS_ENDPOINTS)
    assert "maps.vk.com" in joined
    for regional in (
        "overpass.osm.ch",
        "overpass.maprva.org",
        "overpass.osm.lat",
        "ovp.dresel.systems",
        "overpass-ber.bbbike.org",
    ):
        assert regional not in joined
