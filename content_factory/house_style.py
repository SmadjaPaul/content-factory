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

import math
import re
from dataclasses import dataclass, field
from types import MappingProxyType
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

#: Couleur CSS acceptée : hexadécimale (#rgb, #rgba, #rrggbb, #rrggbbaa).
_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
#: Pile de polices : noms simples, guillemets simples, virgules, espaces et tirets.
_FONT_RE = re.compile(r"^[A-Za-z0-9 ,'\-]{1,200}$")
_COLOR_TOKENS = ("accent", "background", "foreground", "muted")
_SIZE_TOKENS = ("title_size", "subtitle_size", "lower_third_size")


def validate_tokens(tokens: Mapping[str, Any]) -> dict[str, Any]:
    """Valide les jetons d'un style (liste blanche) et renvoie une copie typée.

    Les jetons sont insérés dans la feuille de style de la composition : seule
    une liste blanche stricte empêche d'y injecter du CSS, du HTML ou du JS
    (``</style><script>``). Toute valeur hors contrat lève
    :class:`InvalidRequest`, jamais une erreur Python brute.
    """
    if not isinstance(tokens, Mapping):
        raise InvalidRequest("jetons de style : objet attendu")
    inconnus = sorted(str(cle) for cle in tokens if cle not in DEFAULT_TOKENS)
    if inconnus:
        raise InvalidRequest(f"jetons de style inconnus : {', '.join(inconnus)}")
    propres: dict[str, Any] = {}
    for cle, valeur in tokens.items():
        if cle in _COLOR_TOKENS:
            if not isinstance(valeur, str) or not _COLOR_RE.match(valeur):
                raise InvalidRequest(f"jeton {cle} : couleur hexadécimale attendue (#rrggbb)")
            propres[cle] = valeur
        elif cle == "font_family":
            if not isinstance(valeur, str) or not _FONT_RE.match(valeur):
                raise InvalidRequest("jeton font_family : pile de polices simple attendue")
            propres[cle] = valeur
        elif cle in _SIZE_TOKENS:
            if isinstance(valeur, bool) or not isinstance(valeur, int) or not 8 <= valeur <= 400:
                raise InvalidRequest(f"jeton {cle} : entier entre 8 et 400 attendu")
            propres[cle] = valeur
        elif cle == "safe_margin":
            if (isinstance(valeur, bool) or not isinstance(valeur, (int, float))
                    or not math.isfinite(valeur) or not 0 <= valeur <= 0.4):
                raise InvalidRequest("jeton safe_margin : nombre entre 0 et 0.4 attendu")
            propres[cle] = float(valeur)
    return propres


@dataclass(frozen=True)
class HouseStyle:
    """Un gabarit d'identité visuelle, versionné dans un workspace."""

    id: str
    workspace_id: str
    version: int
    name: str
    tokens: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def __post_init__(self) -> None:
        # Copie figée : un style publié ne change plus (rendu rejouable).
        object.__setattr__(self, "tokens", MappingProxyType(dict(self.tokens)))

    def resolved_tokens(self) -> dict[str, Any]:
        """Jetons effectifs, validés : défauts du moteur puis surcharge du style."""
        return {**DEFAULT_TOKENS, **validate_tokens(self.tokens)}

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
        validate_tokens(style.tokens)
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
