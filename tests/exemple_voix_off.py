"""TEMPORAIRE (PLT-1083) : produit un court exemple à écouter, avec la vraie voix. Retiré avant la relecture.

Vidéo source : « Paris2024 - Virginie Chénier », TVA Nouvelles, CC BY 3.0, rendue muette.
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from content_factory.atelier import Atelier, creer_espace
from content_factory.identity import HumanPrincipal
from content_factory.moteurs import MakeMyClip

TEXTE = ("Bonjour. Ceci est un essai de voix off posée sur une vidéo muette. "
         "La voix est créée sur le processeur, puis ajoutée au montage. "
         "Écoutez si elle vous paraît naturelle, et si le volume vous convient.")

source, sortie = map(Path, sys.argv[1:])
with tempfile.TemporaryDirectory() as dossier:
    tmp = Path(dossier)
    (tmp / "depot").mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(source), "-t", "20", "-an", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(tmp / "depot" / "rush.mp4")], check=True)
    creer_espace(tmp / "racine", "Exemple", "exemple")
    atelier = Atelier(tmp / "racine", MakeMyClip(), HumanPrincipal("exemple"), depot=tmp / "depot")
    production = atelier.creer_production("Exemple de voix off")["production_id"]
    atelier.importer(production, "rush.mp4")
    atelier.monter(production, sans_parole=True)
    creee = atelier.creer_voix_off(TEXTE)
    fichier = Path(creee["chemin"]).relative_to(atelier.racine).as_posix()
    pose = atelier.poser_voix_off(production, fichier, 1, debut_ms=1000)
    export = atelier.exporter(production, "16:9")
    shutil.copyfile(export["chemin"], sortie)
    print(f"voix {creee['duree_ms']} ms, export {export['sha256']}, {pose['resume']}")
    atelier.fermer()
