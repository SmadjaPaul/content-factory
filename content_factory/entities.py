"""Entités métier : le schéma versionné en est la seule source de vérité.

``schemas/v1/entities.schema.json`` décrit les champs et les contraintes de
chaque entité : le code ne les duplique pas. Une entité est un dictionnaire
validé à la création (:func:`make_entity`) et jamais modifié sur place ; un
changement d'état produit une nouvelle version. Règle structurante :
**aucun média binaire en base** — métadonnées, empreintes SHA-256 et
références d'objets (``object_ref``) vers le stockage objet (R2/ZFS) seulement.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .errors import InvalidEntity

#: Préfixe d'identifiant par entité (identifiant = préfixe + 32 hexadécimaux).
ENTITY_PREFIXES = {
    "Workspace": "ws", "Membership": "mbr", "Production": "prod", "MediaAsset": "asset",
    "Rendition": "rend", "Task": "task", "Assignment": "assign", "EditSequence": "seq",
    "EditVersion": "ver", "ReviewComment": "cmt", "Approval": "appr", "Publication": "pub",
    "AuditEvent": "audit", "Command": "cmd", "Webhook": "wh", "Event": "evt", "Delegation": "deleg",
}

#: Clés proscrites : un média binaire ne doit jamais arriver en base.
BINARY_KEYS = frozenset({"data", "bytes", "binary", "blob", "content", "base64", "media_bytes"})


def new_id(kind: str) -> str:
    """Identifiant préfixé et aléatoire (32 hexadécimaux)."""
    prefix = ENTITY_PREFIXES.get(kind)
    if prefix is None:
        raise InvalidEntity(f"type d'entité inconnu: {kind!r}")
    return f"{prefix}_{uuid.uuid4().hex}"


def utcnow_iso() -> str:
    """Horodatage ISO 8601 UTC à la milliseconde."""
    return (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def check_no_binary(payload: Any, path: str = "payload") -> None:
    """Refuse tout contenu binaire dans un payload destiné à la base.

    Seules les métadonnées et les références d'objets sont acceptées ; le
    média lui-même reste dans le stockage objet (R2/ZFS).
    """
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if isinstance(key, str) and key.lower() in BINARY_KEYS:
                raise InvalidEntity(f"{path}.{key}: contenu binaire interdit en base")
            check_no_binary(value, f"{path}.{key}")
    elif isinstance(payload, (list, tuple)):
        for index, value in enumerate(payload):
            check_no_binary(value, f"{path}[{index}]")
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        raise InvalidEntity(f"{path}: contenu binaire interdit en base")


def validate_entity(kind: str, instance: Mapping[str, Any]) -> list[str]:
    """Anomalies d'une entité par rapport au schéma versionné (vide si valide)."""
    from .schema import load_schema, validate_instance
    racine = load_schema("entities.schema.json")
    return validate_instance(instance, {"$ref": f"#/$defs/{kind}"}, root=racine)


def make_entity(kind: str, /, **champs: Any) -> dict[str, Any]:
    """Construit une entité validée par le schéma versionné."""
    entite = dict(champs)
    check_no_binary(entite, kind)
    anomalies = validate_entity(kind, entite)
    if anomalies:
        raise InvalidEntity(f"{kind} non conforme:\n- " + "\n- ".join(anomalies))
    return entite


class Store:
    """Stockage en mémoire des entités (sera remplacé par PostgreSQL)."""

    def __init__(self) -> None:
        self._tables: dict[str, dict[str, dict[str, Any]]] = {}
        self._revisions: dict[tuple[str, str], int] = {}

    def put(self, kind: str, entity: Mapping[str, Any]) -> None:
        """Enregistre ou remplace une entité (remplacement = nouvelle version)."""
        self._tables.setdefault(kind, {})[entity["id"]] = dict(entity)
        self._revisions[kind, entity["id"]] = self._revisions.get((kind, entity["id"]), 0) + 1

    def append(self, kind: str, entity: Mapping[str, Any]) -> None:
        """Dépose une entité immuable : refuse d'écraser un identifiant existant."""
        table = self._tables.setdefault(kind, {})
        if entity["id"] in table:
            raise InvalidEntity(f"{kind} {entity['id']} existe déjà : dépôt immuable refusé")
        table[entity["id"]] = dict(entity)
        self._revisions[kind, entity["id"]] = 1

    def get(self, kind: str, entity_id: str) -> Optional[dict[str, Any]]:
        return self._tables.get(kind, {}).get(entity_id)

    def version_of(self, kind: str, entity_id: str) -> Optional[int]:
        """Version d'une ressource : numéro métier d'une ``EditVersion`` (immuable),
        sinon nombre d'écritures de l'entité. ``None`` si elle est inconnue."""
        entite = self.get(kind, entity_id)
        if entite is None:
            return None
        return entite["version"] if kind == "EditVersion" else self._revisions[kind, entity_id]

    def remove(self, kind: str, entity_id: str) -> bool:
        """Supprime une entité ; renvoie ``True`` si elle existait."""
        return self._tables.get(kind, {}).pop(entity_id, None) is not None

    def all(self, kind: str) -> list[dict[str, Any]]:
        return list(self._tables.get(kind, {}).values())

    def find(self, kind: str, **criteres: Any) -> list[dict[str, Any]]:
        return [e for e in self.all(kind) if all(e.get(c) == v for c, v in criteres.items())]

    def role_for(self, workspace_id: str, subject: str) -> Optional[str]:
        memberships = self.find("Membership", workspace_id=workspace_id, subject=subject)
        return memberships[0]["role"] if memberships else None

    def next_version_number(self, edit_sequence_id: str) -> int:
        versions = [e["version"] for e in self.find("EditVersion", edit_sequence_id=edit_sequence_id)]
        return max(versions, default=0) + 1

    def latest_version(self, edit_sequence_id: str) -> Optional[dict[str, Any]]:
        versions = self.find("EditVersion", edit_sequence_id=edit_sequence_id)
        return max(versions, key=lambda e: e["version"]) if versions else None


class AuditLog:
    """Journal d'audit append-only : une entrée par commande exécutée."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def append(self, **champs: Any) -> dict[str, Any]:
        """Dépose un événement d'audit (champs de l'entité AuditEvent)."""
        champs.setdefault("at", utcnow_iso())
        evenement = make_entity("AuditEvent", id=new_id("AuditEvent"), **champs)
        self.events.append(evenement)
        return evenement
