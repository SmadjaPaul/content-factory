"""Cycle de vie d'une production : étapes, transitions et rôles autorisés.

    draft → ingest → analysis → edit → review → approved → published
      ↘          ↘          ↘       ↘        ↘          ↘
                                failed (reprise possible)

`published` est terminal. `failed` peut être repris vers `draft` ou `ingest`.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from .entities import utcnow_iso
from .errors import PermissionDenied, TransitionError

STAGES = ("draft", "ingest", "analysis", "edit", "review", "approved", "published", "failed")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"ingest", "failed"}),
    "ingest": frozenset({"analysis", "failed"}),
    "analysis": frozenset({"edit", "failed"}),
    "edit": frozenset({"review", "failed"}),
    "review": frozenset({"edit", "approved", "failed"}),
    "approved": frozenset({"published", "edit", "failed"}),
    "published": frozenset(),
    "failed": frozenset({"draft", "ingest"}),
}

#: Rôles autorisés pour chaque transition (le rôle `owner` est toujours admis).
_EDITEUR = frozenset({"owner", "editor"})
TRANSITION_ROLES: dict[tuple[str, str], frozenset[str]] = {
    ("draft", "ingest"): _EDITEUR, ("ingest", "analysis"): _EDITEUR,
    ("analysis", "edit"): _EDITEUR, ("edit", "review"): _EDITEUR,
    ("review", "edit"): _EDITEUR, ("approved", "edit"): _EDITEUR,
    ("failed", "draft"): _EDITEUR, ("failed", "ingest"): _EDITEUR,
    ("review", "approved"): frozenset({"owner", "reviewer"}),
    ("approved", "published"): frozenset({"owner", "publisher"}),
}

#: Rôles autorisés à signaler un échec.
FAILURE_ROLES = _EDITEUR


def _roles_for(current: str, target: str) -> frozenset[str]:
    if target == "failed":
        return FAILURE_ROLES
    return TRANSITION_ROLES.get((current, target), frozenset())


def transition_production(
    production: Mapping[str, Any],
    to_stage: str,
    *,
    role: str,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """Retourne une nouvelle production à l'étape demandée (l'originale n'est pas modifiée)."""
    current = production["stage"]
    permises = ALLOWED_TRANSITIONS.get(current, frozenset())
    if to_stage not in permises:
        raise TransitionError(f"transition interdite: {current} -> {to_stage} (permises: {sorted(permises)})")
    roles = _roles_for(current, to_stage)
    if role not in roles:
        raise PermissionDenied(f"transition {current} -> {to_stage} réservée aux rôles {sorted(roles)} (rôle courant: {role})")
    return dict(production, stage=to_stage, updated_at=now or utcnow_iso())
