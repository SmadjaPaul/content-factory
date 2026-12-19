"""Configuration du service, lue dans l'environnement (préfixe ``CF_``)."""

import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping

from .errors import InvalidRequest

ENV_PREFIX = "CF_"
_TYPES: dict[str, Any] = {"str": str, "int": int, "Path": Path,
                          "bytes": lambda raw: raw.encode("utf-8")}


@dataclass(frozen=True)
class Settings:
    """Paramètres d'exécution de la Content Factory."""

    object_storage: str = "local"
    local_root: Path = Path("/var/lib/content-factory/objects")
    scratch_dir: Path = Path("/var/lib/content-factory/scratch")
    public_base_url: str = "http://localhost:8000"
    r2_bucket: str = ""
    r2_endpoint: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    signing_secret: bytes = b""
    url_ttl_seconds: int = 900
    upload_part_size: int = 8 * 1024 * 1024
    temp_retention_hours: int = 24
    deleted_asset_retention_days: int = 30
    immich_base_url: str = ""
    immich_api_key: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """Construit la configuration depuis l'environnement (préfixe ``CF_``)."""
        env = os.environ if env is None else env
        values: dict[str, Any] = {}
        for spec in fields(cls):
            raw = env.get(ENV_PREFIX + spec.name.upper())
            if raw is None:
                continue
            name = spec.type.__name__
            if name not in _TYPES:
                raise InvalidRequest(f"type de configuration inconnu : {name}")
            values[spec.name] = _TYPES[name](raw)
        if values.get("object_storage", "local") not in ("local", "r2"):
            raise InvalidRequest("CF_OBJECT_STORAGE doit valoir 'local' ou 'r2'")
        return cls(**values)

    def require_signing_secret(self) -> bytes:
        """Retourne la clé de signature, refusée si elle est trop faible."""
        if len(self.signing_secret) < 32:
            raise InvalidRequest("CF_SIGNING_SECRET doit contenir au moins 32 octets")
        return self.signing_secret
