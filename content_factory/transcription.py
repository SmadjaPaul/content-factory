"""Transcription (PLT-999) : analyseur fondé sur WhisperX, sur CPU.

WhisperX est une dépendance **optionnelle** (extra ``whisperx`` du paquet),
importée à la construction de :class:`WhisperXAnalyzer`. Les modèles ne sont
jamais téléchargés ici : ils sont lus dans le cache local, à une révision fixe,
et leur absence est une erreur explicite. Aucun jeton n'est lu ni demandé.

``whisperx/v1`` (sans diarisation) et ``whisperx/v2`` (avec) désignent un
résultat reproductible. Changer une version, un modèle ou un réglage impose deux
nouveaux numéros : voir docs/pipeline-analyse.md.
"""

from __future__ import annotations

import importlib
import os
import shutil
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Mapping

from .analysis import SegmentDraft, TechnicalReport
from .errors import DependencyMissing, InvalidRequest

#: Version de WhisperX liée aux analyseurs (égale à celle de l'extra ``whisperx``).
WHISPERX_VERSION = "3.8.6"


@dataclass(frozen=True)
class Modele:
    """Modèle Hugging Face à une révision fixe."""

    depot: str
    revision: str


#: Reconnaissance de la parole (licence MIT).
MODELE_PAROLE = Modele("Systran/faster-whisper-small", "536b0662742c02347bc0e980a01041f333bce120")

#: Alignement des mots, par langue (licence Apache-2.0). Le modèle français par
#: défaut de WhisperX est sous CC BY-NC 4.0 (usage non commercial) : il est écarté.
MODELES_ALIGNEMENT = {
    "fr": Modele("jonatasgrosman/wav2vec2-large-xlsr-53-french",
                 "7c79e105a6525d38e1e69f640b974b4a679723cc"),
    "en": Modele("jonatasgrosman/wav2vec2-large-xlsr-53-english",
                 "569a6236e92bd5f7652a0420bfe9bb94c5664080"),
}

#: Diarisation (licence CC BY 4.0) : l'accès demande un compte et l'accord de son titulaire.
MODELE_DIARISATION = Modele("pyannote/speaker-diarization-community-1",
                            "3533c8cf8e369892e6b79ff1bf80f7b0286a54ee")

APPAREIL = "cpu"
PRECISION = "int8"
TAILLE_LOT = 8


def _charger_whisperx() -> Any:
    """Importe WhisperX à la version attendue, sinon ``DependencyMissing``."""
    attendu = f"WhisperX {WHISPERX_VERSION} est requis (extra « whisperx »)"
    try:
        version = metadata.version("whisperx")
    except metadata.PackageNotFoundError as exc:
        raise DependencyMissing(f"{attendu} : paquet absent") from exc
    if version != WHISPERX_VERSION:
        raise DependencyMissing(f"{attendu} : version {version} installée")
    # pyannote.audio envoie des mesures d'usage par défaut : refusé.
    os.environ["PYANNOTE_METRICS_ENABLED"] = "false"
    try:
        whisperx = importlib.import_module("whisperx")
        # Sous ce niveau, WhisperX écrit des extraits de la transcription dans ses journaux.
        whisperx.setup_logging(level="error")
    except ImportError as exc:
        raise DependencyMissing(f"{attendu} : import impossible ({exc})") from exc
    return whisperx


def _modele_local(modele: Modele, *, aide: str = "") -> str:
    """Dossier du modèle dans le cache local ; aucun accès réseau."""
    hub = importlib.import_module("huggingface_hub")
    try:
        return str(hub.snapshot_download(modele.depot, revision=modele.revision,
                                         local_files_only=True))
    except (OSError, ValueError) as exc:
        raise DependencyMissing(
            f"modèle {modele.depot} (révision {modele.revision[:8]}) absent du cache local ; "
            f"{aide}voir docs/pipeline-analyse.md") from exc


def _exiger_ffmpeg() -> None:
    """WhisperX décode l'audio avec le binaire ``ffmpeg`` du ``PATH``."""
    if shutil.which("ffmpeg") is None:
        raise DependencyMissing("binaire « ffmpeg » introuvable dans le PATH")


def _exiger_punkt() -> None:
    """Sans ces données, WhisperX les téléchargerait pendant l'alignement."""
    try:
        importlib.import_module("nltk").data.find("tokenizers/punkt_tab")
    except LookupError as exc:
        raise DependencyMissing("données NLTK « punkt_tab » absentes ; "
                                "voir docs/pipeline-analyse.md") from exc


class WhisperXAnalyzer:
    """Transcrit la parole et aligne les mots ; désigne les locuteurs sur demande.

    Tout est vérifié et chargé dès la construction, modèles d'alignement de toutes
    les langues compris : s'il manque un élément ou si un modèle est incomplet, aucun
    job n'est créé et aucune tentative n'est consommée. ``analyze`` ne charge rien.
    """

    def __init__(self, *, diarisation: bool = False, threads: int = 4) -> None:
        self.version = "whisperx/v2" if diarisation else "whisperx/v1"
        self._whisperx = _charger_whisperx()
        _exiger_ffmpeg()
        _exiger_punkt()
        parole = _modele_local(MODELE_PAROLE)
        alignement = {langue: _modele_local(modele)
                      for langue, modele in MODELES_ALIGNEMENT.items()}
        locuteurs = _modele_local(
            MODELE_DIARISATION, aide="diarisation non activée : ce modèle demande un compte "
            "Hugging Face, l'accord de son titulaire et un jeton ; ") if diarisation else None
        try:
            self._parole = self._whisperx.load_model(
                parole, APPAREIL, compute_type=PRECISION, threads=threads, local_files_only=True)
            self._alignement: dict[str, tuple[Any, Any]] = {
                langue: self._whisperx.load_align_model(langue, APPAREIL, model_name=chemin,
                                                        model_cache_only=True)
                for langue, chemin in alignement.items()}
            self._diariser = importlib.import_module("whisperx.diarize").DiarizationPipeline(
                model_name=locuteurs, device=APPAREIL) if locuteurs else None
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            raise DependencyMissing(f"WhisperX : chargement impossible ({exc})") from exc

    def analyze(self, path: Path, report: TechnicalReport) -> tuple[SegmentDraft, ...]:
        """Segments de parole du média ; aucun si personne ne parle."""
        try:
            audio = self._whisperx.load_audio(str(path))
        except RuntimeError as exc:
            raise InvalidRequest("transcription : aucune piste audio lisible") from exc
        resultat = self._parole.transcribe(audio, batch_size=TAILLE_LOT)
        if not resultat["segments"]:
            return ()
        modele, donnees = self._modele_alignement(resultat["language"])
        resultat = self._whisperx.align(resultat["segments"], modele, donnees, audio, APPAREIL)
        if self._diariser is not None:
            resultat = self._whisperx.assign_word_speakers(self._diariser(audio), resultat)
        brouillons = (_brouillon(segment, report.duration_ms) for segment in resultat["segments"])
        return tuple(brouillon for brouillon in brouillons if brouillon is not None)

    def _modele_alignement(self, langue: str) -> tuple[Any, Any]:
        """Modèle d'alignement de la langue détectée."""
        if langue not in self._alignement:
            raise InvalidRequest(f"transcription : langue {langue!r} non prise en charge "
                                 f"({', '.join(sorted(self._alignement))})")
        return self._alignement[langue]


def _brouillon(segment: Mapping[str, Any], duree_ms: int) -> SegmentDraft | None:
    """Convertit un segment de WhisperX (secondes) ; ``None`` s'il est vide ou hors du média."""
    def ms(secondes: Any) -> int:
        valeur = round(float(secondes) * 1000)
        return min(valeur, duree_ms) if duree_ms else valeur

    start_ms, end_ms, texte = ms(segment["start"]), ms(segment["end"]), segment["text"].strip()
    if end_ms <= start_ms or not texte:
        return None
    # Un mot que WhisperX n'a pas su aligner n'a pas de position : il reste dans ``text``.
    mots = tuple({"text": mot["word"], "start_ms": ms(mot["start"]), "end_ms": ms(mot["end"]),
                  "score": float(mot["score"]) if "score" in mot else None}
                 for mot in segment.get("words", ()) if "start" in mot and "end" in mot)
    return SegmentDraft(start_ms, end_ms, "speech", text=texte, speaker=segment.get("speaker"),
                        words=mots)
