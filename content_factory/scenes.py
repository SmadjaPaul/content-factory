"""Détection de scènes (PLT-998) : analyseur ``scenes/v1`` fondé sur PySceneDetect.

PySceneDetect est une dépendance **optionnelle** (extra ``scenes`` du paquet) :
elle n'est importée qu'à la construction de :class:`SceneAnalyzer`. Le reste du
paquet fonctionne sans elle.

``scenes/v1`` désigne un résultat reproductible, donc une version de
PySceneDetect et des réglages fixes. Changer l'un d'eux impose de changer
``SceneAnalyzer.version`` : le job déjà réussi serait sinon renvoyé tel quel.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from .analysis import SegmentDraft, TechnicalReport
from .errors import DependencyMissing, InvalidRequest

#: Version de PySceneDetect liée à ``scenes/v1`` (égale à celle de l'extra ``scenes``).
PYSCENEDETECT_VERSION = "0.7.4"

#: Écart moyen entre deux images (0 à 255) à partir duquel une coupe est détectée.
CONTENT_THRESHOLD = 27.0

#: Durée minimale d'une scène, en secondes : indépendante de la cadence du rush.
MIN_SCENE_SECONDS = 0.6


def _charger_pyscenedetect() -> Any:
    """Importe PySceneDetect à la version attendue, sinon ``DependencyMissing``."""
    attendu = f"PySceneDetect {PYSCENEDETECT_VERSION} est requis (extra « scenes »)"
    try:
        module = importlib.import_module("scenedetect")
    except ImportError as exc:
        raise DependencyMissing(f"{attendu} : import impossible ({exc})") from exc
    version = getattr(module, "__version__", None)
    if version != PYSCENEDETECT_VERSION:
        raise DependencyMissing(f"{attendu} : version {version} installée")
    return module


class SceneAnalyzer:
    """Découpe un média en scènes contiguës, sur les coupes franches.

    L'absence de la dépendance est signalée dès la construction : aucun job
    n'est créé et aucune tentative n'est consommée.
    """

    version = "scenes/v1"

    def __init__(self) -> None:
        self._scenedetect = _charger_pyscenedetect()

    def analyze(self, path: Path, report: TechnicalReport) -> tuple[SegmentDraft, ...]:
        """Scènes du média ; un média sans coupe donne une seule scène."""
        detecteur = self._scenedetect.ContentDetector(
            threshold=CONTENT_THRESHOLD, min_scene_len=MIN_SCENE_SECONDS)
        try:
            scenes = self._scenedetect.detect(str(path), detecteur, start_in_scene=True)
        except self._scenedetect.VideoOpenFailure as exc:
            raise InvalidRequest("détection de scènes : vidéo illisible") from exc
        brouillons = []
        for debut, fin in scenes:
            start_ms, end_ms = round(debut.seconds * 1000), round(fin.seconds * 1000)
            if report.duration_ms:  # la dernière image peut déborder de la durée du conteneur
                end_ms = min(end_ms, report.duration_ms)
            if end_ms > start_ms:
                brouillons.append(SegmentDraft(start_ms, end_ms, "scene"))
        if not brouillons:
            raise InvalidRequest("détection de scènes : aucune image décodée")
        return tuple(brouillons)
