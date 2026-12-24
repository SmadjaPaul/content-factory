"""Voix off française sur processeur : Kokoro-82M, voix ff_siwis (PLT-1083). Voir ``docs/voix-off.md``.

La synthèse tourne dans un processus à part : ``kokoro-onnx`` charge espeak-ng et phonemizer
(GPL-3.0), et la mémoire du modèle est rendue à la fin. Dépendance optionnelle : ``.[voix]``.
"""

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping

VOIX = ("ff_siwis",)
#: Environ 2 min 30 de son.
TEXTE_MAX = 2000
VITESSE_MIN, VITESSE_MAX = 0.5, 2.0
DELAI_S = 600
#: À reprendre avec toute diffusion de la voix (CC BY 4.0, voir ``docs/voix-off.md``).
ATTRIBUTION = (
    "Voix de synthèse : Kokoro-82M (hexgrad, Apache-2.0), voix ff_siwis entraînée sur la base "
    "« The SIWIS French Speech Synthesis Database » (J. Yamagishi, P.-E. Honnet, P. Garner, A. Lazaridis, "
    "Université d'Édimbourg, https://doi.org/10.7488/ds/1705), CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/).")
#: Forme pour un texte de publication trop limité (X, Bluesky). Voir ``docs/voix-off.md``.
ATTRIBUTION_COURTE = ("Voix de synthèse d'après SIWIS (Yamagishi et al.), CC BY 4.0 "
                      "creativecommons.org/licenses/by/4.0")
#: Fichiers attendus dans ``CF_VOIX_MODELES`` (publication ``model-files-v1.0`` de kokoro-onnx).
FICHIERS = {
    "kokoro-v1.0.int8.onnx": "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}


class VoixIndisponible(Exception):
    """Modèle absent ou différent de celui attendu. Le message ne cite aucun chemin."""


def modeles(env: Mapping[str, str] = os.environ) -> list[Path]:
    """Les fichiers du modèle, après contrôle de leur SHA-256."""
    dossier = env.get("CF_VOIX_MODELES")
    if not dossier:
        raise VoixIndisponible("voix off non configurée : la variable CF_VOIX_MODELES est absente")
    chemins = []
    for nom, attendu in FICHIERS.items():
        chemin = Path(dossier) / nom
        if not chemin.is_file():
            raise VoixIndisponible(f"voix off non configurée : fichier {nom} absent de CF_VOIX_MODELES")
        with chemin.open("rb") as flux:
            if hashlib.file_digest(flux, "sha256").hexdigest() != attendu:
                raise VoixIndisponible(f"voix off refusée : l'empreinte SHA-256 de {nom} n'est pas celle attendue")
        chemins.append(chemin)
    return chemins


def synthetiser(texte: str, voix: str, vitesse: float, sortie: Path, fichiers: list[Path]) -> str:
    """Écrit un WAV mono. Rend la sortie d'erreur du processus s'il échoue, sinon une chaîne vide."""
    commande = [sys.executable, "-P", __file__, *map(str, fichiers), voix, str(vitesse), str(sortie)]
    try:
        fait = subprocess.run(commande, input=texte.encode("utf-8"), capture_output=True, timeout=DELAI_S)
    except subprocess.TimeoutExpired:
        return "synthèse trop longue"
    if fait.returncode:
        return fait.stderr.decode("utf-8", "replace")[-2000:] or f"code {fait.returncode}"
    return ""


def _processus(modele: str, voix_bin: str, voix: str, vitesse: str, sortie: str) -> None:
    import wave

    import numpy
    from kokoro_onnx import Kokoro

    son, frequence = Kokoro(modele, voix_bin).create(
        sys.stdin.buffer.read().decode("utf-8"), voice=voix, speed=float(vitesse), lang="fr-fr")
    with wave.open(sortie, "wb") as fichier:
        fichier.setnchannels(1)
        fichier.setsampwidth(2)
        fichier.setframerate(frequence)
        fichier.writeframes((numpy.clip(son, -1, 1) * 32767).astype("<i2").tobytes())


if __name__ == "__main__":
    _processus(*sys.argv[1:])
