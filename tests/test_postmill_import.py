"""Import depuis la médiathèque Postmill (PLT-1083), avec de vrais serveurs HTTP locaux.

NOT_TESTED : le vrai Postmill. La forme de la réponse de ``filesSearch`` est déduite de sa source
v2.0.0 (``chat/tools/files.search.tool.ts`` : ``output[].{id,name,path,type}``).
"""

import fcntl
import json
import os
import shutil
import socket
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from content_factory.errors import ContentFactoryError, InvalidRequest, PermissionDenied
from content_factory.identity import AgentPrincipal
from content_factory.postmill import PAR_PAGE, Postmill
from tests.test_atelier import FUTUR, Cas, creer_espace, humain, ouvrir
# Les modules, pas les classes : importées, unittest rejouerait ici tous leurs tests.
from tests import test_mcp_http as http_essai, test_mcp_serveur as stdio_essai

CLE_ALICE, CLE_BOB = "cle-postmill-alice-essai", "cle-postmill-bob-essai"
VIDEO = b"video de la mediatheque" * 100


@contextmanager
def serveur(repondre):
    """``repondre(requete, corps)`` sur un port libre ; rend l'adresse et les requêtes reçues."""
    recues = []

    class Requete(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def servir(self):
            corps = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            recues.append((self.command, self.path, dict(self.headers), corps))
            repondre(self, corps)

        do_GET = do_POST = servir

    http = ThreadingHTTPServer(("127.0.0.1", 0), Requete)
    fil = threading.Thread(target=http.serve_forever, daemon=True)
    fil.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}", recues
    finally:
        http.shutdown()
        http.server_close()


def envoyer(requete, statut, corps=b"", **entetes):
    requete.send_response(statut)
    entetes = {"Content-Length": str(len(corps)), **{n.replace("_", "-"): v for n, v in entetes.items()}}
    for nom, valeur in entetes.items():
        requete.send_header(nom, valeur)
    requete.end_headers()
    requete.wfile.write(corps)


def mcp(bibliotheques, *, sse=False):
    """Faux ``/api/mcp`` : une bibliothèque par clé, pages de ``PAR_PAGE``."""

    def repondre(requete, corps):
        cle = requete.headers.get("Authorization", "").removeprefix("Bearer ")
        if requete.path != "/api/mcp" or cle not in bibliotheques:
            return envoyer(requete, 403, b"Invalid API Key")
        message = json.loads(corps)
        if message["method"] == "notifications/initialized":
            return envoyer(requete, 202)
        if message["method"] == "initialize":
            resultat = {"protocolVersion": "2025-06-18", "capabilities": {}}
        else:
            assert requete.headers["Mcp-Session-Id"] == "s1"
            assert message["params"]["name"] == "filesSearch"
            page = message["params"]["arguments"]["page"]
            sortie = {"output": bibliotheques[cle][(page - 1) * PAR_PAGE:page * PAR_PAGE]}
            resultat = {"content": [{"type": "text", "text": json.dumps(sortie)}]}
        texte = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": resultat})
        if sse:
            texte = f"event: message\ndata: {texte}\n\n"
        envoyer(requete, 200, texte.encode(), Mcp_Session_Id="s1",
                Content_Type="text/event-stream" if sse else "application/json")

    return repondre


def fichier(identifiant, adresse):
    return {"id": identifiant, "name": f"{identifiant}.mp4", "path": adresse, "type": "video/mp4", "tags": []}


def videos(requete, corps):
    envoyer(requete, 200, VIDEO)


@contextmanager
def mediatheque(fichiers=videos, adresse=None, **options):
    """Les deux hôtes. ``adresse(base)`` : l'adresse que Postmill annonce pour ``m-alice``."""
    adresse = adresse or (lambda base: f"{base}/tenant/a.mp4")
    bibliotheques = {CLE_ALICE: [], CLE_BOB: []}
    with serveur(fichiers) as (medias, demandes), serveur(mcp(bibliotheques, **options)) as (postmill, appels):
        bibliotheques[CLE_ALICE].append(fichier("m-alice", adresse(medias)))
        bibliotheques[CLE_BOB].append(fichier("m-bob", f"{medias}/tenant/b.mp4"))
        client = Postmill(postmill, CLE_ALICE, medias=medias, delai_s=10)
        yield client, medias, demandes, appels, bibliotheques


class Import(Cas):
    def setUp(self):
        super().setUp()
        self.production = self.alice.creer_production("x")["production_id"]

    def restes(self):
        return sorted(p.name for p in (self.tmp / "racine").glob("ws_*/prod_*/originaux/*"))

    def refuse(self, motif, client, identifiant="m-alice", erreur=ContentFactoryError):
        with self.assertRaisesRegex(erreur, motif) as contexte:
            self.alice.importer_depuis_postmill(self.production, identifiant, client)
        self.assertNotIn(CLE_ALICE, str(contexte.exception))
        self.assertEqual([], self.restes())
        self.assertEqual([], self.alice._assets(self.production))

    def test_liste_puis_import_idempotent_sans_cle_vers_l_hote_des_fichiers(self):
        with mediatheque() as (client, _, demandes, appels, _b):
            liste = self.alice.lister_medias_postmill(client)
            self.assertEqual([{"media_id": "m-alice", "nom": "m-alice.mp4", "type": "video/mp4"}], liste["medias"])
            self.assertFalse(liste["suite"])
            premier = self.alice.importer_depuis_postmill(self.production, "m-alice", client)
            self.assertEqual(premier, self.alice.importer_depuis_postmill(self.production, "m-alice", client))
        self.assertEqual([premier["sha256"] + ".mp4"], self.restes())
        self.assertEqual(1, len(self.alice._assets(self.production)))
        original = self.alice._original(self.production, self.alice._assets(self.production)[0])
        self.assertEqual(VIDEO, original.read_bytes())
        self.assertEqual(["/tenant/a.mp4"] * 2, [d[1] for d in demandes])
        for _methode, _chemin, entetes, _corps in demandes:
            self.assertNotIn("Authorization", entetes)
            self.assertNotIn(CLE_ALICE, json.dumps(entetes))
        self.assertTrue(all(a[2]["Authorization"] == f"Bearer {CLE_ALICE}" for a in appels))

    def test_page_suivante_et_reponse_en_flux(self):
        with mediatheque(sse=True) as (client, medias, _, _a, bibliotheques):
            bibliotheques[CLE_ALICE][:0] = [fichier(f"m{i}", f"{medias}/t/{i}.mp4") for i in range(PAR_PAGE)]
            self.assertTrue(client.lister_videos(1)["suite"])
            self.assertEqual(["m-alice"], [m["media_id"] for m in client.lister_videos(2)["medias"]])
            self.alice.importer_depuis_postmill(self.production, "m-alice", client)

    def test_autre_adresse_refusee_avant_tout_telechargement(self):
        for adresse in (
                lambda base: base.replace("127.0.0.1", "localhost") + "/t/a.mp4",
                lambda base: "http://127.0.0.1:1/t/a.mp4",
                lambda base: base.replace("http:", "https:") + "/t/a.mp4",
                lambda base: base.replace("//", "//u:p@") + "/t/a.mp4",
                lambda base: base + "@exemple.invalid/a.mp4",
                lambda base: base + "/t/a.mp4?x=1",
                lambda base: base + "/t/../a.mp4",
                lambda base: base + "/t/a.mp4\r\nX-A: 1",
                lambda base: "/uploads/a.mp4"):
            with self.subTest(adresse("http://127.0.0.1:9")), mediatheque(adresse=adresse) as (client, _, demandes, *_r):
                self.refuse("adresse du média refusée", client, erreur=InvalidRequest)
                self.assertEqual([], demandes)

    def test_redirection_refusee(self):
        with serveur(videos) as (ailleurs, recues):
            def rediriger(requete, corps):
                envoyer(requete, 302, Location=ailleurs + "/t/a.mp4")

            with mediatheque(rediriger) as (client, *_r):
                self.refuse("HTTP 302", client)
        self.assertEqual([], recues)

    def test_taille_annoncee_trop_grande_ou_absente(self):
        def enorme(requete, corps):
            envoyer(requete, 200, b"x", Content_Length=str(2 * 1024**3))

        def sans_taille(requete, corps):
            requete.send_response(200)
            requete.end_headers()
            requete.wfile.write(VIDEO)

        with mediatheque(enorme) as (client, *_r):
            self.refuse("trop gros", client, erreur=InvalidRequest)
        with mediatheque(sans_taille) as (client, *_r):
            self.refuse("taille du média non annoncée", client)
        with mediatheque() as (client, _, _d, _a, _b):
            with self.assertRaisesRegex(InvalidRequest, "trop gros"):
                client.telecharger("/t/a.mp4", self.tmp / "petit", taille_max=len(VIDEO) - 1)
            self.assertFalse((self.tmp / "petit").exists())

    def test_coupure_en_cours(self):
        def couper(requete, corps):
            envoyer(requete, 200, VIDEO[:10], Content_Length=str(len(VIDEO)))
            requete.close_connection = True

        with mediatheque(couper) as (client, *_r):
            self.refuse("interrompu", client)

    def test_delai_total(self):
        def goutte(requete, corps):
            requete.send_response(200)
            requete.send_header("Content-Length", "100")
            requete.end_headers()
            try:
                for _ in range(100):
                    requete.wfile.write(b"x")
                    time.sleep(0.05)
            except OSError:
                pass

        with mediatheque(goutte) as (client, *_r):
            client.delai_s = 0.5
            self.refuse("délai de téléchargement dépassé", client)

    def test_morceaux_au_dela_de_la_taille_annoncee_jamais_ecrits(self):
        def mentir(requete, corps):
            requete.send_response(200)
            requete.send_header("Content-Length", "1")
            requete.send_header("Transfer-Encoding", "chunked")
            requete.end_headers()
            bloc = b"x" * 65536
            try:
                for _ in range(50):
                    requete.wfile.write(b"10000\r\n" + bloc + b"\r\n")
                requete.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass

        sortie = self.tmp / "sortie"
        with mediatheque(mentir) as (client, *_r):
            with self.assertRaises(ContentFactoryError):
                client.telecharger("/t/a.mp4", sortie, taille_max=1000)
        self.assertLessEqual(sortie.stat().st_size if sortie.exists() else 0, 1)

    def delai_tenu(self, client):
        client.delai_s = 0.5
        debut = time.monotonic()
        with self.assertRaisesRegex(ContentFactoryError, "délai de téléchargement dépassé"):
            client.telecharger("/t/a.mp4", self.tmp / "sortie")
        self.assertLess(time.monotonic() - debut, 3)

    def test_delai_total_pendant_les_en_tetes(self):
        def goutte(requete, corps):
            try:
                requete.wfile.write(b"HTTP/1.1 200 OK\r\nX-Lent: ")
                for _ in range(60):
                    requete.wfile.write(b"x")
                    time.sleep(0.1)
            except OSError:
                pass
            requete.close_connection = True

        with mediatheque(goutte) as (client, *_r):
            self.delai_tenu(client)

    def test_delai_global_sur_la_liste(self):
        def lente(requete, corps):
            time.sleep(0.4)  # chaque réponse tient dans le délai, pas leur somme
            mcp({CLE_ALICE: [fichier("m-alice", "http://127.0.0.1/a.mp4")]})(requete, corps)

        with serveur(lente) as (adresse, _):
            client = Postmill(adresse, CLE_ALICE, medias=adresse, delai_s=0.6)
            debut = time.monotonic()
            with self.assertRaisesRegex(ContentFactoryError, "délai de la liste"):
                client.lister_videos()
            self.assertLess(time.monotonic() - debut, 3)

    def test_delai_de_la_liste_compte_la_resolution_du_nom(self):
        def resolution_lente(*arguments, **options):
            time.sleep(5)
            raise OSError("trop tard")

        client = Postmill("https://postmill.invalid", CLE_ALICE, medias="https://medias.invalid", delai_s=0.5)
        debut = time.monotonic()
        with mock.patch("content_factory.postmill.socket.getaddrinfo", resolution_lente):
            with self.assertRaisesRegex(ContentFactoryError, "délai de la liste"):
                client.lister_videos()
        self.assertLess(time.monotonic() - debut, 3)

    @contextmanager
    def disque(self, *libres_mo):
        """Espace libre annoncé à chaque contrôle, le dernier répété ; marge réglée à 100 Mio."""
        valeurs = list(libres_mo)

        def usage(chemin):
            libre = valeurs.pop(0) if len(valeurs) > 1 else valeurs[0]
            return shutil._ntuple_diskusage(20 << 30, 0, int(libre * (1 << 20)))

        with mock.patch("shutil.disk_usage", usage), mock.patch.dict(os.environ, {"CF_IMPORT_MARGE_MO": "100"}):
            yield

    def test_refuse_sans_la_marge_avant_tout_appel(self):
        with mediatheque() as (client, _, demandes, appels, _b), self.disque(99):
            self.refuse("place insuffisante.*99 Mio libres.*100 Mio demandés", client)
            self.assertEqual(([], []), (demandes, appels))

    def test_refuse_quand_le_fichier_annonce_entame_la_marge(self):
        with mediatheque() as (client, _, demandes, *_r), self.disque(100.001):
            self.refuse("place insuffisante.*marge de 100 Mio", client)  # la vidéo n'entre pas dans le reste
            self.assertEqual(1, len(demandes))

    def test_place_reverifiee_pendant_le_telechargement(self):
        with mediatheque() as (client, *_r), self.disque(500, 500, 50):
            self.refuse("place insuffisante.*50 Mio libres", client)

    def test_import_local_refuse_sans_la_marge_et_videos_gardees(self):
        self.alice.importer(self.production, "rush.mp4")
        avant = self.restes()
        (self.tmp / "depot" / "gros.mp4").write_bytes(VIDEO)
        for libres in ((99,), (500, 50)):
            with self.disque(*libres), self.assertRaisesRegex(ContentFactoryError, "place insuffisante"):
                self.alice.importer(self.production, "gros.mp4")
            self.assertEqual(self.restes(), avant)

    def test_copie_locale_d_un_processus_tue_effacee_au_demarrage(self):
        self.alice.importer(self.production, "rush.mp4")
        garde = self.restes()
        dossier = next((self.tmp / "racine").glob("ws_*/prod_*/originaux"))
        noms = []

        def copier(flux, destination):
            noms.extend(p.name for p in dossier.glob(".tmp-*"))
            raise KeyboardInterrupt

        (self.tmp / "depot" / "autre.mp4").write_bytes(VIDEO)
        with mock.patch("shutil.copyfileobj", copier), self.assertRaises(KeyboardInterrupt):
            self.alice.importer(self.production, "autre.mp4")
        self.assertEqual(self.restes(), garde)  # interrompu : rien de partiel
        (dossier / noms[0]).write_bytes(b"partiel")  # processus tué : le nettoyage n'a pas couru
        self.atelier(humain("alice"))
        self.assertEqual(self.restes(), garde)

    def test_le_demarrage_garde_une_copie_locale_en_cours(self):
        (self.tmp / "depot" / "autre.mp4").write_bytes(VIDEO)
        dossier = None
        vraie = shutil.copyfileobj

        def copier(flux, destination):
            nonlocal dossier
            dossier = next((self.tmp / "racine").glob("ws_*/prod_*/originaux"))
            self.atelier(humain("alice"))  # démarrage pendant la copie
            self.assertEqual(len(list(dossier.glob(".tmp-*"))), 1)
            vraie(flux, destination)

        with mock.patch("shutil.copyfileobj", copier):
            self.alice.importer(self.production, "autre.mp4")
        self.assertEqual(len(self.restes()), 1)

    def test_demarrage_entre_l_ouverture_de_la_copie_et_son_verrou(self):
        vrai, lances = fcntl.flock, []

        def verrouiller(fichier, operation):
            if ".tmp-" in str(getattr(fichier, "name", "")) and operation == fcntl.LOCK_EX and not lances:
                lances.append(True)
                self.atelier(humain("alice"))  # démarrage à cet instant précis
            vrai(fichier, operation)

        with mock.patch("fcntl.flock", verrouiller):
            self.alice.importer(self.production, "rush.mp4")
        self.assertEqual((lances, len(self.restes())), ([True], 1))

    def test_reimport_sous_la_marge(self):
        premier = self.alice.importer(self.production, "rush.mp4")
        with self.disque(99):
            self.assertEqual(self.alice.importer(self.production, "rush.mp4"), premier)
        self.assertEqual(len(self.restes()), 1)

    def test_deux_imports_simultanes_dont_un_seul_tient(self):
        for nom in ("un.mp4", "deux.mp4"):
            (self.tmp / "depot" / nom).write_bytes(nom.encode().ljust(4 << 20, b"."))
        originaux = self.tmp / "racine"

        def usage(chemin):
            pris = sum(p.stat().st_size for p in originaux.glob("ws_*/prod_*/originaux/*"))
            return shutil._ntuple_diskusage(20 << 30, 0, (105 << 20) - pris)

        rendez_vous = threading.Barrier(2)

        def copier(flux, destination):
            destination.write(flux.read(2 << 20))
            try:  # les deux copies à moitié écrites en même temps, si rien ne les retient
                rendez_vous.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            destination.write(flux.read())

        issues = []

        def importer(nom):
            atelier = self.atelier(humain("alice"))
            try:
                atelier.importer(self.production, nom)
                issues.append("importé")
            except ContentFactoryError as erreur:
                issues.append(str(erreur).split(" sur ")[0])

        with mock.patch("shutil.disk_usage", usage), mock.patch("shutil.copyfileobj", copier), \
                mock.patch.dict(os.environ, {"CF_IMPORT_MARGE_MO": "100"}):
            fils = [threading.Thread(target=importer, args=(nom,)) for nom in ("un.mp4", "deux.mp4")]
            for fil in fils:
                fil.start()
            for fil in fils:
                fil.join(30)
        self.assertEqual(sorted(issues), ["importé", "place insuffisante"])
        self.assertEqual(len(self.restes()), 1)

    def test_import_en_cours_refus_apres_une_attente_bornee(self):
        chemin = self.tmp / "racine" / "verrou-imports"
        with mediatheque() as (client, *_r):
            appels = (lambda a: a.importer(self.production, "rush.mp4"),
                      lambda a: a.importer_depuis_postmill(self.production, "m-alice", client))
            for appeler in appels:
                issues = []

                def lancer():
                    atelier = self.atelier(humain("alice"))
                    try:
                        issues.append(appeler(atelier))
                    except ContentFactoryError as erreur:
                        issues.append(str(erreur))

                with chemin.open("a") as verrou, \
                        mock.patch("content_factory.atelier.ATTENTE_IMPORT_S", 0.3, create=True):
                    fcntl.flock(verrou, fcntl.LOCK_EX)  # un autre import copie
                    fil = threading.Thread(target=lancer, daemon=True)
                    fil.start()
                    fil.join(5)
                    en_attente = fil.is_alive()
                    fcntl.flock(verrou, fcntl.LOCK_UN)
                    fil.join(30)
                self.assertFalse(en_attente, "l'import attend sans borne")
                self.assertEqual(issues, ["un autre import est en cours, réessaie dans quelques minutes"])
                self.assertEqual(self.restes(), [])

    def test_postmill_derriere_un_rendu_refus_borne_puis_un_seul_import(self):
        with mediatheque() as (client, _, demandes, appels, _b), \
                mock.patch("content_factory.atelier.ATTENTE_IMPORT_S", 0.3):
            issues = []

            def lancer():
                try:
                    self.atelier(humain("alice")).importer_depuis_postmill(self.production, "m-alice", client)
                except ContentFactoryError as erreur:
                    issues.append(str(erreur))

            with (self.tmp / "racine" / "verrou-lourd").open("a") as verrou:
                fcntl.flock(verrou, fcntl.LOCK_EX)  # un rendu ou une transcription
                fil = threading.Thread(target=lancer, daemon=True)
                fil.start()
                fil.join(10)
                en_attente = fil.is_alive()
                fcntl.flock(verrou, fcntl.LOCK_UN)
                fil.join(30)
            self.assertFalse(en_attente, "l'import attend sans borne")
            self.assertEqual(len(issues), 1)
            self.assertRegex(issues[0], "occupé.*réessaie")
            self.assertEqual((self.restes(), demandes, appels), ([], [], []))  # aucun appel, rien de commencé
            premier = self.alice.importer_depuis_postmill(self.production, "m-alice", client)
        self.assertEqual(self.restes(), [premier["sha256"] + ".mp4"])

    def test_second_import_refuse_sans_toucher_au_premier(self):
        commence, finir = threading.Event(), threading.Event()

        def lent(requete, corps):
            envoyer(requete, 200, VIDEO[:10], Content_Length=str(len(VIDEO)))
            commence.set()
            finir.wait(30)
            requete.wfile.write(VIDEO[10:])

        with mediatheque(lent) as (client, _, demandes, *_r), \
                mock.patch("content_factory.atelier.ATTENTE_IMPORT_S", 0.3):
            issues = []

            def premier():
                atelier = self.atelier(humain("alice"))
                issues.append(atelier.importer_depuis_postmill(self.production, "m-alice", client))

            fil = threading.Thread(target=premier, daemon=True)
            fil.start()
            self.assertTrue(commence.wait(30))
            with self.assertRaisesRegex(ContentFactoryError, "occupé.*réessaie"):
                self.alice.importer_depuis_postmill(self.production, "m-alice", client)
            finir.set()
            fil.join(30)
            self.assertEqual(len(demandes), 1)
        self.assertEqual(self.restes(), [issues[0]["sha256"] + ".mp4"])
        self.assertEqual(len(self.alice._assets(self.production)), 1)

    def test_marge_par_defaut_et_reglage_illisible(self):
        with mock.patch("shutil.disk_usage", lambda c: shutil._ntuple_diskusage(20 << 30, 0, 2000 << 20)), \
                mock.patch.dict(os.environ, {"CF_IMPORT_MARGE_MO": ""}):
            with self.assertRaisesRegex(ContentFactoryError, "2048 Mio"):
                self.alice.importer(self.production, "rush.mp4")
        with mock.patch.dict(os.environ, {"CF_IMPORT_MARGE_MO": "beaucoup"}):
            with self.assertRaisesRegex(InvalidRequest, "CF_IMPORT_MARGE_MO"):
                self.alice.importer(self.production, "rush.mp4")
        self.assertEqual(self.restes(), [])

    def test_delai_total_pendant_la_poignee_de_main_tls(self):
        with socket.create_server(("127.0.0.1", 0)) as ecoute:
            def goutte():
                prise, _ = ecoute.accept()
                with prise:
                    try:
                        prise.sendall(b"\x16\x03\x03\x40\x00")
                        for _ in range(60):
                            prise.sendall(b"x")
                            time.sleep(0.1)
                    except OSError:
                        pass

            fil = threading.Thread(target=goutte, daemon=True)
            fil.start()
            self.delai_tenu(Postmill(medias=f"https://127.0.0.1:{ecoute.getsockname()[1]}"))
            fil.join(10)

    def test_liste_sans_reglage_sans_appel_reseau(self):
        with mediatheque() as (client, _, demandes, appels, _b):
            client._medias = ""
            with self.assertRaisesRegex(InvalidRequest, "import depuis Postmill non activé"):
                self.alice.lister_medias_postmill(client)
            self.assertEqual(([], []), (demandes, appels))

    def test_reste_d_un_processus_tue_efface_au_demarrage(self):
        vus = []

        def observer(requete, corps):
            # Un autre atelier démarre pendant le téléchargement : le verrou protège la copie.
            self.atelier_du_fil().fermer()
            vus.extend((self.tmp / "racine").glob("ws_*/prod_*/originaux/.tmp-*"))
            envoyer(requete, 200, VIDEO)

        with mediatheque(observer) as (client, *_r):
            self.alice.importer_depuis_postmill(self.production, "m-alice", client)
        [provisoire] = vus
        provisoire.write_bytes(b"reste d'un processus tue")
        self.atelier_du_fil().fermer()
        self.assertFalse(provisoire.exists())

    def test_montage_existant_refuse_avant_tout_appel(self):
        self.alice.importer(self.production, "rush.mp4")
        self.alice.monter(self.production)
        with mediatheque() as (client, _, demandes, appels, _b):
            with self.assertRaisesRegex(InvalidRequest, "montage existe déjà"):
                self.alice.importer_depuis_postmill(self.production, "m-alice", client)
            self.assertEqual(([], []), (demandes, appels))

    def test_droit_d_importer_reverifie_apres_le_telechargement(self):
        (self.tmp / "depot" / "meme.mp4").write_bytes(VIDEO)
        self.alice.importer(self.production, "meme.mp4")  # déjà connu : aucune commande à l'enregistrement
        agent = self.agent()

        def retirer(requete, corps):
            humaine = self.atelier_du_fil()
            delegation = humaine.bus.state.get("Delegation", agent.principal.delegation_id)
            with humaine.bus.base.transaction():
                humaine.bus.state.put("Delegation", {**delegation, "permissions": ["edit.version.commit"]})
            humaine.fermer()
            envoyer(requete, 200, VIDEO)

        with mediatheque(retirer) as (client, *_r):
            with self.assertRaises(ContentFactoryError):
                agent.importer_depuis_postmill(self.production, "m-alice", client)

    def test_media_d_une_autre_personne(self):
        with mediatheque() as (client, _, demandes, *_r):
            self.refuse("média introuvable", client, "m-bob", InvalidRequest)
            self.assertEqual([], demandes)

    def test_reglage_absent(self):
        client = Postmill("https://postmill.invalid", CLE_ALICE)
        self.refuse("import depuis Postmill non activé", client, erreur=InvalidRequest)
        self.refuse("non activé.*https obligatoire", Postmill("https://postmill.invalid", CLE_ALICE,
                    medias="http://medias.invalid"), erreur=InvalidRequest)
        self.alice.importer(self.production, "rush.mp4")

    def test_extension_refusee(self):
        with mediatheque(adresse=lambda base: base + "/t/a.png") as (client, _, demandes, *_r):
            self.refuse("extension non prise en charge", client, erreur=InvalidRequest)
            self.assertEqual([], demandes)

    def test_sans_le_droit_d_importer_rien_n_est_appele(self):
        delegation = self.alice.deleguer("lecteur", expire_le="2099-01-01T00:00:00Z",
                                         permissions=("edit.version.commit",))
        agent = self.atelier(AgentPrincipal("lecteur", scopes=("edit.version.commit",),
                                            delegation_id=delegation))
        with mediatheque() as (client, _, demandes, appels, _b):
            with self.assertRaises(ContentFactoryError):
                agent.lister_medias_postmill(client)
            with self.assertRaises(ContentFactoryError):
                agent.importer_depuis_postmill(self.production, "m-alice", client)
            self.assertEqual(([], []), (demandes, appels))

    def test_delegation_revoquee_pendant_le_telechargement(self):
        agent = self.agent()

        def revoquer(requete, corps):
            humaine = self.atelier_du_fil()
            humaine.revoquer(agent.principal.delegation_id)
            humaine.fermer()
            envoyer(requete, 200, VIDEO)

        with mediatheque(revoquer) as (client, *_r):
            with self.assertRaises(PermissionDenied):
                agent.importer_depuis_postmill(self.production, "m-alice", client)
        self.assertEqual([], self.restes())

    def atelier_du_fil(self):
        return ouvrir(self.tmp, humain("alice"))

    def test_attend_le_verrou_des_travaux_lourds(self):
        with mediatheque() as (client, _, demandes, *_r):
            def importer():
                atelier = self.atelier_du_fil()
                try:
                    atelier.importer_depuis_postmill(self.production, "m-alice", client)
                finally:
                    atelier.fermer()

            fil = threading.Thread(target=importer)
            with self.alice._verrou_lourd():
                fil.start()
                fil.join(1)
                self.assertTrue(fil.is_alive())
                self.assertEqual([], demandes)
            fil.join(20)
            self.assertEqual(1, len(demandes))


@unittest.skipIf(stdio_essai.Client is None, "extra « mcp » non installé")
class OutilsStdio(Cas):
    delegation = stdio_essai.ServeurMcp.delegation
    session = stdio_essai.ServeurMcp.session

    def test_lister_puis_importer(self):
        with mediatheque() as (client, medias, demandes, _a, _b):
            async def scenario(appeler, mcp_client):
                _, production = await appeler("creer_production", titre="x")
                erreur, liste = await appeler("lister_medias_postmill")
                self.assertFalse(erreur, liste)
                self.assertEqual("m-alice", liste["medias"][0]["media_id"])
                erreur, importe = await appeler("importer_depuis_postmill", media_id="m-alice", **production)
                self.assertFalse(erreur, importe)
                self.assertIn("media_asset_id", importe)

            self.session(scenario, env={"POSTMILL_URL": client._url, "POSTMILL_API_KEY": CLE_ALICE,
                                        "CF_POSTMILL_MEDIAS": medias})
            self.assertEqual(1, len(demandes))

    def test_reglage_absent_le_serveur_demarre(self):
        async def scenario(appeler, client):
            _, production = await appeler("creer_production", titre="x")
            erreur, texte = await appeler("importer_depuis_postmill", media_id="m", **production)
            self.assertTrue(erreur)
            self.assertIn("import depuis Postmill non activé", texte)
            erreur, importe = await appeler("importer", chemin="rush.mp4", **production)
            self.assertFalse(erreur, importe)

        self.session(scenario)


@unittest.skipIf(stdio_essai.Client is None, "extra « mcp » non installé")
class CloisonnementHttp(Cas):
    _base = http_essai.ServeurHttp
    entree, ecrire_acces = _base.entree, _base.ecrire_acces
    demarrer, arreter, http = _base.demarrer, _base.arreter, _base.http
    client, patienter = _base.client, _base.patienter

    def setUp(self):
        super().setUp()
        (self.tmp / "depot-bob").mkdir()
        ws_bob = creer_espace(self.tmp / "racine", "Bob", "bob")
        bob = ouvrir(self.tmp, humain("bob"), workspace_id=ws_bob)
        self.acces = [
            self.entree("alice", http_essai.ALICE, self.ws, "depot",
                        self.alice.deleguer("agent-a", expire_le=FUTUR), "agent-a"),
            self.entree("bob", http_essai.BOB, ws_bob, "depot-bob",
                        bob.deleguer("agent-b", expire_le=FUTUR), "agent-b")]
        bob.fermer()
        self.processus = None
        self.addCleanup(self.arreter)

    def test_chaque_personne_n_importe_que_ses_medias(self):
        for acces, cle in zip(self.acces[:2], (CLE_ALICE, CLE_BOB)):
            (self.tmp / f"{acces['nom']}.cle").write_text(cle)
            acces["postmill_cle_fichier"] = str(self.tmp / f"{acces['nom']}.cle")
        with mediatheque() as (postmill, medias, demandes, _a, _b):
            self.demarrer(POSTMILL_URL=postmill._url, CF_POSTMILL_MEDIAS=medias)

            async def scenario(appeler, client):
                production = (await self.patienter(appeler, "creer_production", titre="x"))["production_id"]
                erreur, texte = await appeler("importer_depuis_postmill", production_id=production,
                                              media_id="m-alice" if self.qui == http_essai.BOB else "m-bob")
                self.assertTrue(erreur)
                self.assertIn("média introuvable", texte)
                await self.patienter(appeler, "importer_depuis_postmill", production_id=production,
                                     media_id="m-bob" if self.qui == http_essai.BOB else "m-alice")

            for self.qui in (http_essai.ALICE, http_essai.BOB):
                self.client(self.qui, scenario)
            self.assertEqual(["/tenant/a.mp4", "/tenant/b.mp4"], [d[1] for d in demandes])


if __name__ == "__main__":
    unittest.main()
