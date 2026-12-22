"""Politique de rétention : purge des temporaires et des objets supprimés."""

import time

from .config import Settings
from .storage import PREFIX_TEMP, ObjectStore
from .store import MetadataStore


class RetentionService:
    """Nettoyage des temporaires et respect de la rétention des assets."""

    def __init__(self, *, store: MetadataStore, objects: ObjectStore, settings: Settings,
                 clock=time.time) -> None:
        self._store = store
        self._objects = objects
        self._settings = settings
        self._clock = clock

    def purge_temporaries(self) -> dict[str, int]:
        """Supprime les parties d'upload périmées et abandonne les sessions mortes."""
        horizon = self._clock() - self._settings.temp_retention_hours * 3600
        deleted = 0
        for stat in list(self._objects.list(PREFIX_TEMP)):
            if stat.last_modified <= horizon:
                self._objects.delete(stat.key)
                deleted += 1
        aborted = 0
        for row in self._store.list("upload_sessions"):
            stale = row["status"] in ("pending", "uploading", "failed")
            if stale and float(row.get("updated_at") or 0) <= horizon:
                self._store.update("upload_sessions", row["id"],
                                   {"status": "aborted", "updated_at": self._clock()})
                aborted += 1
        return {"objects_deleted": deleted, "sessions_aborted": aborted}

    def purge_deleted_assets(self) -> dict[str, int]:
        """Supprime octets et parole transcrite des assets supprimés, après rétention."""
        horizon = self._clock() - self._settings.deleted_asset_retention_days * 86400
        purged = 0
        for row in self._store.list("assets", status="deleted", kind="original"):
            current = self._store.get("assets", row["id"])
            if current is None or current["status"] != "deleted":
                continue
            if float(current.get("deleted_at") or 0) > horizon:
                continue
            now = self._clock()
            for child in self._store.list("assets", parent_asset_id=current["id"]):
                self._effacer_parole(child["id"])
                self._objects.delete(child["storage_key"])
                self._store.update("assets", child["id"], {"status": "purged",
                                                           "purged_at": now})
            self._effacer_parole(current["id"])
            self._objects.delete(current["storage_key"])
            self._store.update("assets", current["id"],
                               {"status": "purged", "purged_at": now})
            purged += 1
        return {"assets_purged": purged}

    def _effacer_parole(self, asset_id: str) -> None:
        """Vide texte, locuteur et mots des segments ; les timecodes restent."""
        for segment in self._store.list("analysis_segments", asset_id=asset_id):
            if segment.get("text") or segment.get("speaker") or segment.get("words"):
                self._store.update("analysis_segments", segment["id"],
                                   {"text": None, "speaker": None, "words": []})
