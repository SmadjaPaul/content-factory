"""Service d'ingestion : upload direct, vérification par hash, proxies, provenance."""

import hashlib
import shutil
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator, Mapping

from .authz import AccessControl
from .config import Settings
from .errors import IntegrityError, InvalidRequest, NotFound
from .media import MediaInfo
from .models import Actor, Asset, row_to_asset
from .signing import SignedUrl, mint
from .storage import (ObjectStore, PREFIX_ORIGINALS, PREFIX_PROXIES, PREFIX_THUMBNAILS,
                     object_key, temp_part_key)
from .store import MetadataStore

READ_CHUNK = 1 << 20


class IngestionService:
    """Ingestion des rushes : stockage objet immuable, proxies et traçabilité."""

    def __init__(self, *, store: MetadataStore, objects: ObjectStore, media: Any,
                 authz: AccessControl, settings: Settings, clock=time.time) -> None:
        self._store = store
        self._objects = objects
        self._media = media
        self._authz = authz
        self._settings = settings
        self._clock = clock

    def begin_upload(self, actor: Actor, *, workspace_id: str, filename: str, declared_size: int,
                     production_id: str | None = None, mime_type: str | None = None,
                     sha256: str | None = None) -> dict[str, Any]:
        """Ouvre une session d'upload direct et renvoie les consignes de partie."""
        self._authz.require(actor, "asset.upload", workspace_id=workspace_id)
        self._authz.assert_production(actor, production_id)
        if declared_size <= 0:
            raise InvalidRequest("taille déclarée invalide")
        now = self._clock()
        session_id = str(uuid.uuid4())
        self._store.insert("upload_sessions", {
            "id": session_id, "workspace_id": workspace_id, "production_id": production_id,
            "filename": Path(filename).name, "declared_size": int(declared_size),
            "declared_sha256": (sha256 or "").lower() or None, "mime_type": mime_type,
            "status": "pending", "received_bytes": 0, "parts": [], "error": None,
            "actor_subject": actor.subject, "asset_id": None,
            "created_at": now, "updated_at": now})
        return {"session_id": session_id, "part_size": self._settings.upload_part_size,
                "received_bytes": 0, "parts": []}

    def upload_part(self, actor: Actor, session_id: str, part_number: int,
                    data: bytes) -> dict[str, Any]:
        """Enregistre une partie ; l'opération est rejouable (reprise après échec)."""
        session = self._session(session_id)
        self._authz.require(actor, "asset.upload", workspace_id=session["workspace_id"])
        if session["status"] in ("completed", "aborted"):
            raise InvalidRequest(f"session {session_id} fermée ({session['status']})")
        if part_number < 1:
            raise InvalidRequest("numéro de partie invalide")
        stat = self._objects.put(temp_part_key(session_id, part_number), data,
                                 content_type=session["mime_type"])
        parts = {int(part["number"]): dict(part) for part in session["parts"]}
        parts[part_number] = {"number": part_number, "size": stat.size}
        ordered = [parts[number] for number in sorted(parts)]
        received = sum(int(part["size"]) for part in ordered)
        self._store.update("upload_sessions", session_id, {
            "parts": ordered, "received_bytes": received, "status": "uploading",
            "updated_at": self._clock()})
        return {"session_id": session_id, "received_bytes": received,
                "parts": [part["number"] for part in ordered]}

    def abort_upload(self, actor: Actor, session_id: str) -> None:
        """Annule une session et supprime les parties temporaires."""
        session = self._session(session_id)
        self._authz.require(actor, "asset.upload", workspace_id=session["workspace_id"])
        self._drop_parts(session)
        self._store.update("upload_sessions", session_id,
                           {"status": "aborted", "updated_at": self._clock()})

    def complete_upload(self, actor: Actor, session_id: str, *, sha256: str | None = None,
                        extra_provenance: Mapping[str, Any] | None = None) -> Asset:
        """Finalise l'upload : hash, analyse, proxy, vignette et provenance."""
        session = self._session(session_id)
        self._authz.require(actor, "asset.upload", workspace_id=session["workspace_id"])
        if session["status"] == "completed" and session["asset_id"]:
            return row_to_asset(self._store.get("assets", session["asset_id"]) or {})
        parts = sorted(session["parts"], key=lambda part: int(part["number"]))
        if not parts:
            raise InvalidRequest("aucune partie reçue")
        if [int(part["number"]) for part in parts] != list(range(1, len(parts) + 1)):
            raise InvalidRequest("parties manquantes : upload incomplet")
        total = sum(int(part["size"]) for part in parts)
        if session["declared_size"] and total != session["declared_size"]:
            raise InvalidRequest(f"taille reçue ({total}) différente de la taille déclarée "
                                 f"({session['declared_size']})")
        asset_id = str(uuid.uuid4())
        key = object_key(PREFIX_ORIGINALS, session["workspace_id"], asset_id, session["filename"])
        digest = hashlib.sha256()

        def stream() -> Iterator[bytes]:
            for part in parts:
                with self._objects.open(temp_part_key(session_id, int(part["number"]))) as fh:
                    for chunk in iter(lambda: fh.read(READ_CHUNK), b""):
                        digest.update(chunk)
                        yield chunk

        self._objects.put(key, stream(), content_type=session["mime_type"])
        computed = digest.hexdigest()
        declared = (sha256 or session["declared_sha256"] or "").lower() or None
        if declared and declared != computed:
            self._objects.delete(key)
            self._fail(session, "sha256 différent du hash déclaré")
            raise IntegrityError("SHA-256 reçu différent du SHA-256 déclaré")
        try:
            info, proxy_bytes, thumbnail_bytes = self._derive(key, session["filename"])
        except InvalidRequest as exc:
            self._fail(session, str(exc))
            raise
        now = self._clock()
        provenance: dict[str, Any] = {
            "source": "upload-direct", "actor": actor.subject, "filename": session["filename"],
            "declared_sha256": declared, "parts": len(parts), "session_id": session_id}
        provenance.update(dict(extra_provenance or {}))
        original = Asset(
            id=asset_id, workspace_id=session["workspace_id"], kind="original",
            production_id=session["production_id"], name=session["filename"],
            bucket=self._objects.bucket, storage_key=key, sha256=computed, size_bytes=total,
            mime_type=session["mime_type"], duration_ms=info.duration_ms, codec=info.codec,
            width=info.width, height=info.height, status="ready", provenance=provenance,
            source_session_id=session_id, actor_subject=actor.subject, created_at=now)
        self._store.insert("assets", asdict(original))
        self._register_children(original, info, proxy_bytes, thumbnail_bytes, actor, now)
        self._drop_parts(session)
        self._store.update("upload_sessions", session_id,
                           {"status": "completed", "asset_id": asset_id, "updated_at": now})
        return original

    def get_asset(self, actor: Actor, asset_id: str) -> Asset:
        """Retourne un asset si l'acteur a le droit de lecture sur son workspace."""
        row = self._store.get("assets", asset_id)
        if row is None:
            raise NotFound(f"asset inconnu : {asset_id}")
        asset = row_to_asset(row)
        self._authz.require(actor, "asset.read", workspace_id=asset.workspace_id)
        if asset.status in ("deleted", "purged"):
            raise NotFound(f"asset inconnu : {asset_id}")
        return asset

    def list_assets(self, actor: Actor, *, workspace_id: str,
                    production_id: str | None = None) -> list[Asset]:
        """Liste les assets d'un workspace (cloisonnement obligatoire)."""
        self._authz.require(actor, "asset.read", workspace_id=workspace_id)
        assets = [row_to_asset(row) for row in self._store.list("assets",
                                                                 workspace_id=workspace_id)]
        if production_id:
            assets = [a for a in assets if a.production_id == production_id]
        return sorted((a for a in assets if a.status == "ready"),
                      key=lambda a: (a.created_at, a.id))

    def signed_url(self, actor: Actor, asset_id: str, *, purpose: str = "proxy",
                   ttl_seconds: int | None = None) -> SignedUrl:
        """Émet une URL signée et limitée dans le temps pour lire un média."""
        asset = self.get_asset(actor, asset_id)
        target = self._resolve_purpose(asset, purpose)
        expires_at = int(self._clock()) + int(ttl_seconds or self._settings.url_ttl_seconds)
        return mint(self._settings.public_base_url, self._settings.require_signing_secret(),
                    asset_id=target.id, workspace_id=target.workspace_id,
                    purpose=target.kind, expires_at=expires_at)

    def delete_asset(self, actor: Actor, asset_id: str, *, reason: str) -> Asset:
        """Suppression contrôlée : asset marqué, objets purgés après rétention."""
        asset = self.get_asset(actor, asset_id)
        self._authz.require(actor, "asset.delete", workspace_id=asset.workspace_id)
        if not (reason or "").strip():
            raise InvalidRequest("motif de suppression obligatoire")
        now = self._clock()
        provenance = {**asset.provenance, "deleted_by": actor.subject}
        for target in [asset] + self._children(asset.id):
            self._store.update("assets", target.id, {
                "status": "deleted", "deleted_at": now, "delete_reason": reason.strip(),
                "provenance": provenance})
        return row_to_asset(self._store.get("assets", asset.id) or {})

    def _session(self, session_id: str) -> dict[str, Any]:
        row = self._store.get("upload_sessions", session_id)
        if row is None:
            raise NotFound(f"session d'upload inconnue : {session_id}")
        return row

    def _fail(self, session: dict[str, Any], message: str) -> None:
        self._store.update("upload_sessions", session["id"],
                           {"status": "failed", "error": message, "updated_at": self._clock()})

    def _children(self, asset_id: str) -> list[Asset]:
        return [row_to_asset(row) for row in self._store.list("assets",
                                                               parent_asset_id=asset_id)]

    def _resolve_purpose(self, asset: Asset, purpose: str) -> Asset:
        if purpose == asset.kind:
            return asset
        for child in self._children(asset.id):
            if child.kind == purpose and child.status == "ready":
                return child
        raise NotFound(f"aucun média '{purpose}' pour l'asset {asset.id}")

    def _drop_parts(self, session: dict[str, Any]) -> None:
        for part in session["parts"]:
            self._objects.delete(temp_part_key(session["id"], int(part["number"])))

    def _derive(self, key: str, filename: str) -> tuple[MediaInfo, bytes, bytes]:
        """Analyse le média et produit le proxy et la vignette (copie temporaire)."""
        scratch = Path(self._settings.scratch_dir) / f"{uuid.uuid4().hex}{Path(filename).suffix}"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._objects.open(key) as source, scratch.open("wb") as target:
                shutil.copyfileobj(source, target)
            info = self._media.probe(scratch)
            proxy_path = scratch.with_name(scratch.stem + "-proxy.mp4")
            thumb_path = scratch.with_name(scratch.stem + "-thumb.jpg")
            self._media.make_proxy(scratch, proxy_path)
            self._media.make_thumbnail(scratch, thumb_path)
            return info, proxy_path.read_bytes(), thumb_path.read_bytes()
        finally:
            scratch.unlink(missing_ok=True)

    def _register_children(self, original: Asset, info: MediaInfo, proxy_bytes: bytes,
                           thumbnail_bytes: bytes, actor: Actor, now: float) -> None:
        """Enregistre proxy et vignette comme assets enfants de l'original."""
        for kind, prefix, suffix, payload, mime_type in (
                ("proxy", PREFIX_PROXIES, "proxy.mp4", proxy_bytes, "video/mp4"),
                ("thumbnail", PREFIX_THUMBNAILS, "thumb.jpg", thumbnail_bytes, "image/jpeg")):
            key = object_key(prefix, original.workspace_id, original.id, suffix)
            self._objects.put(key, payload, content_type=mime_type)
            child = Asset(
                id=str(uuid.uuid4()), workspace_id=original.workspace_id, kind=kind,
                production_id=original.production_id, bucket=original.bucket,
                name=f"{original.name}.{suffix}", storage_key=key, status="ready",
                sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload),
                mime_type=mime_type, duration_ms=info.duration_ms if kind == "proxy" else None,
                codec=info.codec if kind == "proxy" else None, width=info.width,
                height=info.height, provenance={"source": "derived", "of": original.id},
                parent_asset_id=original.id, source_session_id=original.source_session_id,
                actor_subject=actor.subject, created_at=now)
            self._store.insert("assets", asdict(child))
