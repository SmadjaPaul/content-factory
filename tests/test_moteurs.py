"""Moteur MakeMyClip (PRD-210). Sans outil externe, sauf `RenduReel`, ignoré s'ils manquent."""

import array
import copy
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from content_factory.errors import ContentFactoryError, DependencyMissing, InvalidRequest
from content_factory.moteurs import ErreurMoteur, MakeMyClip, audio
from content_factory.moteurs.makemyclip import mots_de_whisper, traduire


def document(plans=((0, 2000), (3000, 5000)), sha="0" * 64, cues=()):
    """Deux plans recollés, leur son en miroir, comme `correction.document_initial`."""
    video, depart = [], 0
    for rang, (entree, sortie) in enumerate(plans, 1):
        video.append({"id": f"p{rang}", "source_id": "src", "in_ms": entree, "out_ms": sortie, "start_ms": depart})
        depart += sortie - entree
    return {
        "schema_version": "edit-document/v1", "production_id": "prod_" + "0" * 32,
        "timebase": {"fps": 25, "unit": "ms"}, "duration_ms": depart,
        "ratio": {"name": "16:9", "width": 1920, "height": 1080},
        "sources": [{"id": "src", "media_asset_id": "asset_" + "0" * 32, "sha256": sha,
                     "object_ref": {"bucket": "b", "key": "k"}, "duration_ms": 10000}],
        "tracks": [{"id": "v", "kind": "video", "clips": video},
                   {"id": "a", "kind": "audio", "clips": [{**c, "id": "son-" + c["id"]} for c in video]},
                   {"id": "s", "kind": "subtitle", "language": "fr-FR", "cues": list(cues)}],
        "audio": {"mix": []}, "subtitles": {"primary": "fr-FR", "burn_in": True},
        "output": {"container": "mp4", "video_codec": "h264", "audio_codec": "aac",
                   "resolution": {"width": 1920, "height": 1080}, "fps": 25, "duration_ms": depart},
    }


def pcm(*plages):
    """PCM 16 kHz : (durée ms, amplitude), une sinusoïde pour la voix."""
    echantillons = array.array("h")
    for ms, amplitude in plages:
        echantillons.extend(int(amplitude * math.sin(i * 0.3)) for i in range(16 * ms))
    return echantillons.tobytes()


CUE = {"index": 1, "in_ms": 200, "out_ms": 1800, "text": "Bonjour à tous"}


class Traduction(unittest.TestCase):
    def test_plans_temps_gain_et_loudness(self):
        doc = document(cues=[CUE])
        doc["audio"] = {"mix": [{"clip_id": "son-p2", "gain_db": 12.0, "fade_out_ms": 200}]}
        comp = traduire(doc, "16:9")
        premier, second = comp["tracks"][0]["clips"]
        self.assertEqual((premier["startSec"], premier["sourceInSec"], premier["sourceOutSec"]), (0, 0, 2))
        self.assertEqual((second["startSec"], second["sourceInSec"]), (2, 3))
        gain = math.prod(e["gain"] for e in second["effects"] if e["type"] == "volume")
        self.assertAlmostEqual(gain, 10 ** (12 / 20), places=4)
        self.assertEqual(second["effects"][-1], {"type": "fadeOut", "durationSec": 0.2})
        self.assertEqual(premier["effects"], [])
        self.assertEqual(comp["loudness"], {"targetLufs": -14})
        texte = comp["tracks"][1]["clips"][0]
        self.assertEqual((texte["startSec"], texte["durationSec"], texte["text"]), (0.2, 1.6, "Bonjour à tous"))

    def test_vertical_recadre_et_decoupe_les_lignes_dans_l_image(self):
        long = {**CUE, "text": "Aujourd'hui nous allons parler du montage assisté par un agent en français"}
        comp = traduire(document(cues=[long]), "9:16", {"x": 0.3})
        self.assertEqual((comp["width"], comp["height"], comp["fit"]), (1080, 1920, "cover"))
        self.assertEqual(comp["tracks"][0]["clips"][0]["transform"], {"x": 0.3, "y": 0.5})
        lignes = comp["tracks"][1]["clips"]
        self.assertGreater(len(lignes), 1)
        self.assertEqual(" ".join(c["text"] for c in lignes), long["text"])
        bases = [c["style"]["baselineY"] for c in lignes]
        self.assertEqual(bases, sorted(bases))
        self.assertEqual(bases[-1], 1440)
        self.assertEqual({(c["startSec"], c["durationSec"]) for c in lignes}, {(0.2, 1.6)})

    def test_cadrage_par_plan(self):
        doc = document()
        doc["correction"] = {"cadrage": {"p2": {"x": 0.8, "y": 0.4}}}
        # Le champ `correction` entre dans le schéma avec la PR #15 : hors sujet ici.
        with mock.patch("content_factory.moteurs.makemyclip.assert_valid_edit_document"):
            premier, second = traduire(doc, "9:16")["tracks"][0]["clips"]
            meme_forme = traduire(doc, "16:9")["tracks"][0]["clips"]
        self.assertNotIn("transform", premier)
        self.assertEqual(second["transform"], {"x": 0.8, "y": 0.4})
        self.assertFalse(any("transform" in c for c in meme_forme))

    def test_troncons_coupent_dans_les_pauses(self):
        niveaux = audio.energies(pcm((16000, 8000), (1000, 0), (16000, 8000), (1000, 0), (40000, 8000)))
        morceaux = audio.troncons(niveaux)
        self.assertEqual(morceaux[:2], [(0, 16500), (16500, 33500)])
        self.assertEqual(morceaux[-1][1], 74000)
        self.assertTrue(all(b - a <= 28000 for a, b in morceaux))
        self.assertEqual(audio.troncons(audio.energies(pcm((3000, 0)))), [])

    def test_sous_titres_desactives(self):
        doc = document(cues=[CUE])
        doc["subtitles"]["burn_in"] = False
        self.assertEqual(len(traduire(doc, "16:9")["tracks"]), 1)

    def test_refus(self):
        def modifie(changer):
            doc = document()
            changer(doc)
            return doc

        def plan(doc, **champs):
            doc["tracks"][0]["clips"][1].update(champs)

        cas = {
            "trou avant": lambda d: (plan(d, start_ms=2400), d.update(duration_ms=4400),
                                     d["output"].update(duration_ms=4400)),
            "chevauchement": lambda d: plan(d, start_ms=1600),
            "trou en fin": lambda d: (d.update(duration_ms=4400), d["output"].update(duration_ms=4400)),
            "vitesse": lambda d: plan(d, speed=2.0),
            "son décalé": lambda d: d["tracks"][1]["clips"][1].update(in_ms=3200),
        }
        for attendu, changer in cas.items():
            with self.subTest(attendu), self.assertRaisesRegex(ContentFactoryError, attendu):
                traduire(modifie(changer), "16:9")
        with self.assertRaisesRegex(InvalidRequest, "ratio"):
            traduire(document(), "4:3")
        with self.assertRaisesRegex(InvalidRequest, "trop long"):
            traduire(document(cues=[{**CUE, "text": "mot " * 200}]), "9:16")

    def test_fichier_different_de_l_empreinte(self):
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "m.mp4")
            media.write_bytes(b"autre")
            with self.assertRaisesRegex(InvalidRequest, "empreinte"):
                MakeMyClip({}).rendre(document(), {"src": media}, "16:9", Path(dossier, "s.mp4"), Path(dossier))


class Son(unittest.TestCase):
    #: silence 1 s, voix 1 s, silence 1 s, voix 1 s, silence 1 s
    NIVEAUX = audio.energies(pcm((1000, 0), (1000, 8000), (1000, 0), (1000, 8000), (1000, 0)))

    def test_silences(self):
        self.assertEqual(audio.silences(self.NIVEAUX), [(0, 1000), (2000, 3000), (4000, 5000)])

    def test_recale_les_erreurs_de_whisper_autour_des_pauses(self):
        mots = [{"texte": "tot", "debut_ms": 300, "fin_ms": 1500},      # commence avant la voix
                {"texte": "avale", "debut_ms": 1500, "fin_ms": 2900},   # avale la pause
                {"texte": "date", "debut_ms": 2200, "fin_ms": 2600}]    # daté dans le silence
        recales = audio.recaler(mots, self.NIVEAUX)
        self.assertEqual([(m["debut_ms"], m["fin_ms"]) for m in recales],
                         [(1000, 1500), (1500, 2000), (3000, 3400)])

    def test_coupe_au_creux_entre_deux_mots_enchaines(self):
        niveaux = audio.energies(pcm((1000, 0), (500, 8000), (40, 600), (500, 8000), (1000, 0)))
        mots = [{"texte": "a", "debut_ms": 1000, "fin_ms": 1420}, {"texte": "b", "debut_ms": 1420, "fin_ms": 2040}]
        premier, second = audio.recaler(mots, niveaux)
        self.assertEqual(premier["fin_ms"], second["debut_ms"])
        self.assertIn(premier["fin_ms"], range(1500, 1540))

    def test_parole_non_transcrite(self):
        mots = [{"debut_ms": 1000, "fin_ms": 2000}]
        self.assertEqual(audio.parole_non_transcrite(mots, self.NIVEAUX), [{"debut_ms": 3000, "fin_ms": 4000}])

    def test_mots_de_whisper(self):
        brut = {"transcription": [{"text": t, "offsets": {"from": i * 100, "to": i * 100 + 90}}
                                  for i, t in enumerate(["", " Ça", " va", " ?", " [Musique]", "."])]}
        self.assertEqual([m["texte"] for m in mots_de_whisper(brut)], ["Ça", "va ?."])


class SousProcessus(unittest.TestCase):
    def test_erreurs_claires(self):
        python = shutil.which("python3")
        with self.assertRaisesRegex(ErreurMoteur, "délai"):
            MakeMyClip({}, delai_s=0.2)._lancer([python, "-c", "import time; time.sleep(5)"])
        with self.assertRaisesRegex(ErreurMoteur, "code 3"):
            MakeMyClip({})._lancer([python, "-c", "raise SystemExit(3)"])
        with self.assertRaisesRegex(DependencyMissing, "CF_WHISPER_PATH"):
            MakeMyClip({"CF_WHISPER_PATH": "/absent"}).transcrire(Path("x"), Path("y"))


def _outils_presents():
    cli = os.environ.get("CF_MAKEMYCLIP_CLI") or f"{os.environ.get('CF_OUTILS', '')}/makemyclip/dist/cli.js"
    return bool(Path(cli).is_file() and os.environ.get("MAKEMYCLIP_FFMPEG_PATH")
                and shutil.which(os.environ.get("CF_NODE", "node")))


@unittest.skipUnless(_outils_presents(), "MakeMyClip, Node ou ffmpeg absents (voir docs/moteur-montage.md)")
class RenduReel(unittest.TestCase):
    def test_export_vertical_avec_sous_titre(self):
        ffmpeg = os.environ["MAKEMYCLIP_FFMPEG_PATH"]
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "mire.mp4")
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=640x360:r=25:d=6", "-f", "lavfi",
                            "-i", "sine=f=300:d=6", "-shortest", "-pix_fmt", "yuv420p", str(media)], check=True)
            doc = document(sha=hashlib.sha256(media.read_bytes()).hexdigest(), cues=[CUE])
            sortie = MakeMyClip().rendre(doc, {"src": media}, "9:16", Path(dossier, "s.mp4"), Path(dossier, "t"))
            sonde = json.loads(subprocess.run(
                [str(Path(ffmpeg).with_name("ffprobe")), "-v", "error", "-show_entries",
                 "stream=width,height:format=duration", "-of", "json", str(sortie)],
                check=True, capture_output=True).stdout)
            self.assertEqual((sonde["streams"][0]["width"], sonde["streams"][0]["height"]), (1080, 1920))
            self.assertAlmostEqual(float(sonde["format"]["duration"]), 4.0, delta=0.15)
            self.assertEqual(list(Path(dossier, "t").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
