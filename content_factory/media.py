"""Analyse et dérivées des médias (ffprobe / ffmpeg) ; voir docs/ingestion-media.md."""

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import DependencyMissing, InvalidRequest

journal = logging.getLogger("content_factory.media")

#: Valeur d'une mesure qui n'a pas pu être faite.
INCONNU = "inconnue"
#: Niveau moyen en dessous duquel un fichier est dit muet (le silence numérique mesure -91 dB).
MUET_DB = -60.0
#: Une mesure qui dépasse ce délai est abandonnée : le rendu est rendu quand même, « inconnue ».
_DELAI_MESURE_S = 120


@dataclass(frozen=True)
class MediaInfo:
    """Métadonnées techniques d'un média (jamais les octets)."""

    duration_ms: int
    codec: str
    width: int
    height: int
    fps: float
    container: str


def _parse_rate(value: Any) -> float:
    """Cadence ``num/den`` de ffprobe ; 0 si elle manque (média sans flux vidéo)."""
    numerator, _, denominator = str(value or "0").partition("/")
    divisor = float(denominator or 1)
    return float(numerator) / divisor if divisor else 0.0


def parse_probe(payload: Mapping[str, Any]) -> MediaInfo:
    """Extrait les métadonnées techniques d'un payload ffprobe (JSON)."""
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None) or {}
    fmt = payload.get("format") or {}
    return MediaInfo(duration_ms=int(float(fmt.get("duration") or 0.0) * 1000),
                     codec=str(video.get("codec_name") or ""),
                     width=int(video.get("width") or 0), height=int(video.get("height") or 0),
                     fps=_parse_rate(video.get("avg_frame_rate")),
                     container=str(fmt.get("format_name") or ""))


class FfmpegToolchain:
    """Analyse et transcodage via les binaires ``ffprobe`` / ``ffmpeg``."""

    def __init__(self, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        self._ffmpeg, self._ffprobe = ffmpeg, ffprobe

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(args, check=True, capture_output=True, text=True)
        except FileNotFoundError as exc:
            raise DependencyMissing(f"binaire absent : {args[0]}") from exc
        except subprocess.CalledProcessError as exc:
            raise InvalidRequest(f"échec de {args[0]} : {exc.stderr.strip()[:200]}") from exc

    def probe(self, path: Path) -> MediaInfo:
        result = self._run([self._ffprobe, "-v", "error", "-print_format", "json",
                            "-show_format", "-show_streams", str(path)])
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise InvalidRequest("sortie ffprobe illisible") from exc
        return parse_probe(payload)

    def mesurer(self, path: Path) -> dict[str, Any]:
        """Durée, dimensions, piste audio et niveau moyen du fichier ; ne lève pas.

        Chaque mesure impossible vaut :data:`INCONNU`. ``niveau_moyen_db`` vaut ``None`` sans piste audio.
        """
        mesures: dict[str, Any] = dict.fromkeys(
            ("duree_ms", "largeur", "hauteur", "piste_audio", "niveau_moyen_db", "muet"), INCONNU)
        sortie = self._essayer([self._ffprobe, "-v", "error", "-print_format", "json",
                                "-show_format", "-show_streams", str(path)])
        try:
            sonde = json.loads(sortie.stdout)
            flux = sonde["streams"]
            video = next((s for s in flux if s.get("codec_type") == "video"), {})
            mesures["piste_audio"] = any(s.get("codec_type") == "audio" for s in flux)
        except (AttributeError, KeyError, TypeError, ValueError):
            return mesures
        for cle, champ in (("largeur", "width"), ("hauteur", "height")):
            if isinstance(video.get(champ), int) and video[champ] > 0:
                mesures[cle] = video[champ]
        try:
            if (duree := int(float(sonde["format"]["duration"]) * 1000)) > 0:
                mesures["duree_ms"] = duree
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        if not mesures["piste_audio"]:
            mesures.update(niveau_moyen_db=None, muet=True)
            return mesures
        sortie = self._essayer([self._ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-i", str(path),
                                "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"])
        if sortie and (niveau := re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", sortie.stderr)):
            mesures["niveau_moyen_db"] = float(niveau[1])
            mesures["muet"] = mesures["niveau_moyen_db"] <= MUET_DB
        return mesures

    def _essayer(self, args: list[str]) -> Any:
        """Le processus terminé avec succès, sinon ``None`` (détail dans le journal)."""
        try:
            return subprocess.run(args, check=True, capture_output=True, text=True, errors="replace",
                                  timeout=_DELAI_MESURE_S)
        except (OSError, subprocess.SubprocessError) as erreur:
            journal.warning("mesure impossible avec %s : %s", args[0], erreur)
            return None

    def make_proxy(self, source: Path, target: Path, *, width: int = 1280) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        self._run([self._ffmpeg, "-y", "-i", str(source), "-vf", f"scale={width}:-2",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                   "-c:a", "aac", "-b:a", "128k", str(target)])

    def make_thumbnail(self, source: Path, target: Path, *, at_seconds: float = 1.0) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        self._run([self._ffmpeg, "-y", "-ss", f"{at_seconds}", "-i", str(source),
                   "-frames:v", "1", "-q:v", "3", str(target)])


def mesurer(path: Path) -> dict[str, Any]:
    """:meth:`FfmpegToolchain.mesurer` avec les binaires du système."""
    return FfmpegToolchain().mesurer(path)
