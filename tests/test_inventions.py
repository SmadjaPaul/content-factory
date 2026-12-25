"""Texte inventé par Whisper sur du son sans parole. Tous les sons sont fabriqués ici."""

import array
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

from content_factory.errors import InvalidRequest
from content_factory.moteurs.makemyclip import MakeMyClip

from .test_atelier import Cas, FauxMoteur

#: Ce que l'atelier a rendu en vrai sur 12 s sans parole.
INVENTE = [("Sous-titrage", 0, 5960), ("ST'", 5960, 7450), ("501", 7450, 12000)]
FAUX_WHISPER = """#!{python}
import json, sys
for son in (a for a in sys.argv[1:] if a.endswith(".wav")):
    with open(son + ".json", "w", encoding="utf-8") as f:
        json.dump({{"transcription": [{{"text": t, "offsets": {{"from": a, "to": b}}}} for t, a, b in {mots!r}]}}, f)
"""
#: Le job CI n'a pas ffmpeg : ce remplaçant rend le PCM du WAV fabriqué.
FAUX_FFMPEG = """#!{python}
import sys, wave
with wave.open(sys.argv[sys.argv.index("-i") + 1]) as son:
    sys.stdout.buffer.write(son.readframes(son.getnframes()))
"""
FAUX_VAD = """#!{python}
print({sortie!r})
"""


def ecrire(chemin, echantillon, secondes=12):
    with wave.open(str(chemin), "wb") as son:
        son.setparams((1, 2, 16000, 0, "NONE", ""))
        son.writeframes(array.array("h", [int(max(-32000, min(32000, echantillon(i / 16000))))
                                          for i in range(secondes * 16000)]).tobytes())


def silence(_):
    return 0


def bruit(_):
    return random.gauss(0, 3000)


def musique(t):
    accord = ((220, 277, 330), (196, 247, 294), (175, 220, 262))[int(t // 1.5) % 3]
    return 2500 * math.exp(-4 * (t % 0.5)) * sum(
        math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t) for f in accord)


class Transcription(unittest.TestCase):
    def transcrire(self, mots, segments=None, son=musique, detecteur=None, delai_s=3600):
        """``segments`` : nombre rendu par le faux détecteur ; ``None`` : pas de détecteur.
        ``detecteur`` : programme Python à sa place."""
        with tempfile.TemporaryDirectory() as dossier:
            source = Path(dossier, "source.wav")
            ecrire(source, son)
            modele = Path(dossier, "modele.bin")
            modele.write_bytes(b"x")
            env = {"PATH": os.environ["PATH"], "MAKEMYCLIP_WHISPER_MODEL": str(modele),
                   "CF_VAD_PATH": "/absent", "CF_VAD_MODELE": str(modele)}
            programmes = {"CF_WHISPER_PATH": FAUX_WHISPER.format(python=sys.executable, mots=mots),
                          "MAKEMYCLIP_FFMPEG_PATH": FAUX_FFMPEG.format(python=sys.executable)}
            if segments is not None:
                sortie = segments if isinstance(segments, str) else f"\nDetected {segments} speech segments:"
                programmes["CF_VAD_PATH"] = FAUX_VAD.format(python=sys.executable, sortie=sortie)
            if detecteur is not None:
                programmes["CF_VAD_PATH"] = f"#!{sys.executable}\n{detecteur}\n"
            for variable, texte in programmes.items():
                programme = Path(dossier, variable)
                programme.write_text(texte, "utf-8")
                programme.chmod(0o700)
                env[variable] = str(programme)
            moteur = MakeMyClip(env, delai_s=delai_s)
            rendu = moteur.transcrire(source, Path(dossier, "travail"))
            self.non_controlee = moteur.voix_non_controlee
            return [(m["texte"], bool(m.get("douteux"))) for m in rendu], [e["texte"] for e in getattr(moteur, "ecartes", [])]

    def test_silence(self):
        self.assertEqual(self.transcrire(INVENTE, 0, silence), ([], []))

    def test_musique_ou_bruit_sans_voix(self):
        for son in (musique, bruit):
            with self.subTest(son=son.__name__):
                self.assertEqual(self.transcrire(INVENTE, 0, son), ([], ["Sous-titrage ST' 501"]))

    def test_invention_connue_de_duree_normale_sans_voix(self):
        mots = [("Sous-titrage", 0, 900), ("Société", 900, 1500), ("Radio-Canada", 1500, 2400)]
        self.assertEqual(self.transcrire(mots, 0)[0], [])

    def test_vraie_parole_courte(self):
        self.assertEqual(self.transcrire([("Oui.", 1500, 1700)], 1), ([("Oui.", False)], []))

    def test_phrases_de_la_liste_reellement_prononcees(self):
        for phrase in (["Sous-titrage."], ["Merci", "d'avoir", "regardé."]):
            mots = [(t, 1500 + 400 * i, 1900 + 400 * i) for i, t in enumerate(phrase)]
            with self.subTest(phrase=phrase):
                self.assertEqual(self.transcrire(mots, 1), ([(t, False) for t in phrase], []))

    def test_autre_texte_sans_voix_garde_et_signale(self):
        self.assertEqual(self.transcrire([("Bonsoir", 1000, 1600)], 0), ([("Bonsoir", True)], []))

    def test_sans_detecteur_rien_n_est_retire(self):
        for segments in (None, "sortie inattendue"):
            with self.subTest(segments=segments):
                self.assertEqual(self.transcrire(INVENTE, segments),
                                 ([("Sous-titrage", True), ("ST'", True), ("501", True)], []))


    def test_detecteur_en_defaut_signale_sans_rien_retirer(self):
        cas = {"absent": {}, "plantage": {"detecteur": "raise SystemExit(3)"},
               "délai dépassé": {"detecteur": "import time; time.sleep(120)", "delai_s": 10},
               "sortie illisible": {"segments": "sortie inattendue"}}
        for nom, options in cas.items():
            with self.subTest(nom):
                mots, ecartes = self.transcrire(INVENTE, **options)
                self.assertEqual(([t for t, _ in mots], ecartes), (["Sous-titrage", "ST'", "501"], []))
                self.assertTrue(self.non_controlee)
        self.transcrire([("Oui.", 1500, 1700)], 1)
        self.assertFalse(self.non_controlee)


class Message(Cas):
    def atelier_invente(self, parle):
        class Moteur(FauxMoteur):
            def transcrire(self, *args, **kwargs):
                mots = super().transcrire(*args, **kwargs)
                self.ecartes = [{"texte": "Sous-titrage ST' 501", "debut_ms": 0, "fin_ms": 12000}]
                return mots if parle else []

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        return self.alice

    def importee(self):
        production = self.alice.creer_production("Démo")["production_id"]
        self.alice.importer(production, "rush.mp4")
        return production

    def test_plus_aucun_mot(self):
        atelier = self.atelier_invente(False)
        production = self.importee()
        with self.assertRaisesRegex(InvalidRequest, "aucune parole reconnue.*sans_parole.*Sous-titrage ST' 501"):
            atelier.monter(production)

    def test_sous_titres_non_controles_dits_a_chaque_version(self):
        class Moteur(FauxMoteur):
            voix_non_controlee = True

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        production = self.importee()
        attention = "sous-titres non contrôlés"
        self.assertIn(attention, self.alice.monter(production)["resume"][-1])
        [avertissement] = self.alice.lire_montage(production)["avertissements"]
        self.assertIn(attention, avertissement)
        coupe = [{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}]
        self.assertIn(avertissement, self.alice.corriger(production, coupe, "début", 1)["resume"])
        self.assertIn(avertissement, self.alice.lister_versions(production)[-1]["resume"])

    def test_sous_titres_controles_sans_avertissement(self):
        production = self.importee()
        self.alice.monter(production)
        self.assertEqual(self.alice.lire_montage(production)["avertissements"], [])

    def test_resume_quand_d_autres_mots_restent(self):
        atelier = self.atelier_invente(True)
        resume = atelier.monter(self.importee())["resume"]
        self.assertIn("Sous-titrage ST' 501", resume[1])


VAD = shutil.which(os.environ.get("CF_VAD_PATH") or "whisper-vad-speech-segments")
MODELE_VAD = os.environ.get("CF_VAD_MODELE", "")
WHISPER = os.environ.get("MAKEMYCLIP_WHISPER_MODEL", "")
DETECTEUR = bool(VAD) and Path(MODELE_VAD).is_file()


@unittest.skipUnless(DETECTEUR, "détecteur de voix ou CF_VAD_MODELE absent")
class DetecteurReel(unittest.TestCase):
    def test_musique_bruit_et_silence_sans_voix(self):
        with tempfile.TemporaryDirectory() as dossier:
            son = Path(dossier, "son.wav")
            for signal in (musique, bruit, silence):
                with self.subTest(son=signal.__name__):
                    ecrire(son, signal)
                    self.assertIs(MakeMyClip()._voix(son), False)


@unittest.skipUnless(DETECTEUR and Path(WHISPER).is_file() and shutil.which("whisper-cli")
                     and shutil.which("say") and shutil.which("ffmpeg"), "modèles réels ou voix « say » absents")
class ParcoursReel(unittest.TestCase):
    def transcrire(self, dossier, son):
        moteur = MakeMyClip()
        return " ".join(m["texte"] for m in moteur.transcrire(son, Path(dossier))), getattr(moteur, "ecartes", [])

    def test_musique_puis_phrases_dites(self):
        with tempfile.TemporaryDirectory() as dossier:
            son = Path(dossier, "musique.wav")
            ecrire(son, musique)
            self.assertEqual(self.transcrire(dossier, son)[0], "")
            for rang, phrase in enumerate(("Oui.", "Sous-titrage.", "Merci d'avoir regardé.")):
                brut, son = Path(dossier, f"{rang}.aiff"), Path(dossier, f"{rang}.wav")
                subprocess.run(["say", "-v", "Thomas", "-o", brut, phrase], check=True)
                subprocess.run(["ffmpeg", "-v", "error", "-i", brut, "-af", "adelay=1500,apad=pad_dur=3",
                                "-ar", "16000", "-ac", "1", son], check=True)
                with self.subTest(phrase=phrase):
                    texte, ecartes = self.transcrire(dossier, son)
                    self.assertEqual((texte.rstrip("."), ecartes), (phrase.rstrip("."), []))
