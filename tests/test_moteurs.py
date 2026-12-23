"""Moteur MakeMyClip (PRD-210). Sans outil externe, sauf `RenduReel`, ignoré s'ils manquent."""

import array
import copy
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from content_factory.errors import ContentFactoryError, DependencyMissing, InvalidRequest
from content_factory.moteurs import ErreurMoteur, MakeMyClip, audio
from content_factory.moteurs.aligneur import Placement, appliquer
from content_factory.moteurs.makemyclip import _publier, lots, mots_de_whisper, traduire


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
                     "object_ref": {"bucket": "b", "key": "k"}, "duration_ms": max(10000, *(b for _, b in plans))}],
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
        # Une pause avant 15 s vaut mieux qu'une coupe dans la voix ; pas de miette à la fin.
        niveaux = audio.energies(pcm((13500, 8000), (1000, 0), (16000, 8000)))
        self.assertEqual(audio.troncons(niveaux), [(0, 14000), (14000, 30500)])
        morceaux = audio.troncons(audio.energies(pcm((28020, 8000))))
        self.assertGreaterEqual(min(b - a for a, b in morceaux), 5000)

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
            traduire(document(cues=[{**CUE, "text": "mot " * 600}]), "9:16")

    def test_entrees_non_conformes(self):
        def avec(**champs):
            return {**document(), **champs}

        gains = [avec(audio={"mix": [{"clip_id": "son-p1", "gain_db": g}]}) for g in (1e9, 6000, float("nan"), "3")]
        cas = [(d, None) for d in [None, "x", avec(tracks=[None]), avec(audio=[1]), avec(correction=[1]),
                                   avec(correction={"cadrage": {"p1": {"x": 9}}}), *gains]]
        cas += [(document(), c) for c in ("abc", {"x": float("nan")}, {"y": 2}, {"fit": "zoom"})]
        for doc, cadrage in cas:
            with self.subTest(doc=str(doc)[-80:], cadrage=cadrage), self.assertRaises(ContentFactoryError):
                traduire(doc, "9:16", cadrage)

    def test_caracteres_refuses(self):
        for texte in ("a\x00b", "a \ud800", "\u202eabc", "a\u200fb"):
            with self.subTest(repr(texte)), self.assertRaises(ContentFactoryError):
                traduire(document(cues=[{**CUE, "text": texte}]), "16:9")

    def test_mot_ou_sous_titre_long_reparti_sur_plusieurs_lignes(self):
        for texte in ("x" * 90, "extraordinairement " * 11):
            lignes = traduire(document(cues=[{**CUE, "text": texte.strip()}]), "9:16")["tracks"][1]["clips"]
            self.assertGreater(len(lignes), 1)
            self.assertEqual("".join(c["text"] for c in lignes).replace(" ", ""), texte.replace(" ", ""))
            self.assertGreater(min(c["style"]["baselineY"] for c in lignes), 0)

    def test_sortie_qui_ecraserait_un_media_ou_un_dossier(self):
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "m.mp4")
            media.write_bytes(b"original")
            lien, dur = Path(dossier, "lien.mp4"), Path(dossier, "dur.mp4")
            lien.symlink_to(media)
            os.link(media, dur)
            faux = shutil.which("true")
            moteur = MakeMyClip({"CF_NODE": faux, "CF_MAKEMYCLIP_CLI": faux, "MAKEMYCLIP_FFMPEG_PATH": faux})
            doc = document(sha=hashlib.sha256(b"original").hexdigest())
            for sortie in (media, lien, dur, Path(dossier)):
                with self.subTest(sortie.name), self.assertRaisesRegex(InvalidRequest, "sortie"):
                    moteur.rendre(doc, {"src": media}, "16:9", sortie, Path(dossier, "t"))
            self.assertEqual(media.read_bytes(), b"original")

    def test_fichier_different_de_l_empreinte(self):
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "m.mp4")
            media.write_bytes(b"autre")
            with self.assertRaisesRegex(InvalidRequest, "empreinte"):
                MakeMyClip({}).rendre(document(), {"src": media}, "16:9", Path(dossier, "s.mp4"), Path(dossier))


class Lots(unittest.TestCase):
    def composition(self, plans=14):
        clips = tuple((i * 600, i * 600 + 400) for i in range(plans))
        cues = [{"index": 1, "in_ms": 2000, "out_ms": 3000, "text": "à cheval"},
                {"index": 2, "in_ms": 5200, "out_ms": 5400, "text": "fin"}][:2 if plans > 7 else 0]
        return traduire(document(clips, cues=cues), "16:9")

    def test_images_sous_titres_et_volume(self):
        comp = self.composition()
        parties = lots(comp)
        self.assertEqual([len(p["tracks"][0]["clips"]) for p in parties], [6, 6, 2])
        for partie in parties:
            self.assertIsNone(partie["loudness"])
            self.assertEqual(partie["tracks"][0]["clips"][0]["startSec"], 0)
        total = sum(c["sourceOutSec"] - c["sourceInSec"] for p in parties for c in p["tracks"][0]["clips"])
        self.assertAlmostEqual(total, 14 * 0.4)
        textes = [[(t["text"], t["startSec"], t["durationSec"]) for t in p["tracks"][1]["clips"]]
                  if len(p["tracks"]) > 1 else [] for p in parties]
        # Le sous-titre à cheval (2,0 à 3,0 s, jonction à 2,4 s) est partagé sans trou.
        self.assertEqual(textes, [[("à cheval", 2.0, 0.4)], [("à cheval", 0.0, 0.6)], [("fin", 0.4, 0.2)]])

    def test_petit_montage_inchange_et_lot_borne_en_duree(self):
        comp = self.composition(3)
        self.assertEqual(lots(comp), [comp])
        self.assertEqual(len(lots(comp, duree_max_ms=800)), 2)

    def test_disque_plein_refuse_avant_tout_lancement(self):
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "m.mp4")
            media.write_bytes(b"x")
            faux = shutil.which("false")
            moteur = MakeMyClip({"CF_NODE": faux, "CF_MAKEMYCLIP_CLI": faux, "MAKEMYCLIP_FFMPEG_PATH": faux})
            doc = document(sha=hashlib.sha256(b"x").hexdigest())
            with mock.patch("shutil.disk_usage", return_value=shutil._ntuple_diskusage(10**9, 10**9, 1000)), \
                    self.assertRaisesRegex(ErreurMoteur, "espace disque insuffisant"):
                moteur.rendre(doc, {"src": media}, "16:9", Path(dossier, "s.mp4"), Path(dossier, "t"))
            self.assertEqual(list(Path(dossier, "t").iterdir()), [])

    def test_echec_d_un_lot_ne_laisse_rien(self):
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "m.mp4")
            media.write_bytes(b"x")
            faux = shutil.which("false")
            moteur = MakeMyClip({"CF_NODE": faux, "CF_MAKEMYCLIP_CLI": str(media), "MAKEMYCLIP_FFMPEG_PATH": faux})
            doc = document(tuple((i * 600, i * 600 + 400) for i in range(14)), sha=hashlib.sha256(b"x").hexdigest())
            with self.assertRaises(ErreurMoteur):
                moteur.rendre(doc, {"src": media}, "16:9", Path(dossier, "s.mp4"), Path(dossier, "t"))
            self.assertEqual(list(Path(dossier, "t").iterdir()), [])


class PlanLong(unittest.TestCase):
    def test_decoupe_en_troncons_contigus_alignes(self):
        cues = [{"index": 1, "in_ms": 49000, "out_ms": 51000, "text": "à cheval"}]
        comp = traduire(document(((1000, 151000),), cues=cues), "9:16", {"x": 0.7})
        comp["tracks"][0]["clips"][0]["effects"] = [{"type": "volume", "gain": 0.5},
                                                    {"type": "fadeIn", "durationSec": 0.5},
                                                    {"type": "fadeOut", "durationSec": 1.0}]
        parties = lots(comp)
        plans = [p["tracks"][0]["clips"][0] for p in parties]
        self.assertEqual([(c["sourceInSec"], c["sourceOutSec"]) for c in plans], [(1, 51), (51, 101), (101, 151)])
        self.assertEqual([c["suite"] for c in plans], [False, True, True])
        self.assertEqual([c["transform"] for c in plans], [{"x": 0.7, "y": 0.5}] * 3)
        self.assertEqual([[e["type"] for e in c["effects"]] for c in plans],
                         [["volume", "fadeIn"], ["volume"], ["volume", "fadeOut"]])
        self.assertEqual([[(t["startSec"], t["durationSec"]) for t in p["tracks"][1]["clips"]]
                          if len(p["tracks"]) > 1 else [] for p in parties], [[(49, 1)], [(0, 1)], []])

    def test_pas_de_miette_ni_de_demi_image(self):
        for duree in (60040, 123480, 599960):
            durees = [round((c["sourceOutSec"] - c["sourceInSec"]) * 1000)
                      for p in lots(traduire(document(((0, duree),)), "16:9")) for c in p["tracks"][0]["clips"]]
            self.assertEqual(sum(durees), duree)
            self.assertTrue(all(30000 <= d <= 60000 and d % 40 == 0 for d in durees), durees)

    def test_volume_cible_borne(self):
        for cible in (-31, -8, -70, float("nan")):
            with self.subTest(cible), self.assertRaisesRegex(InvalidRequest, "loudness_lufs"):
                traduire({**document(), "audio": {"loudness_lufs": cible}}, "16:9")
        for cible in (-30, -9):
            doc = {**document(), "audio": {"loudness_lufs": cible}}
            self.assertEqual(traduire(doc, "16:9")["loudness"], {"targetLufs": cible})


class Ecriture(unittest.TestCase):
    def test_publication_entiere_ou_rien(self):
        with tempfile.TemporaryDirectory() as dossier:
            sortie = Path(dossier, "s.mp4")
            sortie.write_bytes(b"ancien")
            with self.assertRaises(FileNotFoundError):
                _publier(Path(dossier, "absent"), sortie)
            self.assertEqual(sortie.read_bytes(), b"ancien")
            source = Path(dossier, "neuf")
            source.write_bytes(b"neuf")
            _publier(source, sortie)
            self.assertEqual(sortie.read_bytes(), b"neuf")
            self.assertEqual(sorted(p.name for p in Path(dossier).iterdir()), ["s.mp4"])

    def test_la_publication_suit_le_umask(self):
        with tempfile.TemporaryDirectory() as dossier:
            ancien = os.umask(0o027)
            try:
                source = Path(dossier, "neuf")
                source.write_bytes(b"neuf")
                _publier(source, Path(dossier, "s.mp4"))
            finally:
                os.umask(ancien)
            self.assertEqual(Path(dossier, "s.mp4").stat().st_mode & 0o777, 0o640)

    def test_erreur_disque_devient_erreur_metier(self):
        with tempfile.TemporaryDirectory() as dossier:
            fichier = Path(dossier, "f")
            fichier.write_bytes(b"x")
            with self.assertRaisesRegex(ErreurMoteur, "écriture ou lecture impossible"):
                with MakeMyClip({})._jetable(fichier / "sous", "t-"):
                    pass

    def test_sigterm_entre_deux_sous_processus_nettoie(self):
        with tempfile.TemporaryDirectory() as dossier:
            code = ("import os, signal, sys, time\n"
                    "from content_factory.moteurs.makemyclip import MakeMyClip\n"
                    "m = MakeMyClip({})\n"
                    "with m._jetable(sys.argv[1], 'rendu-'), m._jetable(sys.argv[1], 'lot-'):\n"
                    "    m._lancer(['true'])\n"
                    "    os.kill(os.getpid(), signal.SIGTERM)\n"
                    "    time.sleep(5)\n")
            fin = subprocess.run([sys.executable, "-c", code, dossier], cwd=Path(__file__).parents[1], timeout=30)
            self.assertEqual((fin.returncode, list(Path(dossier).iterdir())), (143, []))


class ImageManquante(unittest.TestCase):
    """`_assembler` avec de faux ffmpeg et ffprobe : un « média » contient son nombre d'images."""

    FFMPEG = """
import sys, pathlib
a = sys.argv[1:]
sortie = pathlib.Path(a[-1])
open(__file__ + ".journal", "a").write(" ".join(a) + "\\n")
if "print_format=json" in " ".join(a):
    champs = '"input_i":"-inf","input_tp":"-inf","input_lra":"0","input_thresh":"-inf","target_offset":"0"'
    print("{" + champs + "}", file=sys.stderr)
elif sortie.suffix == ".pcm":
    sortie.write_bytes(b"0000")
elif "concat" in a:
    liste = pathlib.Path("images.txt").read_text().split("'")[1::2]
    sortie.write_text(str(sum(int(pathlib.Path(nom).read_text()) for nom in liste)))
elif "-frames:v" in a:
    sortie.write_text(a[a.index("-frames:v") + 1])
else:
    sortie.write_text(pathlib.Path(a[a.index("-i") + 1]).read_text())
"""

    def assembler(self, dossier, ecarts):
        for nom, code in (("ffmpeg", self.FFMPEG), ("ffprobe", "import sys\nprint(open(sys.argv[-1]).read())")):
            outil = Path(dossier, nom)
            outil.write_text(f"#!{sys.executable}\n{code}\n")
            outil.chmod(0o755)
        composition = traduire(document(tuple((i * 600, i * 600 + 400) for i in range(14))), "16:9")
        attendues = iter(n + e for n, e in zip((60, 60, 20), ecarts))
        travail = Path(dossier, "travail")
        travail.mkdir()
        MakeMyClip({})._assembler(str(Path(dossier, "ffmpeg")), travail, composition, lots(composition),
                                  lambda partie, lot: lot.write_text(str(next(attendues))), travail / "export.mp4")
        journal = Path(dossier, "ffmpeg.journal").read_text().splitlines()
        return (travail / "export.mp4").read_text(), [ligne for ligne in journal if ligne.endswith(".image.mp4")]

    def test_seul_le_lot_ampute_est_complete_a_la_longueur_attendue(self):
        with tempfile.TemporaryDirectory() as dossier:
            total, images = self.assembler(dossier, (-1, 0, -1))
        self.assertEqual(total, "140")
        self.assertEqual(["-c copy" in ligne for ligne in images], [False, True, False])
        for ligne, n in ((images[0], 60), (images[2], 20)):
            self.assertIn("-vf fps=25:start_time=0,tpad=stop_mode=clone:stop_duration=1", ligne)
            self.assertIn(f"-frames:v {n} ", ligne)

    def test_l_export_d_un_seul_tenant_est_controle_de_meme(self):
        with tempfile.TemporaryDirectory() as dossier:
            self.assembler(dossier, (0, 0, 0))
            ffmpeg, lot, sortie = (str(Path(dossier, "ffmpeg")), Path(dossier, "lot.mp4"), Path(dossier, "s.mp4"))
            completer = MakeMyClip({})._completer
            lot.write_text("49")
            completer(ffmpeg, lot, sortie, 50, 25, son=True)
            self.assertEqual(sortie.read_text(), "50")
            ligne = Path(dossier, "ffmpeg.journal").read_text().splitlines()[-1]
            self.assertIn("-map 0:a:0 -c:a copy", ligne)
            lot.write_text("50")
            completer(ffmpeg, lot, sortie, 50, 25, son=True)
            self.assertFalse(lot.exists())
            lot.write_text("48")
            with self.assertRaisesRegex(ErreurMoteur, "incomplet"):
                completer(ffmpeg, lot, sortie, 50, 25, son=True)

    def test_tout_autre_ecart_est_refuse(self):
        for ecarts in ((-2, 0, 0), (0, -30, 0), (0, 0, 1)):
            with self.subTest(ecarts), tempfile.TemporaryDirectory() as dossier:
                with self.assertRaisesRegex(ErreurMoteur, "incomplet"):
                    self.assembler(dossier, ecarts)


class Pause(unittest.TestCase):
    def composition(self):
        doc = document()
        for piste in doc["tracks"][:2]:
            for clip in piste["clips"][1:]:
                clip["start_ms"] += 600
                clip["pause_avant_ms"] = 600
        doc["duration_ms"] = doc["output"]["duration_ms"] = doc["duration_ms"] + 600
        return doc

    def test_la_pause_devient_un_plan_fige(self):
        clips = traduire(self.composition(), "16:9")["tracks"][0]["clips"]
        self.assertEqual([2.0, 0.6, 2.0], [round(c["sourceOutSec"] - c["sourceInSec"], 3) for c in clips])
        self.assertEqual([0.0, 2.0, 2.6], [c["startSec"] for c in clips])

    def test_un_montage_sans_pause_est_rendu_comme_avant(self):
        ancien = document()
        sans = traduire(ancien, "16:9")
        self.assertNotIn("pause", json.dumps(sans))
        for piste in ancien["tracks"][:2]:
            for clip in piste["clips"]:
                clip["pause_avant_ms"] = 0
        self.assertEqual(sans, traduire(ancien, "16:9"))
        moteur = MakeMyClip({})
        with mock.patch.object(moteur, "_lancer") as lancer:
            self.assertEqual({}, moteur._figer("ffmpeg", Path("travail"), sans, {}))
        lancer.assert_not_called()

    def test_un_trou_non_declare_reste_refuse(self):
        doc = self.composition()
        for piste in doc["tracks"][:2]:
            del piste["clips"][1]["pause_avant_ms"]
        with self.assertRaisesRegex(InvalidRequest, "trou"):
            traduire(doc, "16:9")

    def figer(self, silences, son=True):
        moteur, appels = MakeMyClip({}), []
        composition = traduire(self.composition(), "16:9")
        source = composition["tracks"][0]["clips"][1]["source_id"]
        with mock.patch.object(moteur, "pauses", return_value=silences), \
                mock.patch.object(moteur, "_a_du_son", return_value=son), \
                mock.patch.object(moteur, "_lancer", side_effect=lambda c, **k: appels.append(c)):
            prepares = moteur._figer("ffmpeg", Path("travail"), composition, {source: Path("source.mp4")})
        clip = composition["tracks"][0]["clips"][1]
        self.assertEqual(("pause-0", 0.0, 0.6), (clip["source_id"], clip["sourceInSec"], clip["sourceOutSec"]))
        self.assertEqual(["pause-0"], list(prepares))
        self.assertNotIn("pause", clip)
        return " ".join(appels[0])

    def test_fond_pris_dans_le_silence_le_plus_proche(self):
        commande = self.figer([{"debut_ms": 100, "fin_ms": 600}, {"debut_ms": 2500, "fin_ms": 2900}])
        self.assertIn("-ss 2.520 -t 0.360 -i source.mp4", commande)
        self.assertIn("aloop=loop=-1", commande)
        self.assertIn("-frames:v 15", commande)

    def test_cotes_pairs_et_source_sans_son(self):
        commande = self.figer([{"debut_ms": 100, "fin_ms": 600}], son=False)
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", commande)
        self.assertIn("anullsrc", commande)

    def test_sans_silence_mesure_la_pause_est_muette(self):
        commande = self.figer([{"debut_ms": 100, "fin_ms": 200}])
        self.assertIn("anullsrc", commande)
        self.assertEqual(1, commande.count("-i source.mp4"))


class Alignement(unittest.TestCase):
    MOTS = [{"texte": t, "debut_ms": a, "fin_ms": b}
            for t, a, b in (("Une", 0, 60), ("mot ?", 60, 900), ("fin", 900, 1500))]
    FACTICE = """#!{python}
import json, sys, pathlib
a = sys.argv
d = json.loads(pathlib.Path(a[a.index("--batch") + 1]).read_text("utf-8"))
assert d["words"] == ["Une", "mot?", "fin"] and len(d["anchors"]) == 3
pathlib.Path(a[a.index("-o") + 1]).write_text(json.dumps(
    {{"clip_id": d["clip_id"], "intervals": [[0.1, 0.404], [0.398, 0.8], None], "presence": [0.99, 0.2, 0.0]}}))
sys.exit({code})
"""

    def aligner(self, code=0, **env):
        with tempfile.TemporaryDirectory() as dossier:
            programme, modele = Path(dossier, "aligneur"), Path(dossier, "modele.gguf")
            programme.write_text(self.FACTICE.format(python=sys.executable, code=code), "utf-8")
            programme.chmod(0o755)
            modele.write_bytes(b"x")
            env = {"CF_FUSEALIGN": str(programme), "CF_FUSEALIGN_MODELE": str(modele), **env}
            moteur = MakeMyClip({c: v for c, v in env.items() if v})
            mots = moteur._aligner(bytes(2 * 16 * 2000), self.MOTS, Path(dossier, "travail"))
            self.assertEqual([], list(Path(dossier).glob("travail/*")))
            return mots

    def test_dates_alignees_et_mots_douteux(self):
        mots = self.aligner()
        self.assertEqual([(100, 400), (400, 800), (900, 1500)], [(m["debut_ms"], m["fin_ms"]) for m in mots])
        self.assertEqual([False, True, True], [m.get("douteux", False) for m in mots])
        self.assertEqual(["Une", "mot ?", "fin"], [m["texte"] for m in mots])

    def test_sans_reglage_les_dates_whisper(self):
        self.assertEqual(self.MOTS, self.aligner(CF_FUSEALIGN="", CF_FUSEALIGN_MODELE=""))

    def test_repli_annonce_si_l_outil_manque_ou_echoue(self):
        for cas in ({"CF_FUSEALIGN": "/absent"}, {"CF_FUSEALIGN_MODELE": "/absent"}, {"code": 1}):
            with self.subTest(cas), self.assertLogs("content_factory.moteurs.makemyclip", "WARNING") as journal:
                self.assertEqual(self.MOTS, self.aligner(**cas))
                self.assertIn("dates Whisper conservées", journal.output[0])

    def test_dates_bornees_et_ordonnees(self):
        places = [Placement((1.0, 1.0), 1.0), Placement((0.2, 0.3), 1.0), Placement((5.0, 6.0), 1.0)]
        mots = appliquer(self.MOTS, places, 1500)
        for avant, apres in zip(mots, mots[1:]):
            self.assertLessEqual(avant["fin_ms"], apres["debut_ms"])
        self.assertTrue(all(0 <= m["debut_ms"] < m["fin_ms"] for m in mots))
        self.assertLess(mots[-1]["debut_ms"], 1500)

    def mots(self, *dates):
        return [{"texte": f"m{i}", "debut_ms": a, "fin_ms": b} for i, (a, b) in enumerate(dates)]

    def valides(self, mots, duree_ms):
        fin = 0
        for mot in mots:
            self.assertTrue(fin <= mot["debut_ms"] < mot["fin_ms"] <= duree_ms, (fin, mot))
            fin = mot["fin_ms"]

    def test_une_date_aberrante_n_entraine_pas_les_voisins(self):
        mots = self.mots((0, 400), (400, 800), (800, 1200), (1200, 1600), (1600, 2000))
        justes = [(0.0, 0.4), (0.4, 0.8), (0.8, 1.2), (1.2, 1.6), (1.6, 2.0)]
        for aberrant in ((9.0, 9.2), (0.0, 0.1), (0.8, 9.0)):
            with self.subTest(aberrant):
                places = [Placement(aberrant if i == 2 else d, 1.0) for i, d in enumerate(justes)]
                rendu = appliquer(mots, places, 10_000)
                self.assertEqual([(m["debut_ms"], m["fin_ms"]) for m in mots],
                                 [(m["debut_ms"], m["fin_ms"]) for m in rendu])
                self.assertEqual([2], [i for i, m in enumerate(rendu) if m.get("douteux")])

    def test_fin_de_fichier_sans_chevauchement(self):
        rendu = appliquer(self.mots((0, 100), (100, 200)),
                          [Placement((1.995, 2.0), 1.0), Placement((1.0, 1.2), 1.0)], 2000)
        self.valides(rendu, 2000)
        hasard = random.Random(0)
        for _ in range(500):
            n = hasard.randint(1, 30)
            places = []
            for _ in range(n):
                a = hasard.uniform(-0.1, 2.5)
                places.append(Placement(None if hasard.random() < 0.1 else (a, a + hasard.uniform(-0.05, 0.8)), 1.0))
            departs = sorted(hasard.randrange(0, 1990, 10) for _ in range(n))
            rendu = appliquer(self.mots(*((a, a + 10) for a in departs)), places, 2000)
            self.assertEqual(len(rendu), n)
            self.valides(rendu, 2000)

    def test_un_mot_au_milieu_d_un_silence_est_douteux(self):
        rendu = appliquer(self.mots((0, 400), (400, 800)),
                          [Placement((0.0, 0.4), 1.0), Placement((0.5, 0.7), 1.0)], 1000, [(450, 900)])
        self.assertEqual([False, True], [m.get("douteux", False) for m in rendu])

    def test_datage_dit_d_ou_viennent_les_dates(self):
        moteur = MakeMyClip({})
        with self.assertNoLogs("content_factory.moteurs.makemyclip"):
            moteur._aligner(bytes(64000), self.MOTS, Path("inutile"))
        self.assertEqual("whisper", moteur.datage["dates"])
        self.assertIn("aucun aligneur", moteur.datage["raison"])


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

    def test_mots_dates_dans_le_silence_final(self):
        niveaux = audio.energies(pcm((500, 0), (20000, 8000), (2000, 0)))
        dates = [(600, 900), (19800, 20300), (21500, 21900), (22000, 22300), (30000, 30500)]
        mots = audio.recaler([{"texte": str(a), "debut_ms": a, "fin_ms": b} for a, b in dates], niveaux)
        # « 21500 » prend la place restante ; les suivants sont écartés, « 19800 » n'est pas écrasé.
        self.assertEqual([m["texte"] for m in mots], ["600", "19800", "21500"])
        self.assertGreaterEqual(mots[1]["fin_ms"] - mots[1]["debut_ms"], 500)
        self.assertEqual(mots[-1]["fin_ms"], 20500)
        libre = audio.recaler([{"texte": "fin", "debut_ms": 21000, "fin_ms": 21300}], niveaux)
        self.assertEqual((libre[0]["debut_ms"], libre[0]["fin_ms"]), (20200, 20500))

    def test_sortie_toujours_triee_et_bornee(self):
        hasard = random.Random(1)
        for _ in range(300):
            niveaux = [hasard.choice([-90.0, -20.0, -35.0]) for _ in range(hasard.randint(1, 300))]
            duree = len(niveaux) * 10
            departs = sorted(hasard.randrange(duree + 500) for _ in range(hasard.randint(1, 12)))
            fin = 0
            for mot in audio.recaler([{"debut_ms": d, "fin_ms": d + hasard.choice([10, 300, 1500])}
                                      for d in departs], niveaux):
                self.assertTrue(fin <= mot["debut_ms"] < mot["fin_ms"] <= duree, (mot, fin, duree))
                fin = mot["fin_ms"]

    def test_parole_non_transcrite(self):
        mots = [{"debut_ms": 1000, "fin_ms": 2000}]
        self.assertEqual(audio.parole_non_transcrite(mots, self.NIVEAUX), [{"debut_ms": 3000, "fin_ms": 4000}])

    def test_mots_de_whisper(self):
        brut = {"transcription": [{"text": t, "offsets": {"from": i * 100, "to": i * 100 + 90}}
                                  for i, t in enumerate(["", " Ça", " va", " ?", " [Musique]", "."])]}
        self.assertEqual([m["texte"] for m in mots_de_whisper(brut)], ["Ça", "va ?."])


class SousProcessus(unittest.TestCase):
    def test_le_delai_arrete_aussi_les_petits_fils(self):
        with tempfile.TemporaryDirectory() as dossier:
            temoin = Path(dossier, "pid")
            code = ("import subprocess; p = subprocess.Popen(['sleep', '30']); "
                    f"open({str(temoin)!r}, 'w').write(str(p.pid))")
            with self.assertRaisesRegex(ErreurMoteur, "délai"):
                MakeMyClip({}, delai_s=1)._lancer([sys.executable, "-c", code])
            for _ in range(100):
                try:
                    os.kill(int(temoin.read_text()), 0)
                except ProcessLookupError:
                    return
                time.sleep(0.05)
            self.fail("le petit-fils tourne encore")

    def test_transcrire_numerote_a_partir_de_premier_id(self):
        with tempfile.TemporaryDirectory() as dossier:
            def outil(nom, code):
                chemin = Path(dossier, nom)
                chemin.write_text(f"#!{sys.executable}\nimport sys, json, math, array\n{code}\n")
                chemin.chmod(0o755)
                return str(chemin)

            son = outil("ffmpeg", "sys.stdout.buffer.write(array.array('h', "
                                  "[int(8000 * math.sin(i * 0.3)) for i in range(32000)]).tobytes())")
            whisper = outil("whisper", "for f in sys.argv:\n    if f.endswith('.wav'):\n"
                                       "        json.dump({'transcription': [{'text': 'oui', "
                                       "'offsets': {'from': 100, 'to': 500}}]}, open(f + '.json', 'w'))")
            media = Path(dossier, "m")
            media.write_bytes(b"x")
            mots = MakeMyClip({"MAKEMYCLIP_FFMPEG_PATH": son, "CF_WHISPER_PATH": whisper,
                               "MAKEMYCLIP_WHISPER_MODEL": str(media)}).transcrire(
                media, Path(dossier, "t"), source_id="b", premier_id=40)
            self.assertEqual([(m["id"], m["source_id"]) for m in mots], [(40, "b")])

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

    def test_pause_au_milieu_images_duree_et_son(self):
        ffmpeg = os.environ["MAKEMYCLIP_FFMPEG_PATH"]
        ffprobe = str(Path(ffmpeg).with_name("ffprobe"))
        for ratio, taille in (("16:9", (1920, 1080)), ("9:16", (1080, 1920))):
            with self.subTest(ratio), tempfile.TemporaryDirectory() as dossier:
                # Mire qui change à chaque image ; son fort, sauf un fond faible de 2 à 3 s.
                media = Path(dossier, "mire.mp4")
                subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=640x360:r=25:d=6",
                                "-f", "lavfi", "-i", "sine=f=300:d=6", "-af",
                                "volume='if(between(t,2,3),0.02,1)':eval=frame", "-shortest",
                                "-pix_fmt", "yuv420p", str(media)], check=True)
                doc = document(sha=hashlib.sha256(media.read_bytes()).hexdigest())
                for piste in doc["tracks"][:2]:
                    piste["clips"][1].update(start_ms=2600, pause_avant_ms=600)
                doc["duration_ms"] = doc["output"]["duration_ms"] = 4600
                sortie = MakeMyClip().rendre(doc, {"src": media}, ratio, Path(dossier, "s.mp4"), Path(dossier, "t"))
                image, son = json.loads(subprocess.run(
                    [ffprobe, "-v", "error", "-show_entries", "stream=width,height,nb_frames,duration",
                     "-of", "json", str(sortie)], check=True, capture_output=True).stdout)["streams"]
                self.assertEqual((image["width"], image["height"]), taille)
                self.assertEqual(int(image["nb_frames"]), 115)
                self.assertAlmostEqual(float(image["duration"]), 4.6, delta=0.001)
                self.assertAlmostEqual(float(son["duration"]), 4.6, delta=0.03)

                def mesurer(*filtres):
                    return subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", str(sortie), *filtres,
                                           "-f", "null", "-"], check=True, capture_output=True, text=True).stderr

                def volume(debut):
                    rapport = mesurer("-af", f"atrim={debut}:{debut + 0.4},volumedetect", "-vn")
                    return float(rapport.split("mean_volume:")[1].split("dB")[0])

                self.assertLess(volume(2.1), volume(0.5) - 20)  # la pause porte le fond, pas la voix
                self.assertGreater(volume(2.1), -80)  # et pas un silence numérique
                fige = mesurer("-vf", "freezedetect=n=-50dB:d=0.4", "-an")
                self.assertAlmostEqual(float(fige.split("freeze_start:")[1].split()[0]), 2.0, delta=0.08)
                self.assertEqual(list(Path(dossier, "t").iterdir()), [])

    def test_montage_de_plusieurs_lots_garde_images_et_duree(self):
        ffmpeg = os.environ["MAKEMYCLIP_FFMPEG_PATH"]
        with tempfile.TemporaryDirectory() as dossier:
            media = Path(dossier, "mire.mp4")
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=10", "-f", "lavfi",
                            "-i", "sine=f=300:d=10", "-shortest", "-pix_fmt", "yuv420p", str(media)], check=True)
            doc = document(tuple((i * 1000, i * 1000 + 440) for i in range(8)),
                           sha=hashlib.sha256(media.read_bytes()).hexdigest(), cues=[CUE])
            sortie = MakeMyClip().rendre(doc, {"src": media}, "16:9", Path(dossier, "s.mp4"), Path(dossier, "t"))
            sonde = json.loads(subprocess.run(
                [str(Path(ffmpeg).with_name("ffprobe")), "-v", "error", "-show_entries",
                 "stream=nb_frames,duration", "-of", "json", str(sortie)], check=True, capture_output=True).stdout)
            image, son = sonde["streams"]
            self.assertEqual(int(image["nb_frames"]), 88)
            self.assertAlmostEqual(float(image["duration"]), 3.52, delta=0.001)
            self.assertAlmostEqual(float(son["duration"]), 3.52, delta=0.03)
            self.assertEqual(list(Path(dossier, "t").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
