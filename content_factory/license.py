"""Licences et fonctions du moteur de rendu : OSS seul, jamais le cloud.

Le POC n'a pas droit à un quota cloud pour le rendu (règle du dépôt : aucun
achat payant sans besoin prouvé). Le moteur HyperFrames est donc utilisé
**uniquement** dans sa partie open source et self-hosted :

* le CLI open source (`hyperframes render`, `check`, `preview`, `snapshot`) ;
* le format de composition HTML/CSS/JS ;
* le moteur de rendu local (Chromium + FFmpeg) dans le worker conteneurisé.

Les fonctionnalités **Studio / cloud / payantes** (avatar, avatarslip,
Hyperframes Cloud, quotas et crédits HeyGen, rendu distant hébergé) sont
explicitement **hors périmètre** : le code les refuse au lieu de les invoquer
par accident. Le garde-fou est un objet, pas un commentaire : `RendererGate`
refuse toute capacité non listée dans le périmètre OSS.

Guney Motion Kit (recettes d'animation) est **exclu** : son licence est
GPL-3.0, incompatible avec la distribution contemplated du produit sans
revue de compatibilité. Aucune recette n'est donc copiée ni réécrite depuis ce
projet : les transitions et animations du POC sont écrites from scratch dans
le CSS de la composition.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Optional

from .errors import InvalidRequest, PermissionDenied

#: Capacités utilisables : moteur open source, exécuté en local.
OSS_CAPACITIES: frozenset[str] = frozenset({
    "composition-html",
    "composition-css",
    "composition-js",
    "cli-render",
    "cli-check",
    "cli-preview",
    "cli-snapshot",
    "self-hosted-render",
    "ffmpeg-encode",
})

#: Capacités payantes ou dépendantes d'un quota cloud : jamais utilisées.
CLOUD_CAPACITIES: frozenset[str] = frozenset({
    "avatar",
    "avatarslip",
    "hyperframes-cloud",
    "heygen-quota",
    "hosted-render",
    "studio-export",
})

#: Bibliothèques tierces dont l'intégration est exclue (revue de licence).
EXCLUDED_LIBRARIES: Mapping[str, str] = {
    "guney-motion-kit": (
        "GPL-3.0 — licence virale : l'intégration imposerait ses conditions à "
        "l'ensemble du produit. Recettes réécrites from scratch dans le CSS de "
        "la composition. À réexaminer seulement après revue de compatibilité "
        "par Paul."),
}


@dataclass(frozen=True)
class RendererGate:
    """Garde-fou : le moteur n'est appelé que dans son périmètre OSS.

    Le garde-fou est vérifié **avant** l'invocation du moteur : une capacité
    cloud demandée par erreur est refusée sans appel réseau.
    """

    workspace_id: str
    allowed: frozenset[str] = OSS_CAPACITIES
    blocked: frozenset[str] = CLOUD_CAPACITIES

    def check(self, capacity: str) -> None:
        """Refuse toute capacité hors du périmètre OSS."""
        if capacity in self.blocked:
            raise PermissionDenied(
                f"capacité {capacity!r} hors périmètre : le rendu open source self-hosted "
                "ne consomme aucun quota cloud (Studio/HeyGen)")
        if capacity not in self.allowed:
            raise InvalidRequest(f"capacité {capacity!r} inconnue du moteur de rendu")

    def require_oss_only(self, capacities: Iterable[str]) -> None:
        """Vérifie un ensemble de capacités avant un rendu."""
        for capacity in capacities:
            self.check(capacity)

    def to_dict(self) -> dict[str, object]:
        """Forme sérialisable du garde-fou (aucun secret)."""
        return {"workspace_id": self.workspace_id,
                "allowed": sorted(self.allowed),
                "blocked": sorted(self.blocked),
                "excluded_libraries": dict(EXCLUDED_LIBRARIES)}


def excluded_libraries() -> dict[str, str]:
    """Bibliothèques exclues et motif de l'exclusion."""
    return dict(EXCLUDED_LIBRARIES)


def default_gate(workspace_id: str) -> RendererGate:
    """Garde-fou par défaut d'un workspace."""
    return RendererGate(workspace_id=workspace_id)
