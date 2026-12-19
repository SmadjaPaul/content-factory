"""Sérialisation canonique et empreintes.

Le format de montage doit être **reproductible** : deux exécutions, deux
machines ou deux moteurs doivent produire la même empreinte pour le même
document. Forme canonique : clés triées, séparateurs compacts, UTF-8, aucun
``NaN``/``Infinity``. Empreinte = ``sha256:`` + SHA-256 des octets canoniques.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

DIGEST_PREFIX = "sha256:"


def canonical_json(value: Any) -> str:
    """Sérialise `value` sous forme canonique (texte)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_bytes(value: Any) -> bytes:
    """Sérialise `value` sous forme canonique (octets UTF-8)."""
    return canonical_json(value).encode("utf-8")


def digest(value: Any) -> str:
    """Empreinte SHA-256 de la forme canonique de `value`."""
    return DIGEST_PREFIX + hashlib.sha256(canonical_bytes(value)).hexdigest()
