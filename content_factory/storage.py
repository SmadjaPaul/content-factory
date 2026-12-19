"""Stockage objet : port commun et implémentation locale (cache ZFS en cible)."""

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, ContextManager, Iterable, Iterator, Protocol

from .errors import InvalidRequest, NotFound

PREFIX_ORIGINALS = "originals/"
PREFIX_PROXIES = "proxies/"
PREFIX_THUMBNAILS = "thumbnails/"
PREFIX_RENDERS = "renders/"
PREFIX_TEMP = "tmp/"
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ObjectStat:
    """Métadonnées d'un objet stocké."""

    key: str
    size: int
    content_type: str | None = None
    sha256: str | None = None
    last_modified: float = 0.0


class ObjectStore(Protocol):
    """Port de stockage objet (implémentations : local/ZFS, R2)."""

    bucket: str

    def put(self, key: str, data: bytes | Iterable[bytes],
            *, content_type: str | None = None) -> ObjectStat: ...
    def open(self, key: str) -> ContextManager[BinaryIO]: ...
    def stat(self, key: str) -> ObjectStat: ...
    def delete(self, key: str) -> None: ...
    def list(self, prefix: str) -> Iterator[ObjectStat]: ...


def safe_name(name: str) -> str:
    """Nom de fichier sans caractère de chemin (empêche la traversée)."""
    return _UNSAFE_NAME.sub("_", Path(name).name).strip("._") or "media"


def object_key(prefix: str, workspace_id: str, *parts: str) -> str:
    """Clé d'objet : préfixe d'usage, workspace, puis segments assainis."""
    return "/".join([prefix, workspace_id, *(safe_name(part) for part in parts)])


def temp_part_key(session_id: str, part_number: int) -> str:
    """Clé d'une partie d'upload (temporaire, purgée par la rétention)."""
    return f"{PREFIX_TEMP}{session_id}/part-{part_number:05d}"


class LocalObjectStore:
    """Stockage objet sur disque (cache ZFS en production, tests en local)."""

    bucket = "local"

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        if key.startswith("/") or ".." in Path(key).parts:
            raise InvalidRequest(f"clé d'objet invalide : {key!r}")
        return self._root / key

    def _meta_path(self, key: str) -> Path:
        path = self._path(key)
        return path.with_name(path.name + ".cfmeta")

    def put(self, key: str, data: bytes | Iterable[bytes],
            *, content_type: str | None = None) -> ObjectStat:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        chunks: Iterable[bytes] = (data,) if isinstance(data, (bytes, bytearray)) else data
        with path.open("wb") as handle:
            for chunk in chunks:
                handle.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        sidecar = {"content_type": content_type, "sha256": digest.hexdigest()}
        self._meta_path(key).write_text(json.dumps(sidecar), encoding="utf-8")
        return ObjectStat(key, size, content_type, digest.hexdigest(), path.stat().st_mtime)

    @contextmanager
    def open(self, key: str) -> Iterator[BinaryIO]:
        path = self._path(key)
        if not path.exists():
            raise NotFound(f"objet introuvable : {key}")
        with path.open("rb") as handle:
            yield handle

    def stat(self, key: str) -> ObjectStat:
        path = self._path(key)
        if not path.exists():
            raise NotFound(f"objet introuvable : {key}")
        sidecar = self._meta_path(key)
        meta = json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.exists() else {}
        return ObjectStat(key, path.stat().st_size, meta.get("content_type"),
                          meta.get("sha256"), path.stat().st_mtime)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)
        self._meta_path(key).unlink(missing_ok=True)

    def list(self, prefix: str) -> Iterator[ObjectStat]:
        if not self._root.exists():
            return
        for path in sorted(self._root.rglob("*")):
            if path.is_file() and not path.name.endswith(".cfmeta"):
                key = path.relative_to(self._root).as_posix()
                if key.startswith(prefix):
                    yield self.stat(key)
