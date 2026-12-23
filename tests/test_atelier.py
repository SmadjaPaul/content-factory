import errno
import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from content_factory.atelier import Atelier, CommandeRefusee, creer_espace
from content_factory.errors import (
    ConflictError,
    ContentFactoryError,
    IntegrityError,
    InvalidRequest,
    PermissionDenied,
)
from content_factory.identity import AgentPrincipal, HumanPrincipal
from content_factory.media import MediaInfo
from content_factory.moteurs.base import ErreurMoteur
from content_factory.publication import PostizClient

FUTUR = "2999-01-01T00:00:00.000Z"
TEXTES = "bonjour à tous voici la démonstration du montage".split()


class FauxMoteur:
    """Moteur simulé ; note chaque appel dans un fichier, lisible entre processus."""

    def __init__(self, trace: Path, *, echec: bool = False) -> None:
        self.trace, self.echec = trace, echec

    def _noter(self, ligne: str) -> None:
        with self.trace.open("a") as flux:
            flux.write(ligne + "\n")

    def transcrire(self, media, dossier, *, source_id="src-1", premier_id=0):
        self._noter("transcrire")
        self._noter(f"premier={premier_id}")
        return [{"id": premier_id + i, "source_id": source_id, "texte": t, "debut_ms": 200 + 600 * i, "fin_ms": 600 + 600 * i}
                for i, t in enumerate(TEXTES)]

    def pauses(self, media):
        return []

    def rendre(self, document, medias, ratio, sortie, dossier):
        self._noter("rendre")
        time.sleep(0.2)
        Path(sortie).write_bytes(b"MP4 " + ratio.encode())
        if self.echec:
            raise InvalidRequest("panne du moteur")
        return sortie


def sonde(chemin):
    return MediaInfo(duration_ms=8000, codec="h264", width=1920, height=1080, fps=25.0, container="mp4")


def humain(sujet):
    return HumanPrincipal(sujet)


def ouvrir(tmp, principal, **options):
    tmp = Path(tmp)
    moteur = options.pop("moteur", None) or FauxMoteur(tmp / "appels.txt")
    return Atelier(tmp / "racine", moteur, principal, depot=tmp / "depot", sonde=sonde, **options)


def supprimer(premier, dernier):
    return [{"op": "supprimer_mots", "premier_mot": premier, "dernier_mot": dernier}]


class Cas(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name).resolve()
        (self.tmp / "depot").mkdir()
        (self.tmp / "depot" / "rush.mp4").write_bytes(b"video originale")
        self.ws = creer_espace(self.tmp / "racine", "Alice", "alice")
        self.alice = self.atelier(humain("alice"))

    def atelier(self, principal, **options):
        atelier = ouvrir(self.tmp, principal, **options)
        self.addCleanup(atelier.fermer)
        return atelier

    def agent(self, proprietaire=None, nom="agent-local"):
        delegation = (proprietaire or self.alice).deleguer(nom, expire_le=FUTUR)
        scopes = tuple(self.alice.bus.state.get("Delegation", delegation)["permissions"])
        return self.atelier(AgentPrincipal(nom, scopes=scopes, delegation_id=delegation))

    def monte(self, atelier=None):
        atelier = atelier or self.alice
        production = atelier.creer_production("Démo")["production_id"]
        atelier.importer(production, "rush.mp4")
        atelier.monter(production)
        return production

    def appels(self, nom):
        trace = self.tmp / "appels.txt"
        return trace.read_text().split().count(nom) if trace.exists() else 0


class Parcours(Cas):
    def test_complet(self):
        agent = self.agent()
        production = self.monte(agent)
        montage = agent.lire_montage(production)
        self.assertEqual((montage["version"], len(montage["mots"])), (1, len(TEXTES)))
        corrige = agent.corriger(production, supprimer(0, 2), "retire le bonjour", 1)
        self.assertEqual(corrige["version"], 2)
        self.assertFalse(agent.lire_montage(production)["mots"][0]["visible"])
        self.assertEqual(agent.revenir_a(production, 1, version_attendue=2)["version"], 3)
        versions = agent.lister_versions(production)
        self.assertEqual(versions[1]["message"], "retire le bonjour")
        self.assertEqual(versions[1]["resume"], corrige["resume"])
        self.assertEqual(versions[2]["duree_ms"], versions[0]["duree_ms"])
        premier = agent.previsualiser(production)
        self.assertFalse(premier["reutilise"])
        self.assertTrue(agent.exporter(production, "16:9")["reutilise"])
        self.assertEqual(Path(agent.exporter(production, "9:16")["chemin"]).read_bytes(), b"MP4 9:16")
        self.assertEqual(self.appels("rendre"), 2)
        agent.demander_approbation(production)
        self.assertEqual(self.alice.approuver(production, 3)["etape"], "approved")
        self.assertTrue(self.alice.lister_versions(production)[2]["approuvee"])
        # Une correction après approbation rouvre le montage.
        agent.corriger(production, supprimer(3, 3), "retire voici", 3)
        self.assertEqual(agent.lire_montage(production)["etape"], "edit")

    def test_demande_impossible_ne_cree_rien(self):
        production = self.monte()
        for operations in (supprimer(0, 99), supprimer(0, len(TEXTES) - 1),
                           supprimer(0, 0) + [{"op": "supprimer_plan", "clip_id": "plan-9"}]):
            with self.assertRaises(ContentFactoryError):
                self.alice.corriger(production, operations, "impossible", 1)
        with self.assertRaises(ConflictError):
            self.alice.corriger(production, supprimer(0, 0), "en retard", 7)
        with self.assertRaises(InvalidRequest):
            self.alice.revenir_a(production, 1)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)


class Persistance(Cas):
    def test_redemarrage_et_rejeu(self):
        production = self.alice.creer_production("Démo", cle="c1")["production_id"]
        media = self.alice.importer(production, "rush.mp4", cle="i1")
        v1 = self.alice.monter(production, cle="m1")
        v2 = self.alice.corriger(production, supprimer(0, 0), "coupe", 1, cle="k1")
        evenements = len(self.alice.bus.audit.events)
        self.alice.fermer()

        relu = self.atelier(humain("alice"))
        self.assertEqual(relu.creer_production("Démo", cle="c1")["production_id"], production)
        self.assertEqual(relu.importer(production, "rush.mp4", cle="i1"), media)
        self.assertEqual(relu.importer(production, "rush.mp4"), media)
        self.assertEqual(relu.monter(production, cle="m1"), v1)
        self.assertEqual(relu.corriger(production, supprimer(0, 0), "coupe", 1, cle="k1"), v2)
        with self.assertRaises(ConflictError):
            relu.corriger(production, supprimer(1, 1), "autre", 1, cle="k1")
        self.assertEqual(len(relu.lister_productions()), 1)
        self.assertEqual(len(relu.lister_versions(production)), 2)
        self.assertEqual(len(relu.bus.state.all("MediaAsset")), 1)
        self.assertEqual(len(relu.bus.audit.events), evenements)
        self.assertEqual(self.appels("transcrire"), 1)

    def test_idempotence_et_refus_du_bus_persistes(self):
        enveloppe = self.alice._enveloppe(
            "production.create", {"title": "T", "target_ratio": "16:9", "target_duration_ms": 1000})
        premier = self.alice.bus.execute(enveloppe, principal=self.alice.principal)
        intrus = dict(enveloppe, actor="eve", idempotency_key="autre")
        self.alice.bus.execute(intrus, principal=humain("eve"))
        relu = self.atelier(humain("alice"))
        rejeu = relu.bus.execute(enveloppe, principal=relu.principal)
        self.assertTrue(rejeu.replayed)
        self.assertEqual(rejeu.result, premier.result)
        self.assertEqual([e["actor"] for e in relu.bus.denied.events], ["eve"])


class Isolation(Cas):
    def test_trois_workspaces(self):
        ateliers = {"alice": self.alice}
        for nom in ("bruno", "chloe"):
            creer_espace(self.tmp / "racine", nom, nom)
            ateliers[nom] = self.atelier(humain(nom))
        productions = {nom: self.monte(a) for nom, a in ateliers.items()}
        for nom, atelier in ateliers.items():
            self.assertEqual([p["production_id"] for p in atelier.lister_productions()], [productions[nom]])
            for autre, cible in productions.items():
                if autre == nom:
                    continue
                for tentative in (
                        lambda: atelier.lire_montage(cible), lambda: atelier.lister_versions(cible),
                        lambda: atelier.importer(cible, "rush.mp4"), lambda: atelier.monter(cible),
                        lambda: atelier.corriger(cible, supprimer(0, 0), "vol", 1),
                        lambda: atelier.revenir_a(cible, 1), lambda: atelier.previsualiser(cible),
                        lambda: atelier.exporter(cible, "9:16"), lambda: atelier.demander_approbation(cible),
                        lambda: atelier.approuver(cible, 1)):
                    with self.assertRaisesRegex(InvalidRequest, "production inconnue"):
                        tentative()
        for faux in ("prod_" + "0" * 32, "../" + self.ws, productions["bruno"] + "/..", None):
            with self.assertRaisesRegex(InvalidRequest, "production inconnue"):
                self.alice.lire_montage(faux)
        for dossier in (self.tmp / "racine").glob("ws_*"):
            self.assertEqual(len(list(dossier.iterdir())), 1)
        with self.assertRaises(PermissionDenied):
            ouvrir(self.tmp, humain("bruno"), workspace_id=self.ws)
        # Un agent d'alice ne sort pas du workspace d'alice, même en le demandant.
        agent = self.agent()
        with self.assertRaises(PermissionDenied):
            ouvrir(self.tmp, agent.principal, workspace_id=ateliers["bruno"].workspace_id)


class FauxPostiz:
    """Transport seul simulé : le client Postiz est le vrai."""

    def __init__(self):
        self.appels = []

    def __call__(self, methode, url, entetes, corps, delai):
        self.appels.append((methode, url.rsplit("/", 1)[-1], corps))
        reponse = {"id": "m1", "path": "/m1.mp4"} if url.endswith("/upload") else [{"postId": "post-1"}]
        return 201, json.dumps(reponse).encode()


class Publication(Cas):
    def test_de_bout_en_bout(self):
        agent = self.agent()
        production = self.monte(agent)
        prete = agent.preparer_publication(production, 1, "integ-1", "Ma vidéo", cle="p1")
        self.assertEqual(agent.preparer_publication(production, 1, "integ-1", "Ma vidéo", cle="p1"), prete)
        identifiant = prete["publication_id"]
        self.assertEqual(agent.publier(identifiant), {"publication_id": identifiant, "etat": "queued",
                                                      "sans_approbation": True})
        with self.assertRaises(PermissionDenied):
            agent.livrer_publications()
        [en_attente] = self.alice.livrer_publications(lambda ws: None)
        self.assertEqual((en_attente["etat"], en_attente["erreur"]), ("queued", "en attente de configuration Postiz"))
        postiz = FauxPostiz()
        client = PostizClient("http://127.0.0.1:1/public/v1", "cle", transport=postiz)
        [envoyee] = self.alice.livrer_publications(lambda ws: client)
        self.assertEqual((envoyee["etat"], envoyee["external_post_id"]), ("sent_draft", "post-1"))
        self.assertIn(b"MP4 16:9", postiz.appels[0][2])
        self.assertEqual(self.alice.livrer_publications(lambda ws: client), [])
        self.assertEqual(self.appels("rendre"), 1)

    def test_approbation_obligatoire(self):
        agent = self.agent()
        production = self.monte(agent)
        self.alice._commande("workspace.settings", approbation_publication="obligatoire")
        identifiant = agent.preparer_publication(production, 1, "integ-1", "Texte")["publication_id"]
        with self.assertRaisesRegex(CommandeRefusee, "décision humaine"):
            agent.publier(identifiant)
        agent.demander_approbation(production)
        self.alice.approuver(production, 1)
        with self.assertRaisesRegex(CommandeRefusee, "contenu exact"):
            self.alice.publier(identifiant)
        self.alice.approuver(production, 1, publication_id=identifiant)
        self.assertFalse(self.alice.publier(identifiant)["sans_approbation"])

    def test_publication_d_un_autre_workspace_invisible(self):
        production = self.monte()
        identifiant = self.alice.preparer_publication(production, 1, "integ-1", "Texte")["publication_id"]
        creer_espace(self.tmp / "racine", "bruno", "bruno")
        bruno = self.atelier(humain("bruno"))
        for tentative in (lambda: bruno.publier(identifiant), lambda: bruno.etat_publication(identifiant),
                          lambda: bruno.etat_publication("pub_" + "0" * 32)):
            with self.assertRaisesRegex(InvalidRequest, "publication inconnue"):
                tentative()
        self.assertEqual(bruno.livrer_publications(lambda ws: None), [])


class Interruption(Cas):
    def test_processus_tue_pendant_un_rendu(self):
        production = self.monte()
        contexte = multiprocessing.get_context("spawn")
        processus = contexte.Process(target=_rendu_sans_fin, args=(str(self.tmp), production))
        processus.start()
        for _ in range(600):
            if self.appels("rendre"):
                break
            time.sleep(0.05)
        # Une correction passe pendant le rendu.
        self.assertEqual(self.alice.corriger(production, supprimer(0, 0), "pendant", 1)["version"], 2)
        racine = self.tmp / "racine"
        # Rendu en cours : un nouveau démarrage n'efface rien.
        self.atelier(humain("alice"))
        self.assertEqual(len(list(racine.glob("travail-*"))), 1)
        processus.kill()
        processus.join(30)
        self.atelier(humain("alice"))
        self.assertEqual(list(racine.glob("travail-*")), [])
        self.assertEqual(list(racine.glob("ws_*/prod_*/rendus/*")), [])
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["pending"])
        self.assertFalse(self.alice.exporter(production, "16:9", version=1)["reutilise"])
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["failed", "succeeded"])
        rendus = self.tmp / "racine" / self.ws / production / "rendus"
        self.assertEqual([f.name for f in rendus.iterdir()], ["v1-16x9.mp4"])
        self.assertEqual(list((self.tmp / "racine").glob("travail-*")), [])


class Relecture(Cas):
    def test_import_pendant_monter(self):
        production = self.alice.creer_production("x")["production_id"]
        self.alice.importer(production, "rush.mp4")
        (self.tmp / "depot" / "deux.mp4").write_bytes(b"second rush")
        cas = self

        class Moteur(FauxMoteur):
            def transcrire(self, *args, **kwargs):
                cas.atelier(humain("alice")).importer(production, "deux.mp4")
                return super().transcrire(*args, **kwargs)

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        with self.assertRaisesRegex(ConflictError, "pendant le montage"):
            self.alice.monter(production)
        self.assertEqual(self.alice.bus.state.all("EditVersion"), [])
        self.alice.moteur = FauxMoteur(self.tmp / "appels.txt")
        self.assertEqual(self.alice.monter(production)["version"], 1)
        self.assertEqual(len(self.alice._version(production)["document"]["sources"]), 2)

    def test_un_repli_de_datation_se_voit_et_se_retente(self):
        production = self.alice.creer_production("x")["production_id"]
        self.alice.importer(production, "rush.mp4")

        class Moteur(FauxMoteur):
            datage = {"dates": "whisper", "raison": "l'alignement a échoué"}

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        with mock.patch.object(self.alice.correction, "document_initial", side_effect=InvalidRequest("panne")):
            with self.assertRaises(InvalidRequest):
                self.alice.monter(production)
        self.alice.moteur.datage = {"dates": "fusealign"}
        rendu = self.alice.monter(production)
        self.assertEqual([{"source_id": "src-1", "dates": "fusealign"}], rendu["datation"])
        self.assertEqual(rendu["datation"], self.alice.lire_montage(production)["datation"])
        self.assertEqual(2, (self.tmp / "appels.txt").read_text().splitlines().count("transcrire"))

    def test_lien_substitue_au_moment_de_l_ouverture(self):
        production = self.alice.creer_production("x")["production_id"]
        (self.tmp / "secret").write_bytes(b"SECRET")
        ouvrir_vrai = os.open

        def substituer(chemin, *args, **kwargs):
            if chemin == "rush.mp4":
                (self.tmp / "depot" / "rush.mp4").unlink()
                (self.tmp / "depot" / "rush.mp4").symlink_to(self.tmp / "secret")
            return ouvrir_vrai(chemin, *args, **kwargs)

        with mock.patch("content_factory.atelier.os.open", substituer), self.assertRaises(InvalidRequest):
            self.alice.importer(production, "rush.mp4")
        self.assertEqual(self.alice.bus.state.all("MediaAsset"), [])
        os.mkfifo(self.tmp / "depot" / "tube.mp4")
        with self.assertRaises(InvalidRequest):
            self.alice.importer(production, "tube.mp4")

    def test_rendu_d_une_autre_version_non_reutilise(self):
        production = self.monte()
        premier = self.alice.exporter(production, "16:9")
        self.alice.corriger(production, supprimer(0, 0), "coupe", 1)

        class Moteur(FauxMoteur):
            def rendre(self, document, medias, ratio, sortie, dossier):
                Path(sortie).write_bytes(b"version 2")

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        second = self.alice.exporter(production, "16:9")
        shutil.copyfile(premier["chemin"], second["chemin"])
        refait = self.alice.exporter(production, "16:9")
        self.assertFalse(refait["reutilise"])
        self.assertEqual(Path(refait["chemin"]).read_bytes(), b"version 2")

    def test_original_modifie_pendant_le_rendu(self):
        production = self.monte()

        class Moteur(FauxMoteur):
            def rendre(self, document, medias, ratio, sortie, dossier):
                original = next(iter(medias.values()))
                os.chmod(original, 0o600)
                Path(original).write_bytes(b"ALTERE")
                Path(sortie).write_bytes(b"rendu")

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        with self.assertRaises(IntegrityError):
            self.alice.exporter(production, "16:9")
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["failed"])
        self.assertEqual(list((self.tmp / "racine" / self.ws / production / "rendus").iterdir()), [])

    def test_aucun_acces_pour_les_autres_comptes(self):
        ancien = os.umask(0o022)
        self.addCleanup(os.umask, ancien)
        production = self.monte()
        self.alice.exporter(production, "16:9")
        racine = self.tmp / "racine"
        ouverts = [str(f) for f in [racine, *racine.rglob("*")] if stat.S_IMODE(f.stat().st_mode) & 0o077]
        self.assertEqual(ouverts, [])

    def test_ouvrir_un_second_atelier_garde_les_verrous(self):
        base = self.tmp / "racine" / "atelier.sqlite3"
        self.atelier(humain("alice"))  # même processus, même base
        # La connexion WAL tient un verrou partagé : un autre processus ne doit pas pouvoir le prendre.
        sonde_verrou = ("import fcntl, os, sys\n"
                        "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                        "try:\n"
                        "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)\n"
                        "except OSError:\n"
                        "    print('tenu')\n"
                        "else:\n"
                        "    print('perdu')\n")
        resultat = subprocess.run([sys.executable, "-c", sonde_verrou, str(base)],
                                  capture_output=True, text=True, check=True)
        self.assertEqual(resultat.stdout.strip(), "tenu")

    def test_message_borne(self):
        production = self.monte()
        with self.assertRaisesRegex(InvalidRequest, "trop long"):
            self.alice.corriger(production, supprimer(0, 0), "x" * 2001, 1)
        self.assertEqual(self.alice.corriger(production, supprimer(0, 0), "x" * 2000, 1)["version"], 2)

    def test_erreurs_metier_claires(self):
        production = self.monte()
        for appel in (lambda: self.alice.corriger(production, supprimer(0, 0), "a\udcff", 1),
                      lambda: self.alice.corriger(production, supprimer(0, 0), None, 1),
                      lambda: self.alice.corriger(production, supprimer(0, 0), 12, 1),
                      lambda: self.alice.corriger(production, supprimer(float("nan"), 1), "m", 1, cle="n"),
                      lambda: self.alice.corriger(production, supprimer(0, 0), "m", "1"),
                      lambda: self.alice.corriger(production, 3, "m", 1),
                      lambda: self.alice.revenir_a(production, "1"),
                      lambda: self.alice.importer(production, "a\0b"),
                      lambda: self.alice.creer_production("t\0")):
            with self.assertRaises(InvalidRequest):
                appel()
        # Un antislash suivi de « u0000 » est un texte ordinaire.
        self.alice.creer_production("\\u0000")
        self.alice.bus.base._connexion.execute("pragma busy_timeout=100")
        autre = sqlite3.connect(self.tmp / "racine" / "atelier.sqlite3", isolation_level=None)
        self.addCleanup(autre.close)
        autre.execute("begin immediate")
        with self.assertRaisesRegex(ConflictError, "base occupée"):
            self.alice.corriger(production, supprimer(0, 0), "m", 1)
        autre.execute("rollback")
        self.assertEqual(self.alice.corriger(production, supprimer(0, 0), "m", 1)["version"], 2)

    def test_depot_et_racine_imbriques_refuses(self):
        racine = self.tmp / "racine"
        for depot in (self.tmp, racine, racine / self.ws):
            with self.assertRaisesRegex(InvalidRequest, "imbriqués"):
                Atelier(racine, FauxMoteur(self.tmp / "t"), humain("alice"), depot=depot, sonde=sonde)


class DeuxSources(Cas):
    def test_deux_medias_dans_une_production(self):
        (self.tmp / "depot" / "deux.mp4").write_bytes(b"second rush")
        production = self.alice.creer_production("x")["production_id"]
        self.alice.importer(production, "rush.mp4")
        self.alice.importer(production, "deux.mp4")
        self.alice.monter(production)
        n = len(TEXTES)
        self.assertEqual(self.appels("premier=0"), 1)
        self.assertEqual(self.appels(f"premier={n}"), 1)
        montage = self.alice.lire_montage(production)
        self.assertEqual([m["id"] for m in montage["mots"]], list(range(2 * n)))
        self.assertEqual({p["source_id"] for p in montage["plans"]}, {"src-1", "src-2"})
        # Une coupe dans la seconde source ne touche pas la première.
        self.alice.corriger(production, supprimer(n, n + 1), "coupe la seconde", 1)
        visibles = [m["visible"] for m in self.alice.lire_montage(production)["mots"]]
        self.assertEqual(visibles, [True] * n + [False, False] + [True] * (n - 2))
        cas = self

        class Moteur(FauxMoteur):
            def rendre(self, document, medias, ratio, sortie, dossier):
                cas.assertEqual(sorted(medias), ["src-1", "src-2"])
                return super().rendre(document, medias, ratio, sortie, dossier)

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        self.assertFalse(self.alice.exporter(production, "16:9")["reutilise"])


class Pannes(Cas):
    def test_volume_hors_bornes(self):
        production = self.monte()
        for gain in (-61, 21):
            with self.assertRaisesRegex(InvalidRequest, "gain_db"):
                self.alice.corriger(production, [{"op": "volume", "clip_id": None, "gain_db": gain}], "fort", 1)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)

    def test_disque_plein(self):
        production = self.alice.creer_production("x")["production_id"]
        with mock.patch("content_factory.atelier.shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "plein")):
            with self.assertRaisesRegex(ContentFactoryError, "espace disque insuffisant"):
                self.alice.importer(production, "rush.mp4")
        self.alice.importer(production, "rush.mp4")
        self.alice.monter(production)

        class Moteur(FauxMoteur):
            def rendre(self, *args):
                raise ErreurMoteur("ffmpeg a échoué (code 1) : No space left on device")

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        with self.assertRaisesRegex(ContentFactoryError, "espace disque insuffisant"):
            self.alice.exporter(production, "16:9")
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["failed"])


class BasePleine(Cas):
    def test_base_pleine(self):
        connexion = self.alice.bus.base._connexion
        pages = connexion.execute("pragma page_count").fetchone()[0]
        connexion.execute(f"pragma max_page_count={pages}")
        with self.assertRaisesRegex(ContentFactoryError, "espace disque insuffisant"):
            for _ in range(50):
                self.alice.creer_production("t" * 3000)
        self.assertFalse(connexion.in_transaction)
        connexion.execute("pragma max_page_count=1000000")
        self.alice.creer_production("après")


class Essai(Cas):
    def test_simuler_ne_cree_rien(self):
        agent = self.agent()
        production = self.monte(agent)
        evenements = len(self.alice.bus.audit.events)
        essai = agent.corriger(production, supprimer(0, 1), "coupe", 1, simuler=True)
        self.assertEqual((essai["version"], essai["simulation"]), (1, True))
        self.assertLess(essai["duree_ms"]["apres"], essai["duree_ms"]["avant"])
        self.assertNotEqual(essai["phrases"]["avant"], essai["phrases"]["apres"])
        self.assertTrue(essai["plans"])
        with self.assertRaises(InvalidRequest):
            agent.corriger(production, supprimer(0, 99), "impossible", 1, simuler=True)
        with self.assertRaises(ConflictError):
            agent.corriger(production, supprimer(0, 1), "coupe", 2, simuler=True)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)
        self.assertEqual(len(self.alice.bus.audit.events), evenements)
        self.assertEqual(self.appels("rendre"), 0)
        self.assertEqual(agent.corriger(production, supprimer(0, 1), "coupe", 1)["resume"], essai["resume"])

    def test_simuler_montre_la_pause(self):
        production = self.monte()
        essai = self.alice.corriger(production, [{"op": "ajouter_pause", "avant_mot": 3, "duree_ms": 500}],
                                    "un temps", 1, simuler=True)
        self.assertIn(520, [p["apres"].get("pause_avant_ms") for p in essai["plans"] if p["apres"]])
        self.assertGreater(essai["duree_ms"]["apres"], essai["duree_ms"]["avant"])

    def test_simuler_exige_les_droits_d_enregistrement(self):
        production = self.monte()
        # Sans edit.version.commit, l'atelier ne s'ouvre même pas.
        delegation = self.alice.deleguer("sans-note", expire_le=FUTUR)
        scopes = tuple(p for p in self.alice.bus.state.get("Delegation", delegation)["permissions"]
                       if p != "review.comment.add")
        agent = self.atelier(AgentPrincipal("sans-note", scopes=scopes, delegation_id=delegation))
        with self.assertRaises(CommandeRefusee):
            agent.corriger(production, supprimer(0, 0), "coupe", 1, simuler=True)

    def test_parole_non_transcrite_signalee_et_retirable(self):
        class Moteur(FauxMoteur):
            def transcrire(self, *args, **kwargs):
                # Le mot 3 manque : on l'entend, la transcription ne l'a pas.
                mots = super().transcrire(*args, **kwargs)
                return [m for m in mots if m["id"] != 3]

        self.alice.moteur = Moteur(self.tmp / "appels.txt")
        production = self.monte()
        montage = self.alice.lire_montage(production)
        [zone] = montage["parole_non_transcrite"]
        self.assertEqual((zone["debut_ms"], zone["fin_ms"], zone["mot_avant"], zone["mot_apres"]),
                         (1800, 2600, 2, 3))
        self.assertNotIn("texte", zone)
        [plan] = montage["plans"]
        coupe = self.alice.corriger(production, supprimer(0, 0), "début", 1, simuler=True)
        self.assertFalse(any("non transcrite" in r for r in coupe["resume"]))  # zone intacte
        operations = [{"op": "scinder_plan", "avant_mot": 3},
                      {"op": "raccourcir", "clip_id": plan["id"], "bord": "fin", "ms": 640}]
        partiel = [operations[0], {**operations[1], "ms": 300}]
        essai = self.alice.corriger(production, partiel, "un bout", 1, simuler=True)
        self.assertTrue(any("non transcrite encore entendue" in r for r in essai["resume"]), essai["resume"])
        self.alice.corriger(production, operations, "retire le passage", 1)
        self.assertEqual(self.alice.lire_montage(production)["parole_non_transcrite"], [])


class Droits(Cas):
    def test_agent_n_approuve_pas(self):
        agent = self.agent()
        production = self.monte(agent)
        agent.demander_approbation(production)
        with self.assertRaisesRegex(CommandeRefusee, "décision humaine"):
            agent.approuver(production, 1)
        self.assertEqual(self.alice.lire_montage(production)["etape"], "review")
        self.assertEqual(self.alice.bus.state.all("Approval"), [])
        dernier = self.alice.bus.audit.events[-1]
        self.assertEqual((dernier["action"], dernier["payload"]["status"]), ("approval.decide", "rejected"))

    def test_refus_metier_conserve_dans_l_audit(self):
        production = self.monte()
        self.alice.demander_approbation(production)
        with self.assertRaisesRegex(CommandeRefusee, "transition interdite"):
            self.alice.demander_approbation(production)
        dernier = self.alice.bus.audit.events[-1]
        self.assertEqual((dernier["action"], dernier["payload"]["status"]), ("production.transition", "rejected"))

    def test_delegation_revoquee(self):
        agent = self.agent()
        production = self.monte(agent)
        self.alice.revoquer(agent.principal.delegation_id)
        with self.assertRaises(PermissionDenied):
            agent.lire_montage(production)
        with self.assertRaises(PermissionDenied):
            agent.corriger(production, supprimer(0, 0), "trop tard", 1)


class Fichiers(Cas):
    def test_import_limite_au_depot(self):
        production = self.alice.creer_production("Démo")["production_id"]
        (self.tmp / "secret.mp4").write_bytes(b"secret")
        (self.tmp / "depot" / "lien.mp4").symlink_to(self.tmp / "secret.mp4")
        (self.tmp / "depot" / "note.txt").write_text("x")
        for chemin in ("../secret.mp4", str(self.tmp / "secret.mp4"), "lien.mp4", "note.txt", "absent.mp4"):
            with self.assertRaises(InvalidRequest):
                self.alice.importer(production, chemin)
        self.assertEqual(self.alice.bus.state.all("MediaAsset"), [])

    def test_original_intact_et_verifie(self):
        production = self.monte()
        [original] = (self.tmp / "racine" / self.ws / production / "originaux").iterdir()
        self.alice.corriger(production, supprimer(0, 0), "coupe", 1)
        self.alice.exporter(production, "16:9")
        self.assertEqual(original.read_bytes(), b"video originale")
        self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o400)
        self.assertEqual((self.tmp / "depot" / "rush.mp4").read_bytes(), b"video originale")
        original.chmod(0o644)
        original.write_bytes(b"alteree")
        with self.assertRaises(IntegrityError):
            self.alice.exporter(production, "9:16")
        self.assertEqual(self.appels("rendre"), 1)

    def test_echec_de_rendu_sans_etat_corrompu(self):
        production = self.monte()
        panne = self.atelier(humain("alice"), moteur=FauxMoteur(self.tmp / "appels.txt", echec=True))
        with self.assertRaisesRegex(InvalidRequest, "panne"):
            panne.exporter(production, "16:9")
        rendus = self.tmp / "racine" / self.ws / production / "rendus"
        self.assertEqual(list(rendus.iterdir()), [])
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["failed"])
        self.assertFalse(self.alice.exporter(production, "16:9")["reutilise"])
        self.assertEqual(len(self.alice.lister_versions(production)), 1)


class MoteurSansFin(FauxMoteur):
    def rendre(self, document, medias, ratio, sortie, dossier):
        Path(sortie).write_bytes(b"partiel")
        self._noter("rendre")
        time.sleep(120)


def _rendu_sans_fin(tmp, production):
    ouvrir(tmp, humain("alice"), moteur=MoteurSansFin(Path(tmp) / "appels.txt")).exporter(production, "16:9")


def _processus(tmp, action, production, numero, barriere, file):
    atelier = ouvrir(tmp, humain("alice"))
    barriere.wait()
    try:
        if action == "corriger":
            atelier.corriger(production, supprimer(numero, numero), f"processus {numero}", 1)
            file.put("ok")
        elif action == "rendre":
            file.put("reutilise" if atelier.exporter(production, "9:16")["reutilise"] else "ok")
        else:
            for i in range(20):
                atelier.creer_production(f"p{numero}-{i}")
            file.put("ok")
    except ConflictError:
        file.put("conflit")
    except BaseException as erreur:
        file.put(repr(erreur))


class Concurrence(Cas):
    def lancer(self, action, production=""):
        contexte = multiprocessing.get_context("spawn")
        barriere, file = contexte.Barrier(2), contexte.Queue()
        processus = [contexte.Process(target=_processus, args=(str(self.tmp), action, production, n, barriere, file))
                     for n in (0, 1)]
        for p in processus:
            p.start()
        resultats = sorted(file.get(timeout=60) for _ in processus)
        for p in processus:
            p.join(60)
        return resultats

    def test_deux_processus_ecrivent(self):
        self.assertEqual(self.lancer("creer"), ["ok", "ok"])
        self.assertEqual(len(self.alice.lister_productions()), 40)
        self.assertEqual(len(self.alice.bus.audit.events), 40)

    def test_deux_corrections_de_la_meme_version(self):
        production = self.monte()
        self.assertEqual(self.lancer("corriger", production), ["conflit", "ok"])
        self.assertEqual([v["version"] for v in self.alice.lister_versions(production)], [1, 2])

    def test_un_seul_rendu(self):
        production = self.monte()
        self.assertEqual(self.lancer("rendre", production), ["ok", "reutilise"])
        self.assertEqual(self.appels("rendre"), 1)


if __name__ == "__main__":
    unittest.main()
