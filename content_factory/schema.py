"""Schémas versionnés et validation (sous-ensemble JSON Schema 2020-12).

Le pod n'embarque aucun validateur tiers et le POC n'a pas droit d'ajouter de
dépendance : on implémente le sous-ensemble réellement utilisé par les schémas
du dépôt (``type``, ``properties``, ``required``, ``additionalProperties``,
``enum``, ``items``, ``minimum``, ``minLength``, ``pattern``, ``format``
date-time, ``$ref``, ``oneOf``). Les schémas vivent dans
``content_factory/schemas/v1/`` : la version est dans le chemin, ce qui permet
de faire cohabiter plusieurs versions pendant une migration.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas" / "v1"
SCHEMA_FILES = ("entities.schema.json", "edit-document.schema.json", "command.schema.json",
                "analysis.schema.json", "editorial.schema.json")

_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, Mapping), "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str), "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "null": lambda v: v is None,
}


@lru_cache(maxsize=None)
def load_schema(name: str) -> dict[str, Any]:
    """Charge un schéma versionné par son nom de fichier."""
    path = SCHEMA_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"schéma introuvable: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve(root: Mapping[str, Any], ref: str) -> Mapping[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"référence de schéma non supportée: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _type_ok(value: Any, expected: Any) -> bool:
    noms = [expected] if isinstance(expected, str) else list(expected)
    return any(_TYPE_CHECKS[nom](value) for nom in noms)


def _is_iso_date_time(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def validate_instance(
    instance: Any,
    schema: Mapping[str, Any],
    *,
    root: Optional[Mapping[str, Any]] = None,
    path: str = "$",
) -> list[str]:
    """Valide une instance et retourne la liste des anomalies (vide si valide)."""
    racine = schema if root is None else root
    if not isinstance(schema, Mapping):
        return [f"{path}: schéma invalide"]
    if "$ref" in schema:
        return validate_instance(instance, _resolve(racine, schema["$ref"]), root=racine, path=path)

    erreurs: list[str] = []
    if "oneOf" in schema:
        candidats = [validate_instance(instance, b, root=racine, path=path) for b in schema["oneOf"]]
        valides = sum(1 for anomalies in candidats if not anomalies)
        if valides != 1:
            erreurs.append(f"{path}: instance conforme à {valides} schéma(s) sur {len(candidats)} (1 attendu)")
            erreurs.extend(min(candidats, key=len)[:3])
        return erreurs

    expected = schema.get("type")
    if expected is not None and not _type_ok(instance, expected):
        return [f"{path}: type {expected!r} attendu, reçu {type(instance).__name__}"]
    if "enum" in schema and instance not in schema["enum"]:
        erreurs.append(f"{path}: valeur hors de l'énumération {schema['enum']!r}")

    if isinstance(instance, Mapping):
        for champ in schema.get("required") or []:
            if champ not in instance:
                erreurs.append(f"{path}: champ obligatoire manquant: {champ}")
        proprietes = schema.get("properties") or {}
        for cle, valeur in instance.items():
            if cle in proprietes:
                erreurs.extend(validate_instance(valeur, proprietes[cle], root=racine, path=f"{path}.{cle}"))
            elif schema.get("additionalProperties", True) is False:
                erreurs.append(f"{path}: champ inconnu: {cle}")

    if isinstance(instance, list) and isinstance(schema.get("items"), Mapping):
        for index, item in enumerate(instance):
            erreurs.extend(validate_instance(item, schema["items"], root=racine, path=f"{path}[{index}]"))

    if isinstance(instance, str):
        minimum = schema.get("minLength")
        if minimum is not None and len(instance) < minimum:
            erreurs.append(f"{path}: longueur minimale {minimum} attendue")
        motif = schema.get("pattern")
        if motif and not re.search(motif, instance):
            erreurs.append(f"{path}: motif {motif!r} non respecté")
        if schema.get("format") == "date-time" and not _is_iso_date_time(instance):
            erreurs.append(f"{path}: horodatage ISO 8601 attendu")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        if minimum is not None and instance < minimum:
            erreurs.append(f"{path}: valeur minimale {minimum} dépassée")
    return erreurs
