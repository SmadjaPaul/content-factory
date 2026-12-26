"""Mesures du fichier rendu (PLT-1083) : ce que l'aperçu et l'export disent de la vidéo produite.

Les règles se testent avec des outils factices ; les mesures réelles demandent ffmpeg et ffprobe.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from content_factory.media import FfmpegToolchain
from tests.test_atelier import Cas, humain

INCONNUES = {"duree_ms": "inconnue", "largeur": "inconnue", "hauteur": "inconnue",
             "piste_audio": "inconnue", "niveau_moyen_db": "inconnue", "muet": "inconnue"}
VIDEO = {"codec_type": "video", "width": 1080, "height": 1920}
SON = {"codec_type": "audio"}


class OutilsFactices(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name)

    def outil(self, nom, corps):
        chemin = self.tmp / nom
        chemin.write_text(f"#!/bin/sh\n{corps}\n")
        chemin.chmod(0o700)
        return str(chemin)

    def mesurer(self, flux, niveau="mean_volume: -23.5 dB", *, duree="12.480000", code_ffmpeg=0):
        sonde = json.dumps({"streams": flux, "format": {"duration": duree} if duree else {}})
        return FfmpegToolchain(
            ffmpeg=self.outil("ffmpeg", f"echo '[volumedetect] {niveau}' >&2\nexit {code_ffmpeg}"),
            ffprobe=self.outil("ffprobe", f"echo '{sonde}'")).mesurer(self.tmp / "rendu.mp4")

    def test_video_avec_son(self):
        self.assertEqual(self.mesurer([VIDEO, SON]), {
            "duree_ms": 12480, "largeur": 1080, "hauteur": 1920,
            "piste_audio": True, "niveau_moyen_db": -23.5, "muet": False})

    def test_piste_silencieuse(self):
        mesures = self.mesurer([VIDEO, SON], "mean_volume: -91.0 dB")
        self.assertEqual((mesures["piste_audio"], mesures["niveau_moyen_db"], mesures["muet"]), (True, -91.0, True))

    def test_sans_piste_audio(self):
        mesures = self.mesurer([VIDEO])
        self.assertEqual((mesures["piste_audio"], mesures["niveau_moyen_db"], mesures["muet"]), (False, None, True))

    def test_niveau_impossible_a_mesurer(self):
        for niveau, code in (("n_samples: 0", 0), ("mean_volume: -23.5 dB", 1)):
            with self.subTest(niveau=niveau, code=code):
                mesures = self.mesurer([VIDEO, SON], niveau, code_ffmpeg=code)
                self.assertEqual((mesures["niveau_moyen_db"], mesures["muet"]), ("inconnue", "inconnue"))
                self.assertEqual((mesures["duree_ms"], mesures["piste_audio"]), (12480, True))

    def test_duree_et_dimensions_absentes(self):
        mesures = self.mesurer([{"codec_type": "video"}, SON], duree=None)
        self.assertEqual([mesures[c] for c in ("duree_ms", "largeur", "hauteur")], ["inconnue"] * 3)

    def test_outils_absents_ou_reponse_illisible(self):
        absent = str(self.tmp / "absent")
        self.assertEqual(FfmpegToolchain(ffmpeg=absent, ffprobe=absent).mesurer(self.tmp / "x.mp4"), INCONNUES)
        illisible = self.outil("ffprobe", "echo 'pas du JSON'")
        self.assertEqual(FfmpegToolchain(ffprobe=illisible).mesurer(self.tmp / "x.mp4"), INCONNUES)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg absent")
class OutilsReels(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name)

    def video(self, son=None):
        sortie = self.tmp / "rendu.mp4"
        entrees = ["-f", "lavfi", "-i", "color=black:s=320x180:r=25:d=2"]
        if son:
            entrees += ["-f", "lavfi", "-i", son, "-shortest", "-c:a", "aac"]
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *entrees, "-pix_fmt", "yuv420p", str(sortie)],
                       check=True, capture_output=True)
        return FfmpegToolchain().mesurer(sortie)

    def test_son_audible(self):
        mesures = self.video("sine=frequency=440:duration=2")
        self.assertEqual((mesures["largeur"], mesures["hauteur"], mesures["piste_audio"], mesures["muet"]),
                         (320, 180, True, False))
        self.assertAlmostEqual(mesures["duree_ms"], 2000, delta=100)
        self.assertGreater(mesures["niveau_moyen_db"], -40)

    def test_piste_silencieuse(self):
        mesures = self.video("anullsrc=r=48000:cl=mono:d=2")
        self.assertEqual((mesures["piste_audio"], mesures["muet"]), (True, True))

    def test_sans_piste_audio(self):
        mesures = self.video()
        self.assertEqual((mesures["piste_audio"], mesures["muet"]), (False, True))

    def test_fichier_qui_n_est_pas_une_video(self):
        (self.tmp / "faux.mp4").write_bytes(b"MP4 16:9")
        self.assertEqual(FfmpegToolchain().mesurer(self.tmp / "faux.mp4"), INCONNUES)


class Rendus(Cas):
    def test_apercu_et_export_disent_les_mesures_du_fichier(self):
        vus = []

        def mesure(chemin):
            vus.append(chemin.read_bytes())
            return {"duree_ms": len(vus)}

        alice = self.atelier(humain("alice"), mesure=mesure)
        production = self.monte(alice)
        self.assertEqual(alice.previsualiser(production)["mesures"], {"duree_ms": 1})
        # Rendu repris du cache, sans mesure enregistrée : le fichier est mesuré à la demande.
        repris = alice.exporter(production, "16:9")
        self.assertEqual((repris["reutilise"], repris["mesures"]), (True, {"duree_ms": 2}))
        self.assertEqual(alice.exporter(production, "9:16")["mesures"], {"duree_ms": 3})
        self.assertEqual(vus, [b"MP4 16:9", b"MP4 16:9", b"MP4 9:16"])
        self.assertEqual(self.appels("rendre"), 2)

    def test_fichier_non_mesurable_dit_inconnue(self):
        production = self.monte()
        self.assertEqual(self.alice.previsualiser(production)["mesures"], INCONNUES)


if __name__ == "__main__":
    unittest.main()
