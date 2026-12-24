"""Sous-titres de la voix off (PLT-1083).

Les règles se testent sans outil externe, avec une transcription imposée. La mesure de l'écart entre
le mot affiché et le mot prononcé exige la vraie voix Kokoro, MakeMyClip et le modèle Whisper.
"""

import array
import hashlib
import os
import tempfile
import unittest
import wave
from pathlib import Path

from content_factory.atelier import Atelier
from content_factory.errors import ConflictError, ContentFactoryError, InvalidRequest
from content_factory.moteurs.makemyclip import traduire
from content_factory.sous_titres_voix import dater, mots_ecrits, sous_titres
from tests import test_voix_montage as montage
from tests.test_atelier import Cas, FauxMoteur

#: Écart toléré entre l'apparition d'un sous-titre et le début de son premier mot dans la voix.
ECART_MAX_MS = 300


def entendus(*mots):
    return [{"texte": t, "debut_ms": a, "fin_ms": b} for t, a, b in mots]


class Datation(unittest.TestCase):
    def test_ponctuation_isolee_reste_avec_son_mot(self):
        self.assertEqual(mots_ecrits("Prêt ?  Oui : « allons-y » !"), ["Prêt ?", "Oui :", "« allons-y » !"])

    def test_texte_ecrit_date_par_les_mots_reconnus(self):
        ecrits = mots_ecrits("La SNCF annonce 2027 trains.")
        dates, repartis = dater(ecrits, entendus(("la", 100, 200), ("S.N.C.F.", 250, 900), ("annonce", 950, 1400),
                                                 ("deux", 1450, 1600), ("mille", 1600, 1900),
                                                 ("vingt-sept", 1900, 2500), ("train", 2550, 3000)))
        self.assertEqual(dates[:3], [(100, 200), (250, 900), (950, 1400)])
        self.assertEqual(dates[3][0], 1450)  # « 2027 » : de « deux » à la fin de l'intervalle non reconnu
        self.assertEqual(dates[4][1], 3000)
        self.assertEqual(repartis, 2)
        self.assertEqual([a for a, _ in dates], sorted(a for a, _ in dates))

    def test_mot_non_entendu_et_mot_en_trop(self):
        dates, repartis = dater(["un", "deux", "trois"], entendus(("un", 0, 300), ("trois", 900, 1200)))
        self.assertEqual(dates, [(0, 300), (300, 900), (900, 1200)])
        self.assertEqual(repartis, 1)
        self.assertEqual(dater(["un"], entendus(("euh", 0, 100), ("un", 200, 400)))[0], [(200, 400)])

    def test_lignes_coupees_aux_phrases_aux_pauses_et_a_la_longueur(self):
        ecrits = ["Oui.", "Non", "puis", "a" * 30, "b" * 30]
        cues = sous_titres(ecrits, [(0, 100), (150, 400), (2000, 2400), (2500, 3000), (3000, 3500)], 3600)
        self.assertEqual([c["text"] for c in cues], ["Oui.", "Non", f"puis {'a' * 30}", "b" * 30])
        self.assertEqual((cues[0]["in_ms"], cues[0]["out_ms"]), (0, 150))  # jusqu'au suivant, sans chevaucher
        self.assertEqual(cues[-1]["out_ms"], 3600)  # lisible, sans dépasser la voix


class TranscriptionImposee(FauxMoteur):
    voix_entendue: list = []

    def transcrire(self, media, dossier, *, source_id="src-1", premier_id=0):
        if source_id != "voix":
            return super().transcrire(media, dossier, source_id=source_id, premier_id=premier_id)
        self._noter("transcrire-voix")
        return list(self.voix_entendue)


class Poser(Cas):
    def setUp(self):
        super().setUp()
        self.moteur = TranscriptionImposee(self.tmp / "appels.txt")
        self.moteur.voix_entendue = entendus(("bonjour", 0, 500), ("la", 600, 700), ("SNCF", 700, 1400))
        self.alice = self.atelier(montage.humain("alice"), moteur=self.moteur)

    def voix_de(self, texte, duree_s=2.0):
        fichier = montage.deposer_voix(self.tmp / "racine", self.ws, duree_s)
        (self.tmp / "racine" / fichier).with_suffix(".txt").write_text(texte, "utf-8")
        return fichier

    def muette(self):
        production = self.alice.creer_production("Muette")["production_id"]
        self.alice.importer(production, "rush.mp4")
        self.alice.monter(production, sans_parole=True)
        return production

    def legendes(self, production, ratio="16:9"):
        composition = traduire(self.alice._version(production)["document"], ratio)
        return [(round(c["startSec"] * 1000), c["text"]) for p in composition["tracks"] if p["id"] == "captions"
                for c in p["clips"]]

    def test_sans_le_parametre_rien_ne_change(self):
        production = self.muette()
        rendu = self.alice.poser_voix_off(production, self.voix_de("Bonjour la SNCF."), 1)
        self.assertNotIn("sous_titres_voix", rendu)
        self.assertNotIn("sous_titres", self.alice._version(production)["document"]["voix_off"])
        self.assertEqual(self.legendes(production), [])
        self.assertEqual(self.appels("transcrire-voix"), 0)

    def test_texte_ecrit_grave_en_16_9_et_9_16_puis_rejeu_identique(self):
        production = self.muette()
        fichier = self.voix_de("Bonjour, la SNCF.")
        rendu = self.alice.poser_voix_off(production, fichier, 1, debut_ms=1000, sous_titres=True)
        self.assertEqual(rendu["sous_titres_voix"], {"nombre": 1, "mots_repartis": 0})
        self.assertEqual(self.alice.poser_voix_off(production, fichier, 1, debut_ms=1000, sous_titres=True), rendu)
        self.assertEqual(self.appels("transcrire-voix"), 1)
        for ratio in ("16:9", "9:16"):
            legendes = self.legendes(production, ratio)
            self.assertEqual(" ".join(t for _, t in legendes), "Bonjour, la SNCF.")
            self.assertEqual(legendes[0][0], 1000)
        self.assertEqual(self.alice.lire_montage(production)["voix_off"]["sous_titres"],
                         [{"in_ms": 1000, "out_ms": 2400, "texte": "Bonjour, la SNCF."}])
        with self.assertRaises(ConflictError):  # même version attendue, réglage différent
            self.alice.poser_voix_off(production, fichier, 1, debut_ms=1000)

    def test_voix_remplacee_retire_les_anciens_sous_titres(self):
        production = self.muette()
        self.alice.poser_voix_off(production, self.voix_de("Ancien texte."), 1, sous_titres=True)
        self.alice.poser_voix_off(production, self.voix_de("Nouveau texte.", 3.0), 2, sous_titres=True)
        self.assertEqual(" ".join(t for _, t in self.legendes(production)), "Nouveau texte.")
        self.alice.poser_voix_off(production, self.voix_de("Nouveau texte.", 3.0), 3)
        self.assertEqual(self.legendes(production), [])

    def test_voix_plus_longue_que_l_image(self):
        production = self.muette()  # 8 s
        self.moteur.voix_entendue = entendus(("début", 0, 500), ("fin", 9000, 9500))
        self.alice.poser_voix_off(production, self.voix_de("Début. Fin.", 10.0), 1, sous_titres=True)
        self.assertEqual([t for _, t in self.legendes(production)], ["Début."])

    def test_parole_sous_titree_effacee_pendant_la_voix(self):
        production = self.monte()
        avant = self.legendes(production)
        self.alice.poser_voix_off(production, self.voix_de("Bonjour la SNCF."), 1, debut_ms=1000, sous_titres=True)
        composition = traduire(self.alice._version(production)["document"], "16:9")
        clips = [c for p in composition["tracks"] if p["id"] == "captions" for c in p["clips"]]
        for clip in clips:
            debut, fin = clip["startSec"], clip["startSec"] + clip["durationSec"]
            if clip["text"] != "Bonjour la SNCF.":
                self.assertTrue(fin <= 1.0 + 1e-6 or debut >= 2.4 - 1e-6, clip)
        self.assertIn("Bonjour la SNCF.", [c["text"] for c in clips])
        self.assertTrue(avant)

    def test_texte_absent_ou_voix_inaudible_refuses(self):
        production = self.muette()
        fichier = montage.deposer_voix(self.tmp / "racine", self.ws)
        with self.assertRaisesRegex(InvalidRequest, "rappeler creer_voix_off"):
            self.alice.poser_voix_off(production, fichier, 1, sous_titres=True)
        self.moteur.voix_entendue = []
        with self.assertRaisesRegex(ContentFactoryError, "aucune parole reconnue"):
            self.alice.poser_voix_off(production, self.voix_de("Texte."), 1, sous_titres=True)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)
        with self.assertRaisesRegex(InvalidRequest, "sous_titres : true ou false"):
            self.alice.poser_voix_off(production, self.voix_de("Texte."), 1, sous_titres="oui")


def lire_son(chemin: Path) -> tuple[array.array, int]:
    with wave.open(str(chemin), "rb") as son:
        return array.array("h", son.readframes(son.getnframes())), son.getframerate()


def parle(chemin: Path) -> array.array:
    """Les échantillons d'une voix sans le silence de début et de fin."""
    echantillons, _ = lire_son(chemin)
    seuil = max(map(abs, echantillons)) // 50
    forts = [i for i, v in enumerate(echantillons) if abs(v) > seuil]
    return echantillons[forts[0]:forts[-1] + 1]


def pixels_clairs(video: Path, instant_s: float) -> int:
    """Pixels quasi blancs d'une image : sur une vidéo noire, le texte incrusté."""
    image = montage.ffmpeg("-ss", f"{instant_s:.3f}", "-i", video, "-frames:v", "1", "-pix_fmt", "gray",
                           "-f", "rawvideo", "-").stdout
    return sum(1 for v in image if v > 180)


@unittest.skipUnless(montage.REEL and montage.MOTEUR and Path(os.environ.get("MAKEMYCLIP_WHISPER_MODEL", "")).is_file(),
                     "Kokoro, MakeMyClip ou modèle Whisper absent")
class VraieVoixDatee(unittest.TestCase):
    PHRASES = ("Bonjour à toutes et à tous.", "La SNCF annonce un nouveau train.",
               "Il arrivera en 2027.", "Merci et à bientôt.")

    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name).resolve()

    def test_sous_titres_a_l_instant_des_mots(self):
        (self.tmp / "depot").mkdir(exist_ok=True)
        montage.ffmpeg("-f", "lavfi", "-i", "color=black:s=640x360:r=25:d=20", "-pix_fmt", "yuv420p",
                       self.tmp / "depot" / "rush.mp4")
        espace = montage.creer_espace(self.tmp / "racine", "Alice", "alice")
        atelier = Atelier(self.tmp / "racine", montage.MakeMyClip(), montage.humain("alice"),
                          depot=self.tmp / "depot")
        self.addCleanup(atelier.fermer)
        production = atelier.creer_production("Démo")["production_id"]
        atelier.importer(production, "rush.mp4")
        atelier.monter(production, sans_parole=True)

        # Chaque phrase est synthétisée seule puis assemblée avec 1,2 s de silence : ses instants
        # sont connus sans passer par la transcription mesurée.
        frequence, son, verite = 24_000, array.array("h"), []
        for phrase in self.PHRASES:
            morceau = parle(Path(atelier.creer_voix_off(phrase)["chemin"]))
            debut = len(son) * 1000 // frequence
            son += morceau
            verite.append((debut, len(son) * 1000 // frequence))
            son += array.array("h", bytes(2 * frequence * 12 // 10))
        nom = hashlib.sha256(son.tobytes()).hexdigest() + ".wav"
        assemblee = atelier.racine / espace / "voix" / nom
        with wave.open(str(assemblee), "wb") as sortie:
            sortie.setparams((1, 2, frequence, 0, "NONE", ""))
            sortie.writeframes(son.tobytes())
        assemblee.with_suffix(".txt").write_text(" ".join(self.PHRASES), "utf-8")

        depart = 1000
        rendu = atelier.poser_voix_off(production, f"{espace}/voix/{nom}", 1, debut_ms=depart, sous_titres=True)
        cues = atelier.lire_montage(production)["voix_off"]["sous_titres"]
        self.assertEqual([c["texte"] for c in cues], list(self.PHRASES))  # le texte écrit, sans faute
        ecarts = [c["in_ms"] - depart - a for c, (a, _) in zip(cues, verite)]
        print(f"\nvraie voix : écarts d'apparition (ms) {ecarts}, seuil {ECART_MAX_MS} ; "
              f"{rendu['sous_titres_voix']}")
        for ecart, cue, (_, fin) in zip(ecarts, cues, verite):
            self.assertLessEqual(abs(ecart), ECART_MAX_MS, cue)
            self.assertGreaterEqual(cue["out_ms"], depart + fin - ECART_MAX_MS, cue)

        milieux = [(depart + (a + b) / 2) / 1000 for a, b in verite]
        creux = [(depart + fin + 900) / 1000 for _, fin in verite[:-1]]
        for ratio in ("16:9", "9:16"):
            video = Path(atelier.exporter(production, ratio)["chemin"])
            dits, vides = [pixels_clairs(video, t) for t in milieux], [pixels_clairs(video, t) for t in creux]
            print(f"{ratio} : pixels clairs pendant {dits}, dans les silences {vides}")
            self.assertGreater(min(dits), 200)
            self.assertLess(max(vides), 20)

        # Le parcours réel, d'un seul tenant : le texte affiché reste celui écrit.
        texte = "Le 24 décembre 2026, la RATP et la SNCF roulent : prêts ?"
        fichier = Path(atelier.creer_voix_off(texte)["chemin"]).relative_to(atelier.racine).as_posix()
        rendu = atelier.poser_voix_off(production, fichier, 2, sous_titres=True)
        lu = atelier.lire_montage(production)["voix_off"]["sous_titres"]
        print(f"parcours réel : {lu} ; {rendu['sous_titres_voix']}")
        self.assertEqual(" ".join(c["texte"] for c in lu), texte)


if __name__ == "__main__":
    unittest.main()
