"""Analyse et dérivées des médias (ffprobe / ffmpeg) ; voir docs/ingestion-media.md."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import DependencyMissing, InvalidRequest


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

    def make_proxy(self, source: Path, target: Path, *, width: int = 1280) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        self._run([self._ffmpeg, "-y", "-i", str(source), "-vf", f"scale={width}:-2",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                   "-c:a", "aac", "-b:a", "128k", str(target)])

    def make_thumbnail(self, source: Path, target: Path, *, at_seconds: float = 1.0) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        self._run([self._ffmpeg, "-y", "-ss", f"{at_seconds}", "-i", str(source),
                   "-frames:v", "1", "-q:v", "3", str(target)])
