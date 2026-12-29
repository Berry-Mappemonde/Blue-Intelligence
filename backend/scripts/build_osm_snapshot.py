#!/usr/bin/env python3
"""Construit le cache Overpass pour les 1169 ports d'entrée.

Réutilise ``overpass_around``. Format identique au cache CI_OSM_CACHE :
    {"version": 1, "ports": {port_id: {"lat": ..., "lon": ..., "elements": [...]}}}
Résumable : saute les ports déjà présents dans le cache avec le même
identifiant et les mêmes coordonnées que ``seed/ports_of_entry.geojson``.
N'utilise pas Mongo. La complétude exige cette identité, pas seulement
1169 entrées avec lat/lon/elements.

Sur une réponse Overpass réussie, stocke les elements (même une liste vide,
car une vraie réponse "rien trouve" est une reponse valide). Sur un echec,
ne stocke rien (le port reste manquant et est retry au prochain lancement).
Arrete de lancer de nouvelles requetes quand le budget est atteint
(verifie APRES avoir acquis le semaphore).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "backend" / "scripts"))

from app.services.osm_validate import overpass_around  # noqa: E402

SEED = REPO / "seed" / "ports_of_entry.geojson"
CONCURRENCY = 3
SAVE_EVERY = 1  # sauvegarde apres chaque port reussi
POLITE_DELAY_S = 0.2  # delai poli apres chaque requete Overpass
RETRY_PASSES = 2  # relance les ports en echec tant que le budget reste


def load_ports() -> list[dict]:
    data = json.loads(SEED.read_text(encoding="utf-8"))
    feats = data["features"]
    ports = []
    for f in feats:
        p = f.get("properties") or {}
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if len(coords) != 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        pid = str(p.get("id") or "").strip()
        name = str(p.get("name") or "").strip()
        if not pid or not name:
            continue
        ports.append(
            {
                "_id": pid,
                "name": name,
                "lat": lat,
                "lon": lon,
            }
        )
    return ports


def _load_cache(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    ports = data.get("ports") if isinstance(data, dict) else None
    return ports if isinstance(ports, dict) else {}


def _save_cache(path: Path, ports: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "ports": ports}, ensure_ascii=False),
        encoding="utf-8",
    )


def _cached_entry(ports: dict, port: dict) -> dict | None:
    hit = ports.get(str(port["_id"]))
    if not isinstance(hit, dict):
        return None
    if hit.get("lat") != port.get("lat") or hit.get("lon") != port.get("lon"):
        return None
    if not isinstance(hit.get("elements"), list):
        return None
    return hit


def seed_identity_errors(cache: dict, ports: list[dict]) -> list[str]:
    """Écarts d'identité entre le cache et les ports du seed.

    Un cache restauré (y compris via restore-keys) ne passe que si chaque
    port du seed a une entrée au même ``_id``, avec les mêmes lat/lon et
    une liste ``elements``. Compter 1169 entrées quelconques ne suffit pas.
    """
    errors: list[str] = []
    for port in ports:
        pid = str(port["_id"])
        hit = cache.get(pid)
        if not isinstance(hit, dict):
            errors.append(f"{pid}: absent du cache")
            continue
        if hit.get("lat") != port.get("lat") or hit.get("lon") != port.get("lon"):
            errors.append(
                f"{pid}: coords cache ({hit.get('lat')}, {hit.get('lon')}) "
                f"!= seed ({port.get('lat')}, {port.get('lon')})"
            )
            continue
        if not isinstance(hit.get("elements"), list):
            errors.append(f"{pid}: elements absents ou invalides")
    return errors


def cache_matches_seed(cache: dict, ports: list[dict] | None = None) -> bool:
    ports = load_ports() if ports is None else ports
    return not seed_identity_errors(cache, ports)


async def _validate_port(
    port: dict,
    sem: asyncio.Semaphore,
    ports: dict,
    stats: dict,
    budget_s: int,
    t0: float,
    budget_state: dict,
    lock: asyncio.Lock,
    cache_path: Path,
) -> None:
    pid = str(port["_id"])
    cached = _cached_entry(ports, port)
    try:
        if cached is None:
            async with sem:
                # Verification du budget APRES avoir acquis le semaphore,
                # sinon toutes les coroutines passent le check a t=0.
                if budget_state["stopped"] or time.time() - t0 >= budget_s:
                    budget_state["stopped"] = True
                    stats["budget_stopped"] += 1
                    return
                elements = await overpass_around(port["lat"], port["lon"])
                await asyncio.sleep(POLITE_DELAY_S)
            # Reponse reussie (meme elements == []) : on stocke.
            async with lock:
                ports[pid] = {
                    "lat": port.get("lat"),
                    "lon": port.get("lon"),
                    "elements": elements,
                }
                stats["checked"] += 1
                status = f"OK ({len(elements)} elements)"
                done = stats["checked"] + stats["cache"] + stats["budget_stopped"]
                if stats["checked"] % SAVE_EVERY == 0:
                    _save_cache(cache_path, ports)
        else:
            elements = cached["elements"]
            async with lock:
                stats["cache"] += 1
                status = f"cache ({len(elements)} elements)"
                done = stats["checked"] + stats["cache"] + stats["budget_stopped"]
        print(f"[{done}] {port['name']}: {status}", flush=True)
    except Exception as exc:
        async with lock:
            stats["failed"] += 1
            done = stats["checked"] + stats["cache"] + stats["budget_stopped"]
        print(
            f"[{done}] {port['name']}: FAIL {type(exc).__name__}: {exc}",
            flush=True,
        )


async def main(cache_path: Path, budget_s: int) -> int:
    ports = load_ports()
    cache = _load_cache(cache_path)
    todo = [p for p in ports if _cached_entry(cache, p) is None]
    print(
        f"{len(ports)} ports au total, {len(todo)} restants a interroger",
        flush=True,
    )
    if not todo:
        errors = seed_identity_errors(cache, ports)
        if not errors:
            print(f"cache Overpass complet {len(ports)}/{len(ports)}", flush=True)
            return 0
        print(
            f"cache Overpass identite invalide {len(ports) - len(errors)}/{len(ports)}",
            flush=True,
        )
        for line in errors[:8]:
            print(f"  {line}", flush=True)
        return 2

    sem = asyncio.Semaphore(CONCURRENCY)
    lock = asyncio.Lock()
    stats = {"checked": 0, "failed": 0, "cache": 0, "budget_stopped": 0}
    budget_state = {"stopped": False}
    t0 = time.time()

    for pass_n in range(1, RETRY_PASSES + 1):
        todo = [p for p in ports if _cached_entry(cache, p) is None]
        if not todo or budget_state["stopped"]:
            break
        if pass_n > 1:
            print(
                f"passe {pass_n}: {len(todo)} ports encore absents, nouvel essai",
                flush=True,
            )
        await asyncio.gather(*[
            _validate_port(
                port, sem, cache, stats, budget_s, t0, budget_state, lock, cache_path
            )
            for port in todo
        ])
        _save_cache(cache_path, cache)

    errors = seed_identity_errors(cache, ports)
    matched = len(ports) - len(errors)
    print(
        f"Termine: {matched}/{len(ports)} ports du seed dans {cache_path}",
        flush=True,
    )
    if budget_state["stopped"]:
        print(
            f"budget de {budget_s}s atteint: arret propre (code 2)",
            flush=True,
        )
        return 2
    if errors:
        print(
            f"cache Overpass incomplet {matched}/{len(ports)}",
            flush=True,
        )
        for line in errors[:8]:
            print(f"  {line}", flush=True)
        return 2
    return 0


def check_cache(cache_path: Path) -> int:
    """Vérifie l'identité du cache contre le seed, sans réseau."""
    ports = load_ports()
    if not cache_path.is_file():
        print("cache Overpass absent ou illisible", flush=True)
        return 1
    cache = _load_cache(cache_path)
    errors = seed_identity_errors(cache, ports)
    if errors:
        print(
            f"cache Overpass identite invalide "
            f"{len(ports) - len(errors)}/{len(ports)} : "
            "relancer le job, il reprend où il s'est arrêté",
            flush=True,
        )
        for line in errors[:8]:
            print(f"  {line}", flush=True)
        return 1
    print(f"cache Overpass complet {len(ports)}/{len(ports)} (identite seed)", flush=True)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Construire le cache Overpass OSM")
    parser.add_argument(
        "--cache",
        required=True,
        help="Chemin du fichier cache JSON (format version 1)",
    )
    parser.add_argument(
        "--budget-s",
        type=int,
        default=6600,
        help="Budget temps en secondes pour les requetes Overpass",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Verifier l'identite du cache contre le seed, sans Overpass",
    )
    args = parser.parse_args()
    try:
        if args.check_only:
            rc = check_cache(Path(args.cache))
        else:
            rc = asyncio.run(main(Path(args.cache), args.budget_s))
    except Exception as exc:
        print(f"build_osm_snapshot: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(rc)
