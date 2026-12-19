"""Habilitations par workspace et par production (cf. docs/ingestion-media.md)."""

from .errors import PermissionDenied
from .models import Actor
from .store import MetadataStore

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset({"workspace.read", "asset.read"}),
    "editor": frozenset({"workspace.read", "asset.read", "asset.upload", "asset.delete"}),
    "admin": frozenset({"workspace.read", "asset.read", "asset.upload", "asset.delete",
                        "immich.import"}),
}


class AccessControl:
    """Lecture des appartenances et application des permissions."""

    def __init__(self, store: MetadataStore) -> None:
        self._store = store

    def role(self, actor: Actor, workspace_id: str) -> str | None:
        rows = self._store.list("workspace_members", workspace_id=workspace_id,
                                subject=actor.subject)
        return rows[0]["role"] if rows else None

    def permissions(self, actor: Actor, workspace_id: str) -> frozenset[str]:
        return ROLE_PERMISSIONS.get(self.role(actor, workspace_id) or "", frozenset())

    def require(self, actor: Actor, permission: str, *, workspace_id: str) -> None:
        """Lève ``PermissionDenied`` si l'acteur n'a pas la permission."""
        if permission not in self.permissions(actor, workspace_id):
            raise PermissionDenied(f"permission refusée ({permission}) sur {workspace_id}")

    def workspaces(self, actor: Actor) -> list[str]:
        rows = self._store.list("workspace_members", subject=actor.subject)
        return sorted({str(row["workspace_id"]) for row in rows})

    def assert_production(self, actor: Actor, production_id: str | None) -> None:
        """Vérifie qu'une production appartient à un workspace de l'acteur."""
        if production_id is None:
            return
        row = self._store.get("productions", production_id)
        if row is None or row["workspace_id"] not in self.workspaces(actor):
            raise PermissionDenied(f"production {production_id} hors des workspaces de l'acteur")
