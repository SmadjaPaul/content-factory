"""URLs signées à durée limitée (HMAC-SHA256) pour la lecture des médias."""

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import InvalidRequest, PermissionDenied

PURPOSES = ("original", "proxy", "thumbnail")


@dataclass(frozen=True)
class SignedUrl:
    """URL signée et échéance associée."""

    url: str
    expires_at: int
    purpose: str
    asset_id: str
    workspace_id: str


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _sign(secret: bytes, body: str) -> str:
    return _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())


def mint(base_url: str, secret: bytes, *, asset_id: str, workspace_id: str, purpose: str,
         expires_at: int) -> SignedUrl:
    """Émet une URL signée pour l'asset donné."""
    if purpose not in PURPOSES:
        raise InvalidRequest(f"usage inconnu : {purpose}")
    payload = {"a": asset_id, "w": workspace_id, "p": purpose, "e": int(expires_at)}
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return SignedUrl(url=f"{base_url.rstrip('/')}/media/{body}.{_sign(secret, body)}",
                     expires_at=int(expires_at), purpose=purpose, asset_id=asset_id,
                     workspace_id=workspace_id)


def verify(secret: bytes, token: str, *, now: float) -> Mapping[str, Any]:
    """Vérifie un jeton signé et renvoie sa charge utile."""
    body, _, signature = token.partition(".")
    if not body or not signature:
        raise InvalidRequest("jeton signé mal formé")
    if not hmac.compare_digest(_sign(secret, body), signature):
        raise PermissionDenied("signature invalide")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError) as exc:
        raise InvalidRequest("jeton signé illisible") from exc
    if int(payload.get("e", 0)) <= now:
        raise InvalidRequest("URL signée expirée")
    return payload
