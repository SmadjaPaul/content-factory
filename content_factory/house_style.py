"""House styles : gabarits d'identité visuelle versionnés par workspace.

Un *house style* est le lien entre l'identité visuelle d'un créateur et la
composition produite par le moteur : jetons de couleur, typographie, position
des éléments. Les styles sont **versionnés** : publier un style en crée une
nouvelle version, l'ancienne reste consultable, ce qui rend un rendu
rejouable (la version du style est inscrite dans l'empreinte de la
composition).

Le registre est en mémoire (le déploiement branchera le magasin de
métadonnées) ; il est isolé par workspace : un style publié dans un workspace
n'est jamais visible dans un autre.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .errors import InvalidRequest

#: Nom du style utilisé quand aucun style n'est publié pour le workspace.
DEFAULT_STYLE_NAME = "defaut"

#: Jetons par défaut : sobres, lisibles sur les deux ratios sociaux.
DEFAULT_TOKENS: dict[str, Any] = {
    "accent": "#1f6feb",
    "background": "#0b0f19",
    "foreground": "#f7f9fc",
    "muted": "#9aa7b8",
    "font_family": "Inter, 'Helvetica Neue', Arial, sans-serif",
    "title_size": 56,
    "subtitle_size": 34,
    "lower_third_size": 30,
    "safe_margin": 0.06,
}


@dataclass(frozen=True)
class HouseStyle:
    """Un gabarit d'identité visuelle, versionné dans un workspace."""

    id: str
    workspace_id: str
    version: int
    name: str
    tokens: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def resolved_tokens(self) -> dict[str, Any]:
        """Jetons effectifs : défauts du moteur puis surcharge du style."""
        return {**DEFAULT_TOKENS, **dict(self.tokens)}

    def to_dict(self) -> dict[str, Any]:
        """Forme sérialisable (métadonnées seules, jamais de média)."""
        return {"id": self.id, "workspace_id": self.workspace_id, "version": self.version,
                "name": self.name, "tokens": dict(self.tokens), "created_at": self.created_at}


class HouseStyleRegistry:
    """Registre des house styles, versionné et isolé par workspace."""

    def __init__(self) -> None:
        self._styles: dict[tuple[str, str], list[HouseStyle]] = {}

    def publish(self, style: HouseStyle, *, workspace_id: Optional[str] = None) -> HouseStyle:
        """Publie une version de style ; refuse un style d'un autre workspace."""
        attendu = workspace_id or style.workspace_id
        if style.workspace_id != attendu:
            raise InvalidRequest(
                f"style {style.id} : workspace {style.workspace_id!r} différent du workspace {attendu!r}")
        if style.version < 1:
            raise InvalidRequest(f"style {style.id} : version {style.version} invalide (1 attendu)")
        versions = self._styles.setdefault((style.workspace_id, style.name), [])
        if any(existant.version == style.version for existant in versions):
            raise InvalidRequest(f"style {style.name!r} : la version {style.version} existe déjà")
        versions.append(style)
        versions.sort(key=lambda item: item.version)
        return style

    def resolve(self, workspace_id: str, style_ref: Optional[str]) -> HouseStyle:
        """Renvoie la dernière version du style demandé (ou le style par défaut)."""
        nom = style_ref or DEFAULT_STYLE_NAME
        versions = self._styles.get((workspace_id, nom))
        if not versions:
            if nom != DEFAULT_STYLE_NAME:
                # Un style inconnu retombe sur le défaut : un rendu ne doit pas
                # échouer pour une référence de style absente.
                return self.default_style(workspace_id)
            return self.default_style(workspace_id)
        return versions[-1]

    def versions(self, workspace_id: str, style_ref: str) -> list[HouseStyle]:
        """Historique complet des versions d'un style (ordre croissant)."""
        return list(self._styles.get((workspace_id, style_ref), ()))

    def default_style(self, workspace_id: str) -> HouseStyle:
        """Style par défaut d'un workspace : jetons du moteur, version 1."""
        return HouseStyle(id=f"hs_default_{workspace_id[-8:]}", workspace_id=workspace_id,
                          version=1, name=DEFAULT_STYLE_NAME, tokens={},
                          created_at="1970-01-01T00:00:00.000Z")
