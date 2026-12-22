"""Rendu réel par le CLI HyperFrames épinglé, sur un média synthétique (PLT-872).

Ignoré sauf si ``HYPERFRAMES_BIN`` désigne le CLI (``npm ci`` dans ``moteur/``).
La source est générée par FFmpeg : noir et silence, puis blanc et son à 1 s.
"""

import copy
import hashlib
import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from content_factory.house_style import HouseStyle
from content_factory.hyperframes import build_composition
from content_factory.render import HyperFramesRenderer

BINAIRE = os.environ.get("HYPERFRAMES_BIN", "")
FIXTURE = Path(__file__).parent / "fixtures" / "v1" / "edit-document-5min.json"
STYLE = HouseStyle(id="hs_test", workspace_id="ws_" + "0" * 32, version=1, name="test",
                   tokens={}, created_at="2026-12-19T08:00:00.000Z")
URL = "https://media.example.org/source.mp4?signature=a&b"
DUREE_MS = 4000
#: Le second clip commence à 2 s et lit la source depuis 0,5 s : bascule à 2,5 s.
BASCULE_S = 2.5


def document_court() -> dict:
    """La fixture de référence, ramenée à 4 s et deux clips."""
    doc = copy.deepcopy(json.loads(FIXTURE.read_text(encoding="utf-8")))
    doc["duration_ms"] = doc["output"]["duration_ms"] = DUREE_MS
    doc["title"] = "Test"
    doc["transitions"] = []
    doc["audio"].pop("music_bed")
    doc["sources"] = doc["sources"][:1]
    source = doc["sources"][0]["id"]
    doc["provenance"]["sources_sha256"] = {source: doc["provenance"]["sources_sha256"][source]}
    for piste in doc["tracks"]:
        if piste["kind"] in ("video", "audio"):
            piste["clips"] = piste["clips"][:2]
            for clip, (debut, entree, sortie) in zip(piste["clips"], ((0, 0, 900), (2000, 500, 2500))):
                clip.update(start_ms=debut, in_ms=entree, out_ms=sortie)
                clip.pop("in_timecode", None)
                clip.pop("out_timecode", None)
        elif piste["kind"] == "subtitle":
            piste["cues"] = []
        else:
            piste["elements"][0].update(start_ms=1000, end_ms=1800)
    for entree in doc["audio"]["mix"]:
        entree.update(gain_db=0.0, fade_in_ms=0, fade_out_ms=0)
    return doc


@unittest.skipUnless(BINAIRE, "HYPERFRAMES_BIN non défini : rendu réel non exercé")
class TestRenduReel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dossier = TemporaryDirectory()
        cls.addClassCleanup(dossier.cleanup)
        cls.racine = Path(dossier.name)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x360:r=30:d=1",
             "-f", "lavfi", "-i", "color=white:s=640x360:r=30:d=3", "-f", "lavfi", "-i",
             "aevalsrc='if(gte(t,1),0.5*sin(880*PI*t),0)':s=48000:d=4", "-filter_complex",
             "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-g", "30",
             "-pix_fmt", "yuv420p", "-c:a", "aac", str(cls.racine / "source.mp4")], check=True)
        document = document_court()
        cls.compositions = {
            ratio: build_composition(document, STYLE, ratio=ratio, media_urls={"src-cam-a": URL})
            for ratio in ("9:16", "16:9")}

        # Un rendu à la fois : le CLI pose un verrou par compte utilisateur.
        cls.rendus = {}
        for nom, ratio in (("vertical", "9:16"), ("large", "16:9"), ("vertical-bis", "9:16")):
            moteur = HyperFramesRenderer(binary=BINAIRE, timeout_seconds=170,
                                         media_files={URL: cls.racine / "source.mp4"})
            chemin = cls.racine / f"{nom}.mp4"
            chemin.write_bytes(moteur(cls.compositions[ratio], ratio))
            cls.rendus[nom] = (chemin, moteur.last_usage)

    @staticmethod
    def ffmpeg(chemin, *options):
        return subprocess.run(["ffmpeg", "-v", "info", "-i", str(chemin), *options, "-f", "null", "-"],
                              capture_output=True, text=True, check=True).stderr

    def luminance(self, chemin, instant, zone="iw*0.2:ih*0.2:iw*0.4:ih*0.4"):
        """Luminance moyenne (0..255) d'une zone, à un instant."""
        octets = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(instant), "-i", str(chemin), "-frames:v", "1",
             "-vf", f"crop={zone},scale=1:1:flags=area,format=gray", "-f", "rawvideo", "-"],
            capture_output=True, check=True).stdout
        return octets[0]

    def test_resolution_duree_et_pistes_des_deux_ratios(self):
        for nom, attendu in (("vertical", (1080, 1920)), ("large", (1920, 1080))):
            with self.subTest(nom=nom):
                sonde = json.loads(subprocess.run(
                    ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
                     str(self.rendus[nom][0])], capture_output=True, check=True).stdout)
                pistes = {p["codec_type"]: p for p in sonde["streams"]}
                self.assertEqual({"video", "audio"}, set(pistes))
                self.assertEqual(attendu, (pistes["video"]["width"], pistes["video"]["height"]))
                self.assertEqual("30/1", pistes["video"]["avg_frame_rate"])
                self.assertAlmostEqual(DUREE_MS / 1000, float(sonde["format"]["duration"]), delta=0.05)

    def test_image_et_son_basculent_ensemble(self):
        for nom in ("vertical", "large"):
            with self.subTest(nom=nom):
                chemin = self.rendus[nom][0]
                self.assertLess(self.luminance(chemin, BASCULE_S - 0.05), 60)
                self.assertGreater(self.luminance(chemin, BASCULE_S + 0.05), 200)
                silences = re.findall(r"silence_end: ([\d.]+)",
                                      self.ffmpeg(chemin, "-af", "silencedetect=n=-40dB:d=0.3"))
                self.assertAlmostEqual(BASCULE_S, float(silences[0]), delta=0.05)

    def test_un_overlay_n_apparait_que_dans_sa_plage(self):
        # Coin gauche du bandeau (liseré d'accent et texte) sur fond uni sombre.
        for nom in ("vertical", "large"):
            with self.subTest(nom=nom):
                zone = "iw*0.4:ih*0.06:iw*0.3:ih*0.75"
                avant, pendant, apres = (self.luminance(self.rendus[nom][0], t, zone) for t in (0.95, 1.4, 1.9))
                self.assertGreater(pendant, avant + 3)
                self.assertGreater(pendant, apres + 3)

    def test_deux_rendus_du_meme_document_sont_identiques(self):
        empreintes = {hashlib.sha256(self.rendus[n][0].read_bytes()).hexdigest()
                      for n in ("vertical", "vertical-bis")}
        self.assertEqual(1, len(empreintes))

    def test_la_consommation_du_moteur_est_mesuree(self):
        for nom, (_, (cpu_s, ram_mo)) in self.rendus.items():
            with self.subTest(nom=nom):
                self.assertGreater(cpu_s, 1)
                self.assertGreater(ram_mo, 50)


if __name__ == "__main__":
    unittest.main()
