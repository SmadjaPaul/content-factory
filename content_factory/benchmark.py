"""Benchmark CPU de la transcription (PLT-999) : durée, mémoire et coût par minute.

    python3 -m content_factory.benchmark AUDIO [--diarisation] [--threads N] [--cout-horaire C]

N'utiliser qu'un audio synthétique ou libre de droits. Le résultat JSON ne
contient ni le texte, ni le nom du fichier. Une mesure par processus : le pic de
mémoire est celui du processus entier, sans le sous-processus ``ffmpeg``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .analysis import TechnicalReport
from .errors import ContentFactoryError, InvalidRequest
from .media import FfmpegToolchain
from .transcription import WHISPERX_VERSION, WhisperXAnalyzer


def pic_memoire_mio() -> float:
    """Pic de mémoire résidente du processus (octets sur macOS, Kio sous Linux)."""
    pic = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return pic / (1 << 20 if sys.platform == "darwin" else 1 << 10)


def mesurer(audio: Path, *, media: Any, construire: Callable[[], Any],
            cout_horaire: Optional[float] = None,
            chrono: Callable[[], float] = time.perf_counter) -> dict[str, Any]:
    """Transcrit ``audio`` une fois ; le coût exclut le chargement initial des modèles.

    ``construire`` doit rendre un analyseur prêt : tout chargement différé jusqu'à
    ``analyze`` serait compté dans la transcription.
    """
    info = media.probe(audio)
    if info.duration_ms <= 0:
        raise InvalidRequest("benchmark : durée du média inconnue")
    debut = chrono()
    analyseur = construire()
    charge = chrono()
    rapport = TechnicalReport.from_media(
        info, workspace_id="benchmark", asset_id="benchmark", original_asset_id="benchmark",
        analyzer_version=analyseur.version, produced_at=0.0)
    segments = analyseur.analyze(audio, rapport)
    transcription = chrono() - charge
    par_minute = transcription / (info.duration_ms / 60_000)
    return {
        "analyzer_version": analyseur.version, "whisperx": WHISPERX_VERSION,
        "machine": platform.machine(), "system": platform.system(), "cpu_count": os.cpu_count(),
        "media_seconds": info.duration_ms / 1000, "segment_count": len(segments),
        "load_seconds": round(charge - debut, 3),
        "transcription_seconds": round(transcription, 3),
        "seconds_per_media_minute": round(par_minute, 3),
        "peak_rss_mib": round(pic_memoire_mio(), 1),
        "cost_per_media_minute": (None if cout_horaire is None
                                  else round(par_minute / 3600 * cout_horaire, 6))}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="content_factory.benchmark",
                                     description="Benchmark CPU de la transcription WhisperX.")
    parser.add_argument("audio", type=Path, help="audio synthétique ou libre de droits")
    parser.add_argument("--diarisation", action="store_true")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--cout-horaire", type=float, help="coût d'une heure de la machine")
    args = parser.parse_args(argv)
    try:
        mesure = mesurer(args.audio, media=FfmpegToolchain(), cout_horaire=args.cout_horaire,
                         construire=lambda: WhisperXAnalyzer(diarisation=args.diarisation,
                                                             threads=args.threads))
    except ContentFactoryError as exc:
        print(f"NOT_TESTED : {exc}", file=sys.stderr)
        return 1
    print(json.dumps({**mesure, "threads": args.threads}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
