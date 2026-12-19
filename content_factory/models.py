"""Objets du domaine : métadonnées et références d'objets uniquement."""

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class Actor:
    """Utilisateur authentifié : le sujet OIDC est l'identité."""

    subject: str
    display_name: str = ""


@dataclass(frozen=True)
class Asset:
    """Un média référencé : les octets vivent dans le stockage objet."""

    id: str
    workspace_id: str
    production_id: str | None
    kind: str
    name: str
    bucket: str
    storage_key: str
    sha256: str | None
    size_bytes: int
    mime_type: str | None
    duration_ms: int | None
    codec: str | None
    width: int | None
    height: int | None
    status: str
    provenance: dict[str, Any] = field(default_factory=dict)
    parent_asset_id: str | None = None
    source_session_id: str | None = None
    actor_subject: str | None = None
    created_at: float = 0.0
    deleted_at: float | None = None
    delete_reason: str | None = None
    purged_at: float | None = None


def row_to_asset(row: Mapping[str, Any]) -> Asset:
    """Construit un asset depuis une ligne de métadonnées (champs connus seulement)."""
    names = set(Asset.__dataclass_fields__)
    return Asset(**{key: value for key, value in row.items() if key in names})
