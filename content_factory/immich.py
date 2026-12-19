"""Import Immich : sélection explicite et confirmation humaine, jamais de scan global.

Le port ``ImmichClient`` n'expose volontairement aucune méthode de listage
global : seuls un album choisi et des assets choisis sont accessibles.
"""

import hashlib
import time
import uuid
from typing import Any, Iterable, Mapping, Protocol

from .authz import AccessControl
from .errors import ImportNotAuthorized, InvalidRequest
from .ingestion import IngestionService
from .models import Actor, Asset
from .store import MetadataStore


class ImmichClient(Protocol):
    """Accès Immich restreint aux albums et assets explicitement choisis."""

    def get_album(self, album_id: str) -> Mapping[str, Any]: ...

    def get_asset(self, asset_id: str) -> Mapping[str, Any]: ...

    def download(self, asset_id: str) -> Iterable[bytes]: ...


class ImmichImportService:
    """Importe une sélection d'assets ou un album explicitement choisi."""

    def __init__(self, *, store: MetadataStore, authz: AccessControl,
                 ingestion: IngestionService, client: ImmichClient, clock=time.time) -> None:
        self._store = store
        self._authz = authz
        self._ingestion = ingestion
        self._client = client
        self._clock = clock

    def import_selection(self, actor: Actor, *, workspace_id: str, asset_ids: Iterable[str] = (),
                          album_id: str | None = None, production_id: str | None = None,
                          confirm: bool = False) -> list[Asset]:
        """Importe la sélection choisie ; refuse toute importation non confirmée."""
        self._authz.require(actor, "immich.import", workspace_id=workspace_id)
        if not confirm:
            raise ImportNotAuthorized("confirmation humaine explicite requise")
        selected = [str(asset_id) for asset_id in asset_ids]
        if album_id:
            album = self._client.get_album(str(album_id))
            selected.extend(str(asset_id) for asset_id in album.get("assetIds", []))
        selected = list(dict.fromkeys(selected))
        if not selected:
            raise ImportNotAuthorized("sélection explicite requise : ni asset ni album")
        batch_id = str(uuid.uuid4())
        self._store.insert("immich_imports", {
            "id": batch_id, "workspace_id": workspace_id, "production_id": production_id,
            "album_id": album_id, "asset_ids": selected, "requested_by": actor.subject,
            "confirmed": True, "status": "running", "created_at": self._clock(),
            "completed_at": None, "error": None})
        imported: list[Asset] = []
        try:
            for immich_id in selected:
                imported.append(self._import_one(actor, immich_id, album_id, batch_id,
                                                 workspace_id, production_id))
        except Exception as exc:
            self._store.update("immich_imports", batch_id,
                               {"status": "failed", "completed_at": self._clock(),
                                "error": str(exc)})
            raise
        self._store.update("immich_imports", batch_id,
                           {"status": "completed", "completed_at": self._clock()})
        return imported

    def _import_one(self, actor: Actor, immich_id: str, album_id: str | None, batch_id: str,
                    workspace_id: str, production_id: str | None) -> Asset:
        info = self._client.get_asset(immich_id)
        payload = b"".join(self._client.download(immich_id))
        if not payload:
            raise InvalidRequest(f"asset Immich vide : {immich_id}")
        digest = hashlib.sha256(payload).hexdigest()
        ticket = self._ingestion.begin_upload(
            actor, workspace_id=workspace_id, production_id=production_id, sha256=digest,
            filename=str(info.get("originalFileName") or f"{immich_id}.bin"),
            declared_size=len(payload), mime_type=info.get("mimeType") or info.get("type"))
        self._ingestion.upload_part(actor, ticket["session_id"], 1, payload)
        return self._ingestion.complete_upload(
            actor, ticket["session_id"], sha256=digest,
            extra_provenance={"source": "immich", "immich_asset_id": immich_id,
                              "immich_album_id": album_id, "immich_batch_id": batch_id})
