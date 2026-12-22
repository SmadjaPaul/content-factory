"""Fakes et fabriques partagés par les tests."""

import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any, Iterator, Mapping

from content_factory.authz import AccessControl
from content_factory.config import Settings
from content_factory.ingestion import IngestionService
from content_factory.media import MediaInfo
from content_factory.models import Actor
from content_factory.storage import LocalObjectStore
from content_factory.store import MemoryMetadataStore

WORKSPACE_A = "11111111-1111-4111-8111-111111111111"
WORKSPACE_B = "22222222-2222-4222-8222-222222222222"
PRODUCTION_A = "33333333-3333-4333-8333-333333333333"
SECRET = b"secret-de-signature-de-test-32-octets-minimum"
EPOCH = 1_700_000_000.0


class Clock:
    """Horloge contrôlable pour tester expiration et rétention."""

    def __init__(self, now: float = EPOCH) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class StorageCase(unittest.TestCase):
    """Base des tests : magasin mémoire, stockage local temporaire, horloge."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.store, self.clock = MemoryMetadataStore(), Clock()
        self.objects = LocalObjectStore(self.tmp_path / "objects")
        self.settings = make_settings(self.tmp_path)


class FakeMediaToolchain:
    """Outil média simulé : aucun binaire externe n'est requis."""

    def __init__(self, info: MediaInfo | None = None) -> None:
        self.info = info or MediaInfo(duration_ms=300_000, codec="h264", width=1920,
                                      height=1080, fps=25.0, container="mov,mp4,m4a")
        self.calls: list[str] = []

    def probe(self, path: Path) -> MediaInfo:
        self.calls.append("probe")
        return self.info

    def make_proxy(self, source: Path, target: Path, *, width: int = 1280) -> None:
        self.calls.append("proxy")
        target.write_bytes(b"PROXY" + source.read_bytes()[:16])

    def make_thumbnail(self, source: Path, target: Path, *, at_seconds: float = 1.0) -> None:
        self.calls.append("thumbnail")
        target.write_bytes(b"THUMB")


class FakeImmichClient:
    """Client Immich simulé qui trace les appels interdits (listage global)."""

    def __init__(self, albums: Mapping[str, Any] | None = None,
                 assets: Mapping[str, Any] | None = None,
                 payloads: Mapping[str, bytes] | None = None) -> None:
        self.albums, self.assets = dict(albums or {}), dict(assets or {})
        self.payloads, self.calls = dict(payloads or {}), []

    def get_album(self, album_id: str) -> Mapping[str, Any]:
        self.calls.append(f"get_album:{album_id}")
        return self.albums[album_id]

    def get_asset(self, asset_id: str) -> Mapping[str, Any]:
        self.calls.append(f"get_asset:{asset_id}")
        return self.assets[asset_id]

    def download(self, asset_id: str) -> Iterator[bytes]:
        self.calls.append(f"download:{asset_id}")
        yield self.payloads[asset_id]

    def list_all_assets(self) -> list[str]:
        """Interdit par construction : le service ne doit jamais l'appeler."""
        self.calls.append("list_all_assets")
        return list(self.assets)


def seed_workspace(store: MemoryMetadataStore, *, workspace_id: str, subject: str,
                   role: str = "editor", production_id: str | None = None) -> Actor:
    """Crée workspace, appartenance (et production optionnelle)."""
    store.insert("workspaces", {"id": workspace_id, "name": f"ws-{workspace_id[:4]}",
                                "created_at": EPOCH})
    store.insert("workspace_members", {"id": str(uuid.uuid4()), "workspace_id": workspace_id,
                                       "subject": subject, "role": role, "created_at": EPOCH})
    if production_id:
        store.insert("productions", {"id": production_id, "workspace_id": workspace_id,
                                     "name": "Production A", "created_at": EPOCH})
    return Actor(subject=subject, display_name=subject.split("@")[0])


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Configuration de test (stockage local, scratch isolé, secret connu)."""
    defaults = {"local_root": Path(tmp_path) / "objects", "scratch_dir": Path(tmp_path) / "scratch",
                "public_base_url": "https://media.example.org", "signing_secret": SECRET,
                "url_ttl_seconds": 60, "upload_part_size": 16, "temp_retention_hours": 24,
                "deleted_asset_retention_days": 30}
    return Settings(**{**defaults, **overrides})


def make_ingestion(store: MemoryMetadataStore, objects: LocalObjectStore,
                    media: FakeMediaToolchain, settings: Settings, clock: Any = None,
                    authz: AccessControl | None = None) -> IngestionService:
    """Service d'ingestion complet sur magasin mémoire et stockage local."""
    return IngestionService(store=store, objects=objects, media=media,
                            authz=authz or AccessControl(store), settings=settings,
                            clock=clock or Clock())


def montage(state: Any, workspace_id: str, production_id: str, document: Mapping[str, Any]) -> dict[str, Any]:
    """Copie d'un document de montage rattachée à une production, sources enregistrées.

    Les identifiants d'assets dérivent du workspace : deux appels donnent le
    même document, et deux workspaces n'ont aucun asset commun.
    """
    copie = json.loads(json.dumps(document))
    copie["production_id"] = production_id
    for source in copie["sources"]:
        origine = f"{workspace_id}/{source['media_asset_id']}"
        source["media_asset_id"] = "asset_" + hashlib.sha256(origine.encode()).hexdigest()[:32]
        source["object_ref"]["key"] = f"originals/{workspace_id}/{source['id']}"
        state.put("MediaAsset", {"id": source["media_asset_id"], "workspace_id": workspace_id,
                                 "object_ref": dict(source["object_ref"])})
    return copie


def chunks(payload: bytes, size: int) -> list[bytes]:
    """Découpe un payload en parties numérotées à partir de 1."""
    return [payload[index: index + size] for index in range(0, len(payload), size)]
