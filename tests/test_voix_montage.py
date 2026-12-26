"""Voix off posée sur le montage (PLT-1083).

Les règles se testent sans outil externe. Les mesures sur l'export exigent le vrai moteur
(MakeMyClip, Node, ffmpeg avec ``drawtext``) ; la synthèse Kokoro, ``CF_VOIX_MODELES``.
Sous le vrai moteur, seule la transcription est imposée : le montage exige des mots.
"""

import array
import hashlib
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from content_factory import correction, voix
from content_factory.atelier import Atelier, _longueur, creer_espace
from content_factory.canonical import digest
from content_factory.errors import (ConflictError, ContentFactoryError, IntegrityError, InvalidRequest,
                                    PermissionDenied)
from content_factory.identity import AgentPrincipal
from content_factory.moteurs import MakeMyClip
from tests.test_atelier import FUTUR, Cas, humain, supprimer
from tests.test_moteurs import document

REEL = bool(os.environ.get("CF_VOIX_MODELES")) and importlib.util.find_spec("kokoro_onnx") is not None
FFMPEG = os.environ.get("MAKEMYCLIP_FFMPEG_PATH") or shutil.which("ffmpeg")
CLI = os.environ.get("CF_MAKEMYCLIP_CLI") or f"{os.environ.get('CF_OUTILS', '')}/makemyclip/dist/cli.js"
MOTEUR = bool(FFMPEG and Path(CLI).is_file() and shutil.which(os.environ.get("CF_NODE", "node")))
#: Son du montage : grave, pour le séparer de la voix.
FOND_HZ = 100
#: Voix de substitution des mesures : un son aigu, absent du montage.
VOIX_HZ = 1500


def son(chemin: Path, duree_s: float, hz: int = VOIX_HZ) -> Path:
    """Un WAV mono 24 kHz, au format de ``creer_voix_off``."""
    chemin.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(chemin), "wb") as fichier:
        fichier.setparams((1, 2, 24_000, 0, "NONE", ""))
        fichier.writeframes(array.array("h", (int(6000 * math.sin(2 * math.pi * hz * i / 24_000))
                                              for i in range(round(24_000 * duree_s)))).tobytes())
    return chemin


def deposer_voix(racine: Path, espace: str, duree_s: float = 1.0) -> str:
    """Écrit une voix là où ``creer_voix_off`` l'écrit ; rend son « fichier »."""
    nom = hashlib.sha256(f"{duree_s}".encode()).hexdigest() + ".wav"
    son(racine / espace / "voix" / nom, duree_s)
    return f"{espace}/voix/{nom}"


class PlansSansParole(Cas):
    """Sans mots, les plans se raccourcissent, s'enlèvent et se déplacent (la source sonde 8 000 ms)."""

    def muette(self, *fichiers):
        production = self.alice.creer_production("Muette")["production_id"]
        for nom in fichiers or ("rush.mp4",):
            (self.tmp / "depot" / nom).write_bytes(f"video {nom}".encode())
            self.alice.importer(production, nom)
        self.alice.monter(production, sans_parole=True)
        return production

    def plans(self, production):
        return [(p["id"], p["start_ms"], p["in_ms"], p["out_ms"])
                for p in self.alice.lire_montage(production)["plans"]]

    def corriger(self, production, *operations, version=1, **options):
        return self.alice.corriger(production, list(operations), "coupe", version, **options)

    @staticmethod
    def raccourcir(bord, ms, plan="plan-1"):
        return {"op": "raccourcir", "clip_id": plan, "bord": bord, "ms": ms}

    def test_source_mal_formee_refusee_proprement(self):
        with self.assertRaisesRegex(InvalidRequest, "entrée mal formée"):
            correction.document_sans_parole([{"id": "src-1", "sha256": "0" * 64}], production_id="prod")

    def test_raccourcir_aux_deux_bords(self):
        production = self.muette()
        essai = self.corriger(production, self.raccourcir("fin", 3000), simuler=True)
        self.assertEqual((essai["simulation"], essai["duree_ms"]), (True, 5000))
        self.assertEqual(len(self.alice.lister_versions(production)), 1)
        self.assertEqual(self.corriger(production, self.raccourcir("fin", 3000))["version"], 2)
        self.corriger(production, self.raccourcir("debut", 1010), version=2)
        self.assertEqual(self.plans(production), [("plan-1", 0, 1040, 5000)])  # à l'image près
        self.assertEqual(self.alice.lire_montage(production)["duree_ms"], 3960)
        self.assertFalse(self.alice.exporter(production, "16:9")["reutilise"])

    def test_supprimer_et_deplacer_un_plan(self):
        production = self.muette("a.mp4", "b.mp4")
        self.corriger(production, {"op": "deplacer_plan", "clip_id": "plan-2", "position": 1})
        self.assertEqual(self.plans(production), [("plan-2", 0, 0, 8000), ("plan-1", 8000, 0, 8000)])
        self.corriger(production, {"op": "supprimer_plan", "clip_id": "plan-2"}, version=2)
        self.assertEqual(self.plans(production), [("plan-1", 0, 0, 8000)])

    def test_operation_impossible_ne_change_rien(self):
        production = self.muette()
        for attendu, operations in (
                ("le montage serait vide", [{"op": "supprimer_plan", "clip_id": "plan-1"}]),
                ("plan 'plan-9' inconnu", [self.raccourcir("fin", 1000, "plan-9")]),
                ("supprimer_plan", [self.raccourcir("fin", 8000)]),
                ("déjà à la position", [{"op": "deplacer_plan", "clip_id": "plan-1", "position": 1}]),
                ("aucun mot à corriger", [self.raccourcir("fin", 1000), supprimer(0, 0)[0]]),
                ("aucun mot à corriger", [{"op": "rallonger", "clip_id": "plan-1", "bord": "fin", "ms": 100}])):
            with self.subTest(attendu), self.assertRaisesRegex(InvalidRequest, attendu):
                self.corriger(production, *operations)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)

    def test_la_voix_off_n_est_jamais_coupee_en_silence(self):
        production = self.muette()
        self.alice.poser_voix_off(production, deposer_voix(self.tmp / "racine", self.ws, 6.0), 1)
        for simuler in (True, False):
            with self.assertRaisesRegex(InvalidRequest, "voix off.*6000 ms.*serait coupée.*au plus 2000 ms"):
                self.corriger(production, self.raccourcir("fin", 2500), version=2, simuler=simuler)
        self.assertEqual(len(self.alice.lister_versions(production)), 2)
        self.corriger(production, self.raccourcir("fin", 2000), version=2)  # jusqu'à la fin de la voix
        lu = self.alice.lire_montage(production)
        self.assertEqual((lu["duree_ms"], lu["voix_off"]["duree_ms"]), (6000, 6000))


class Poser(Cas):
    def setUp(self):
        super().setUp()
        self.production = self.monte()
        self.voix = deposer_voix(self.tmp / "racine", self.ws)

    def test_nouvelle_version_et_versions_intactes(self):
        avant = self.alice._version(self.production)
        pose = self.alice.poser_voix_off(self.production, self.voix, 1, debut_ms=600, volume_origine_db=-20)
        self.assertEqual(pose["version"], 2)
        self.assertIn("CC BY 4.0", pose["attribution"])
        self.assertEqual(self.alice._version(self.production, 1), avant)
        lu = self.alice.lire_montage(self.production)["voix_off"]
        self.assertEqual((lu["fichier"], lu["debut_ms"], lu["duree_ms"], lu["volume_origine_db"]),
                         (self.voix, 600, 1000, -20.0))
        # Une correction garde la voix ; revenir à la version 1 la retire.
        self.alice.corriger(self.production, supprimer(0, 0), "retire bonjour", 2)
        self.assertEqual(self.alice.lire_montage(self.production)["voix_off"]["debut_ms"], 600)
        self.alice.revenir_a(self.production, 1)
        self.assertNotIn("voix_off", self.alice.lire_montage(self.production))

    def test_transcription_perdue_ou_illisible_ne_bloque_pas(self):
        self.alice.corriger(self.production, supprimer(0, 0), "retire bonjour", 1)
        [fichier] = (self.tmp / "racine").glob("ws_*/prod_*/transcriptions/*.json")
        attendu, version = "contrôle de la voix inconnu pour cette version", 2
        for nom, abimer in (("illisible", lambda: fichier.write_text("{pas du json", "utf-8")),
                            ("absent", fichier.unlink)):
            with self.subTest(nom):
                abimer()
                retour = self.alice.revenir_a(self.production, 1, message=nom)
                self.assertIn(attendu, retour["resume"][-1])
                pose = self.alice.poser_voix_off(self.production, self.voix, retour["version"])
                self.assertIn(attendu, pose["resume"][-1])
                self.alice.revenir_a(self.production, version)
                # La lecture exige toujours la transcription : même refus clair qu'avant.
                with self.assertRaisesRegex(IntegrityError, "transcription absente ou modifiée"):
                    self.alice.lire_montage(self.production)

    def test_montage_sans_parole(self):
        production = self.alice.creer_production("Muette")["production_id"]
        self.alice.importer(production, "rush.mp4")
        avant = self.appels("transcrire")
        with self.assertRaisesRegex(InvalidRequest, "sans_parole"):
            self.alice.monter(production, sans_parole="oui")
        monte = self.alice.monter(production, sans_parole=True)
        self.assertEqual((monte["version"], monte["datation"]), (1, []))
        self.assertEqual(self.appels("transcrire"), avant)  # rien n'est transcrit
        lu = self.alice.lire_montage(production)
        self.assertEqual((lu["sans_parole"], lu["duree_ms"], lu["mots"], lu["sous_titres"]), (True, 8000, [], []))
        self.assertEqual([(p["in_ms"], p["out_ms"]) for p in lu["plans"]], [(0, 8000)])
        for simuler in (False, True):
            with self.assertRaisesRegex(InvalidRequest, "aucun mot à corriger"):
                self.alice.corriger(production, supprimer(0, 0), "coupe", 1, simuler=simuler)
        self.alice.poser_voix_off(production, self.voix, 1)
        self.assertEqual(self.alice.lire_montage(production)["voix_off"]["debut_ms"], 0)
        self.assertEqual(self.alice.revenir_a(production, 1)["version"], 3)
        self.assertNotIn("voix_off", self.alice.lire_montage(production))

    def test_voix_d_un_autre_espace_inconnue(self):
        bob = creer_espace(self.tmp / "racine", "Bob", "bob")
        sienne = deposer_voix(self.tmp / "racine", bob, 2.0)
        for demande in (sienne, sienne.rsplit("/", 1)[1], f"{self.ws}/voix/../../{sienne}", "../x.wav", 7):
            with self.subTest(demande=demande), self.assertRaisesRegex(InvalidRequest, "^voix off inconnue"):
                self.alice.poser_voix_off(self.production, demande, 1)
        self.assertEqual(len(self.alice.lister_versions(self.production)), 1)

    def test_reglages_refuses(self):
        duree = self.alice.lire_montage(self.production)["duree_ms"]
        for attendu, reglage in (("debut_ms", {"debut_ms": -1}), ("après la fin", {"debut_ms": duree}),
                                 ("debut_ms", {"debut_ms": 1.5}), ("volume", {"volume_origine_db": 3}),
                                 ("volume", {"volume_origine_db": -61})):
            with self.subTest(reglage=reglage), self.assertRaisesRegex(InvalidRequest, attendu):
                self.alice.poser_voix_off(self.production, self.voix, 1, **reglage)
        with self.assertRaises(ConflictError):
            self.alice.poser_voix_off(self.production, self.voix, 2)

    def test_voix_qui_ne_tient_plus_est_signalee(self):
        longue = deposer_voix(self.tmp / "racine", self.ws, 30.0)
        pose = self.alice.poser_voix_off(self.production, longue, 1)
        self.assertIn("coupée à la fin", pose["resume"][-1])
        duree = self.alice.lire_montage(self.production)["duree_ms"]
        self.alice.poser_voix_off(self.production, self.voix, 2, debut_ms=duree - 500)
        corrige = self.alice.corriger(self.production, supprimer(5, 7), "coupe la fin", 3)
        self.assertTrue(any("n'est plus entendue" in ligne for ligne in corrige["resume"]), corrige["resume"])

    def test_fichier_modifie_refuse_au_rendu(self):
        self.alice.poser_voix_off(self.production, self.voix, 1)
        son(self.tmp / "racine" / self.voix, 1.0, hz=900)
        with self.assertRaisesRegex(IntegrityError, "voix off absente ou modifiée"):
            self.alice.exporter(self.production, "16:9")

    def test_reste_de_synthese_efface(self):
        reste = self.tmp / "racine" / self.ws / "voix" / ".tmp-interrompu.wav"
        reste.write_bytes(b"RIFF")
        self.atelier(humain("alice"))
        self.assertFalse(reste.exists())

    def test_droits_relus_apres_l_attente_du_verrou(self):
        delegation = self.alice.deleguer("agent-voix", expire_le=FUTUR)
        scopes = tuple(self.alice.bus.state.get("Delegation", delegation)["permissions"])
        agent = self.atelier(AgentPrincipal("agent-voix", scopes=scopes, delegation_id=delegation))
        # Le fichier existe déjà : aucune synthèse, seul le contrôle après le verrou peut refuser.
        nom = digest(["Bonjour", "ff_siwis", 1.0, voix.FICHIERS]).split(":")[-1] + ".wav"
        son(self.tmp / "racine" / self.ws / "voix" / nom, 1.0)
        verrou = Atelier._verrou_lourd

        @contextmanager
        def revoquer_pendant_l_attente(atelier, **options):
            with verrou(atelier, **options) as libre:
                self.alice.revoquer(delegation)
                yield libre

        with mock.patch.object(voix, "modeles", return_value=[]):
            self.assertIn("CC BY 4.0", agent.creer_voix_off("Bonjour")["attribution"])
            with mock.patch.object(Atelier, "_verrou_lourd", revoquer_pendant_l_attente), \
                    self.assertRaises(PermissionDenied):
                agent.creer_voix_off("Bonjour")


class Restes(Cas):
    """Relance après une réponse perdue, choix « sans parole », attribution dans le texte publié."""

    def setUp(self):
        super().setUp()
        self.production = self.monte()
        self.voix = deposer_voix(self.tmp / "racine", self.ws)

    def test_pose_relancee_meme_resultat_sans_deuxieme_version(self):
        premiere = self.alice.poser_voix_off(self.production, self.voix, 1, debut_ms=200)
        relancee = self.alice.poser_voix_off(self.production, self.voix, 1, debut_ms=200, message="encore")
        self.assertEqual(premiere, relancee)
        self.assertEqual(len(self.alice.lister_versions(self.production)), 2)
        for reglages in ({"debut_ms": 400}, {"debut_ms": 200, "volume_origine_db": -6}):
            with self.assertRaises(ConflictError):
                self.alice.poser_voix_off(self.production, self.voix, 1, **reglages)

    def test_meme_pose_apres_revenir_a_est_un_conflit(self):
        self.alice.poser_voix_off(self.production, self.voix, 1)
        self.alice.revenir_a(self.production, 1)
        with self.assertRaisesRegex(ConflictError, "version attendue 1, version courante 3"):
            self.alice.poser_voix_off(self.production, self.voix, 1)
        self.assertEqual(len(self.alice.lister_versions(self.production)), 3)

    def test_brouillon_sans_attribution_rejoue_avec_avertissement(self):
        self.alice.poser_voix_off(self.production, self.voix, 1)
        cible = {"integration_id": "compte"}
        with mock.patch("content_factory.atelier._avec_attribution", lambda texte, reseau: (texte, "")):
            ancien = self.alice.preparer_publication(self.production, 2, cible, "Ancien", cle="p")
        rejoue = self.alice.preparer_publication(self.production, 2, cible, "Ancien", cle="p")
        self.assertEqual(rejoue["publication_id"], ancien["publication_id"])
        self.assertIn("attribution obligatoire", rejoue["avertissement"])
        etat = self.alice.etat_publication(ancien["publication_id"])
        self.assertIn("attribution obligatoire", etat["avertissement"])
        self.assertEqual(etat["texte"], "Ancien")  # jamais modifié
        neuf = self.alice.preparer_publication(self.production, 2, cible, "Neuf", cle="n")
        self.assertNotIn("avertissement", self.alice.etat_publication(neuf["publication_id"]))

    def test_x_et_twitter_sont_le_reseau_x(self):
        self.alice.poser_voix_off(self.production, self.voix, 1)
        for reseau in ("X", " twitter ", "Twitter"):
            with self.assertRaisesRegex(InvalidRequest, "limite 280"):
                self.preparer("a" * 280, reseau=reseau)
        self.assertIn("limite_non_verifiee", self.preparer("Bonjour")[0])

    def test_sans_parole_dit_le_choix_et_la_sortie_marche(self):
        production = self.alice.creer_production("Muette")["production_id"]
        self.alice.importer(production, "rush.mp4")
        self.alice.monter(production, sans_parole=True)
        lu = self.alice.lire_montage(production)
        self.assertEqual(lu["parole"], "non transcrite, choix de l'appelant")
        self.assertIn("nouvelle production", lu["pour_les_mots"])
        for refuse in (lambda: self.alice.monter(production),
                       lambda: self.alice.corriger(production, [], "coupe", 1)):
            with self.assertRaisesRegex(ContentFactoryError, "nouvelle production"):
                refuse()
        autre = self.monte()  # mêmes originaux
        self.assertTrue(self.alice.lire_montage(autre)["mots"])

    def preparer(self, texte, version=2, reseau=None):
        cible = {"integration_id": "compte", **({"network": reseau} if reseau else {})}
        fait = self.alice.preparer_publication(self.production, version, cible, texte)
        return fait, self.alice.etat_publication(fait["publication_id"])["texte"]

    def test_attribution_ajoutee_une_seule_fois_ou_refus(self):
        _, texte = self.preparer("Sans voix", version=1, reseau="x")
        self.assertEqual(texte, "Sans voix")
        self.alice.poser_voix_off(self.production, self.voix, 1)
        fait, texte = self.preparer("Bonjour", reseau="linkedin")
        self.assertEqual(texte, f"Bonjour\n\n{voix.ATTRIBUTION}")
        self.assertNotIn("limite_non_verifiee", fait)
        _, deja = self.preparer(texte, reseau="linkedin")
        self.assertEqual(deja.count(voix.ATTRIBUTION), 1)
        self.assertIn("limite_non_verifiee", self.preparer("Bonjour")[0])
        with self.assertRaisesRegex(InvalidRequest, "Rien n'est coupé"):
            self.preparer("a" * 2950, reseau="linkedin")
        self.alice.exporter(self.production, "16:9")
        self.assertEqual(self.alice.export_termine(self.production, "16:9")["attribution"], voix.ATTRIBUTION)

    def test_forme_courte_sur_x_et_bluesky(self):
        courte = voix.ATTRIBUTION_COURTE
        self.assertLess(len(courte), 100)
        for morceau in ("Yamagishi", "SIWIS", "CC BY 4.0", "creativecommons.org/licenses/by/4.0"):
            self.assertIn(morceau, courte)
        self.alice.poser_voix_off(self.production, self.voix, 1)
        for reseau, limite in (("x", 280), ("bluesky", 300)):
            # Sur X le lien compte 23 ; sur Bluesky il compte en entier. Deux sauts de ligne en plus.
            poids = len(courte) if reseau == "bluesky" else len(courte) - 35 + 23
            place = limite - 2 - poids
            fait, texte = self.preparer("a" * place, reseau=reseau)
            self.assertEqual(texte, "a" * place + "\n\n" + courte)
            self.assertEqual(fait["attribution"], courte)
            self.assertEqual(self.preparer(texte, reseau=reseau)[1], texte)  # une seule fois
            with self.assertRaisesRegex(InvalidRequest, "retirer 1 caractères"):
                self.preparer("a" * (place + 1), reseau=reseau)
        with self.assertRaisesRegex(InvalidRequest, "remplacer l'attribution longue par la courte"):
            self.preparer(voix.ATTRIBUTION, reseau="bluesky")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "extra mcp absent")
    def test_depot_postmill_rend_les_deux_formes(self):
        from content_factory import mcp_serveur
        self.alice.poser_voix_off(self.production, self.voix, 1)
        self.alice.exporter(self.production, "16:9")
        postmill = mock.Mock()
        postmill.deposer.return_value = {"fichier_id": "f", "url": "u"}
        rendu = mcp_serveur._executer(self.alice, "deposer_dans_postmill",
                                      {"production_id": self.production, "ratio": "16:9"}, postmill)
        self.assertEqual((rendu["attribution"], rendu["attribution_courte"]),
                         (voix.ATTRIBUTION, voix.ATTRIBUTION_COURTE))

    def test_compte_de_x_et_bluesky(self):
        self.assertEqual(_longueur("a https://exemple.fr/un/chemin/assez/long/pour/depasser", "x"), 2 + 23)
        self.assertEqual(_longueur("a.fr", "x"), 23)
        self.assertEqual(_longueur("é 漢 🎉", "x"), 1 + 1 + 2 + 1 + 2)
        self.assertEqual(_longueur("https://exemple.fr é", "bluesky"), 20)
        # En cas de doute, au plus haut.
        self.assertEqual(_longueur("https://a.fr/" + "漢" * 200, "x"), 23 + 400)
        self.assertEqual(_longueur("http://" + "a" * 200, "x"), 207)
        self.assertEqual(_longueur("oui.non/" + "a" * 200, "x"), 208)
        self.assertEqual(_longueur("été.fr", "x"), 23)
        self.assertEqual(_longueur("(https://a.fr/b).", "x"), 23 + 3)


class MoteurReel(MakeMyClip):
    """Le vrai moteur de rendu ; la transcription est imposée."""

    def transcrire(self, media, dossier, *, source_id="src-1", premier_id=0):
        return [{"id": premier_id + i, "source_id": source_id, "texte": t, "debut_ms": 200 + 900 * i,
                 "fin_ms": 900 + 900 * i} for i, t in enumerate("un deux trois quatre cinq six".split())]

    def pauses(self, media):
        return []


def ffmpeg(*arguments) -> subprocess.CompletedProcess:
    return subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-y", *map(str, arguments)], check=True,
                          capture_output=True)


def sonder(chemin: Path) -> dict:
    sortie = subprocess.run([str(Path(FFMPEG).with_name("ffprobe")), "-v", "error", "-show_entries",
                             "stream=codec_type,nb_frames,duration", "-of", "json", str(chemin)],
                            check=True, capture_output=True).stdout
    return {s["codec_type"]: (int(s.get("nb_frames", 0)), float(s["duration"]))
            for s in json.loads(sortie)["streams"]}


def amplitude(chemin: Path, hz: int, debut: float, duree: float = 0.4) -> float:
    """Amplitude (0 à 1) de la composante ``hz`` sur la fenêtre."""
    pcm = array.array("h", ffmpeg("-i", chemin, "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-").stdout)
    fenetre = pcm[round(debut * 48_000):round((debut + duree) * 48_000)]
    assert len(fenetre) > 0.9 * duree * 48_000, f"son absent à {debut} s"
    angle = 2 * math.pi * hz / 48_000
    return 2 * math.hypot(sum(v * math.cos(angle * i) for i, v in enumerate(fenetre)),
                          sum(v * math.sin(angle * i) for i, v in enumerate(fenetre))) / len(fenetre) / 32768


def aigus_db(chemin: Path, debut: float, duree: float = 0.4) -> float:
    """Niveau moyen au-dessus de 800 Hz : une voix y passe, le son grave du montage non."""
    filtres = f"atrim={debut}:{debut + duree}," + "highpass=f=800," * 3 + "volumedetect"
    rapport = subprocess.run([FFMPEG, "-hide_banner", "-nostats", "-nostdin", "-i", str(chemin), "-vn", "-af",
                              filtres, "-f", "null", "-"], check=True, capture_output=True, text=True).stderr
    return float(rapport.split("mean_volume:")[1].split("dB")[0])


@unittest.skipUnless(MOTEUR, "MakeMyClip, Node ou ffmpeg absents (voir docs/moteur-montage.md)")
class ExportAvecVoix(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name).resolve()
        (self.tmp / "depot").mkdir()

    def source(self, *, avec_son=True, duree=6) -> Path:
        chemin = self.tmp / "depot" / "rush.mp4"
        audio = ["-f", "lavfi", "-i", f"sine=f={FOND_HZ}:d={duree}:r=48000"] if avec_son else []
        ffmpeg("-f", "lavfi", "-i", f"testsrc=s=320x180:r=25:d={duree}", *audio, "-pix_fmt", "yuv420p",
               "-shortest", chemin)
        return chemin

    def atelier(self) -> tuple[Atelier, str]:
        espace = creer_espace(self.tmp / "racine", "Alice", "alice")
        atelier = Atelier(self.tmp / "racine", MoteurReel(), humain("alice"), depot=self.tmp / "depot")
        self.addCleanup(atelier.fermer)
        return atelier, espace

    def exporte(self, atelier, fichier, debut_ms, **reglages) -> tuple[Path, Path]:
        """Monte la source, pose la voix, exporte les versions 1 (sans) et 2 (avec)."""
        production = atelier.creer_production("Démo")["production_id"]
        atelier.importer(production, "rush.mp4")
        atelier.monter(production)
        atelier.poser_voix_off(production, fichier, 1, debut_ms=debut_ms, **reglages)
        sans, avec = (atelier.exporter(production, "16:9", version=v) for v in (1, 2))
        self.assertNotIn("attribution", sans)
        self.assertIn("CC BY 4.0", avec["attribution"])
        return Path(sans["chemin"]), Path(avec["chemin"])

    def assert_meme_duree(self, sans, avec):
        a, b = sonder(sans), sonder(avec)
        self.assertEqual(a["video"], b["video"])
        self.assertAlmostEqual(a["audio"][1], b["audio"][1], delta=0.03)

    def test_voix_au_bon_instant_et_son_d_origine_baisse(self):
        self.source()
        atelier, espace = self.atelier()
        fichier = deposer_voix(atelier.racine, espace, 1.5)
        sans, avec = self.exporte(atelier, fichier, 2000, volume_origine_db=-18)
        self.assert_meme_duree(sans, avec)
        mesures = {t: (amplitude(avec, VOIX_HZ, t),
                       20 * math.log10(amplitude(avec, FOND_HZ, t) / amplitude(sans, FOND_HZ, t)))
                   for t in (0.5, 1.5, 2.1, 2.9, 3.7, 4.3)}
        print(f"\nvidéo {sonder(sans)['video']} -> {sonder(avec)['video']} ; voix (amplitude à {VOIX_HZ} Hz), "
              "son d'origine (avec/sans) : "
              + " ; ".join(f"{t} s : {v:.4f}, {f:+.1f} dB" for t, (v, f) in mesures.items()))
        for t in (0.5, 1.5, 3.7, 4.3):  # avant et après la voix (2 à 3,5 s)
            self.assertLess(mesures[t][0], 0.005, t)
            self.assertAlmostEqual(mesures[t][1], 0, delta=0.5, msg=t)
        for t in (2.1, 2.9):
            self.assertGreater(mesures[t][0], 0.1, t)
            self.assertAlmostEqual(mesures[t][1], -18, delta=1, msg=t)

    def test_voix_plus_longue_que_la_video(self):
        self.source()
        atelier, espace = self.atelier()
        fichier = deposer_voix(atelier.racine, espace, 20.0)
        sans, avec = self.exporte(atelier, fichier, 1000)
        self.assert_meme_duree(sans, avec)
        duree = sonder(avec)["video"][1]
        self.assertLess(duree, 6.5)
        self.assertGreater(amplitude(avec, VOIX_HZ, duree - 0.5), 0.1)

    def test_video_sans_son_d_origine(self):
        # Sans paroles, ``monter`` ne peut rien monter : le moteur est appelé directement.
        media = self.source(avec_son=False)
        fichier = son(self.tmp / "voix.wav", 1.0)
        doc = document(sha=hashlib.sha256(media.read_bytes()).hexdigest())
        doc["voix_off"] = {"fichier": "0" * 64 + ".wav", "sha256": hashlib.sha256(fichier.read_bytes()).hexdigest(),
                           "debut_ms": 1000, "duree_ms": 1000, "volume_origine_db": -12.0}
        sortie = MakeMyClip().rendre(doc, {"src": media, "voix_off": fichier}, "16:9", self.tmp / "s.mp4",
                                     self.tmp / "t")
        self.assertAlmostEqual(sonder(sortie)["video"][1], 4.0, delta=0.001)
        self.assertAlmostEqual(sonder(sortie)["audio"][1], 4.0, delta=0.03)
        self.assertGreater(amplitude(sortie, VOIX_HZ, 1.3), 0.1)
        for t in (0.3, 2.3, 3.4):
            self.assertLess(amplitude(sortie, VOIX_HZ, t), 0.005, t)

    def moteur_reel(self, **reglages) -> tuple[Atelier, str]:
        """Le vrai moteur, sans rien imposer. ``whisper`` : un faux modèle suffit s'il n'est pas lancé."""
        modele = self.tmp / "modele.bin"
        modele.write_bytes(b"x")
        espace = creer_espace(self.tmp / "racine", "Alice", "alice")
        moteur = MakeMyClip({**os.environ, "MAKEMYCLIP_FFMPEG_PATH": FFMPEG,
                             "MAKEMYCLIP_WHISPER_MODEL": str(modele), "CF_WHISPER_PATH": sys.executable,
                             **reglages})
        atelier = Atelier(self.tmp / "racine", moteur, humain("alice"), depot=self.tmp / "depot")
        self.addCleanup(atelier.fermer)
        return atelier, espace

    def importee(self, atelier) -> str:
        production = atelier.creer_production("Démo")["production_id"]
        atelier.importer(production, "rush.mp4")
        return production

    def parcours_sans_parole(self, atelier, espace, production):
        """Monte sans paroles, pose une voix, exporte avec puis sans elle : la vidéo reste entière."""
        atelier.monter(production, sans_parole=True)
        self.assertEqual(atelier.lire_montage(production)["duree_ms"], 6000)
        self.assertEqual(atelier.lire_montage(production)["sous_titres"], [])
        atelier.poser_voix_off(production, deposer_voix(atelier.racine, espace, 1.5), 1, debut_ms=2000)
        avec = Path(atelier.previsualiser(production)["chemin"])
        self.assertEqual(sonder(Path(atelier.exporter(production, "16:9")["chemin"]))["video"], (150, 6.0))
        atelier.revenir_a(production, 1)
        sans = Path(atelier.exporter(production, "16:9")["chemin"])
        for chemin in (avec, sans):
            self.assertEqual(sonder(chemin)["video"], (150, 6.0))
        self.assertAlmostEqual(sonder(avec)["audio"][1], 6.0, delta=0.03)
        mesures = {t: amplitude(avec, VOIX_HZ, t) for t in (0.5, 2.1, 2.9, 4.3)}
        print("\nsans parole, voix (amplitude) : " + " ; ".join(f"{t} s : {v:.4f}" for t, v in mesures.items()))
        for t in (0.5, 4.3):
            self.assertLess(mesures[t], 0.005, t)
        for t in (2.1, 2.9):
            self.assertGreater(mesures[t], 0.1, t)

    def test_video_sans_piste_son(self):
        self.source(avec_son=False)
        atelier, espace = self.moteur_reel()
        production = self.importee(atelier)
        # Sans le choix explicite, la transcription échoue : une erreur, pas un montage muet.
        with self.assertRaises(ContentFactoryError):
            atelier.monter(production)
        self.assertEqual(atelier.lister_versions(production), [])
        self.parcours_sans_parole(atelier, espace, production)

    def test_sept_videos_muettes_assemblees_par_lots(self):
        atelier, _ = self.moteur_reel()
        production = atelier.creer_production("Lots")["production_id"]
        for rang in range(7):  # plus de six plans : le moteur exporte par lots puis assemble
            ffmpeg("-f", "lavfi", "-i", f"testsrc=s={320 + 2 * rang}x180:r=25:d=1", "-pix_fmt", "yuv420p",
                   self.tmp / "depot" / f"{rang}.mp4")
            atelier.importer(production, f"{rang}.mp4")
        atelier.monter(production, sans_parole=True)
        sortie = Path(atelier.exporter(production, "16:9")["chemin"])
        self.assertEqual(sonder(sortie)["video"], (175, 7.0))
        self.assertAlmostEqual(sonder(sortie)["audio"][1], 7.0, delta=0.03)

    def test_piste_son_silencieuse(self):
        ffmpeg("-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=6", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
               "-pix_fmt", "yuv420p", "-t", "6", self.tmp / "depot" / "rush.mp4")
        atelier, espace = self.moteur_reel()
        production = self.importee(atelier)
        with self.assertRaisesRegex(InvalidRequest, "aucune parole reconnue.*sans_parole"):
            atelier.monter(production)
        self.assertEqual(atelier.lister_versions(production), [])
        self.parcours_sans_parole(atelier, espace, production)

    def test_transcription_en_panne_est_une_erreur(self):
        self.source()  # du son : Whisper est lancé, et il échoue
        atelier, _ = self.moteur_reel(CF_WHISPER_PATH="false")
        production = self.importee(atelier)
        with self.assertRaisesRegex(ContentFactoryError, "false a échoué"):
            atelier.monter(production)
        self.assertEqual(atelier.lister_versions(production), [])

    def test_video_parlee_montee_comme_avant(self):
        self.source()
        atelier, _ = self.atelier()
        production = self.importee(atelier)
        atelier.monter(production)
        document_monte = atelier._version(production)["document"]
        attendu = correction.document_initial(
            atelier._mots(production, document_monte), document_monte["sources"], [], production_id=production,
            ratio="16:9", fps=25, titre="Démo")
        self.assertEqual(document_monte, attendu)
        self.assertNotIn("sans_parole", document_monte)
        self.assertEqual(atelier.lister_versions(production)[0]["resume"],
                         ["Premier montage à partir des médias importés."])

    @unittest.skipUnless(REEL, "modèle de voix ou extra « voix » absent")
    def test_vraie_voix_creee_puis_posee(self):
        self.source()
        atelier, _ = self.atelier()
        creee = atelier.creer_voix_off("Bonjour à toutes et à tous.")
        fichier = Path(creee["chemin"]).relative_to(atelier.racine).as_posix()
        sans, avec = self.exporte(atelier, fichier, 2000)
        self.assert_meme_duree(sans, avec)
        avant, pendant = aigus_db(avec, 1.0), aigus_db(avec, 2.0, 1.2)
        print(f"\nvraie voix, niveau au-dessus de 800 Hz : avant {avant} dB, pendant {pendant} dB")
        self.assertGreater(pendant, avant + 20)


if __name__ == "__main__":
    unittest.main()
