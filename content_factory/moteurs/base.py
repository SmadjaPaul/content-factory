"""Interface d'un moteur de montage (PRD-210).

Le document `edit-document/v1` est la seule source de vérité : un moteur le rend,
il ne le modifie pas. Temps en millisecondes entières.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol

from ..errors import ContentFactoryError


class ErreurMoteur(ContentFactoryError):
    """Un outil de montage a échoué, est absent ou a dépassé son délai."""


class Moteur(Protocol):
    def transcrire(self, media: Path, dossier: Path, *, source_id: str = "src-1",
                   premier_id: int = 0) -> list[dict[str, Any]]:
        """Mots ``{"id", "source_id", "texte", "debut_ms", "fin_ms"}``, triés, sans chevauchement ;
        ``"douteux": True`` si la date est peu sûre."""

    def pauses(self, media: Path) -> list[dict[str, int]]:
        """Silences mesurés ``{"debut_ms", "fin_ms"}``."""

    def rendre(self, document: Mapping[str, Any], medias: Mapping[str, Path], ratio: str,
               sortie: Path, dossier: Path) -> Path:
        """Rend le document au format `ratio` dans `sortie`."""
