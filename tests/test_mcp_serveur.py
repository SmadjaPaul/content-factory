"""Serveur MCP (PRD-213), avec le vrai client du SDK et le serveur en sous-processus."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

try:
    import anyio
    from mcp import Client, StdioServerParameters
    from content_factory import mcp_serveur
    from content_factory.mcp_serveur import _sans_chemin
except ImportError:
    Client = None

from content_factory import correction, voix
from content_factory.errors import ConflictError, ContentFactoryError, InvalidRequest
from content_factory.identity import HumanPrincipal
from tests.test_atelier import FUTUR, TEXTES, Cas, creer_espace, ouvrir
from tests.test_voix_montage import deposer_voix

DEPOT_CODE = Path(__file__).resolve().parents[1]
OUTILS = {"creer_production", "lister_productions", "importer", "monter", "lire_montage", "corriger",
          "revenir_a", "previsualiser", "lister_versions", "exporter", "demander_approbation",
          "preparer_publication", "publier", "etat_publication", "deposer_dans_postmill",
          "creer_voix_off", "poser_voix_off", "lister_medias_postmill", "importer_depuis_postmill"}


@unittest.skipIf(Client is None, "extra « mcp » non installé")
class ServeurMcp(Cas):
    def delegation(self, expire_le=FUTUR, **options):
        return self.alice.deleguer("agent-mcp", expire_le=expire_le, **options)

    def session(self, scenario, delegation=None, *, workspace=None, env=None, attente=None, agent="agent-mcp",
                options=()):
        """Lance le serveur et joue ``scenario(appeler, client)`` ; ``appeler`` rend (erreur, résultat)."""
        arguments = ["-m", "tests.serveur_mcp_factice", "--racine", str(self.tmp / "racine"),
                     "--depot", str(self.tmp / "depot"), "--workspace", workspace or self.ws,
                     "--agent", agent, "--delegation", delegation or self.delegation()]
        arguments += options
        if attente is not None:
            arguments += ["--attente", str(attente)]
        parametres = StdioServerParameters(command=sys.executable, args=arguments, cwd=str(DEPOT_CODE),
                                           env={**(env or {}), "PYTHONPATH": str(DEPOT_CODE)})

        async def jouer():
            with anyio.fail_after(60):
                async with Client(parametres) as client:
                    async def appeler(nom, **arguments):
                        reponse = await client.call_tool(nom, arguments)
                        texte = reponse.content[0].text
                        return reponse.is_error, texte if reponse.is_error else json.loads(texte)

                    await scenario(appeler, client)

        anyio.run(jouer)

    async def ok(self, appeler, nom, **arguments):
        erreur, resultat = await appeler(nom, **arguments)
        self.assertFalse(erreur, resultat)
        return resultat

    async def refus(self, appeler, attendu, nom, **arguments):
        erreur, texte = await appeler(nom, **arguments)
        self.assertTrue(erreur, f"{nom} aurait dû être refusé : {texte}")
        self.assertIn(attendu, texte)
        for fuite in (str(self.tmp), "Traceback", "/var/", "/private/"):
            self.assertNotIn(fuite, texte)
        return texte

    async def monte(self, appeler):
        production = (await self.ok(appeler, "creer_production", titre="Démo"))["production_id"]
        await self.ok(appeler, "importer", production_id=production, chemin="rush.mp4")
        await self.ok(appeler, "monter", production_id=production)
        return production

    def test_parcours_complet(self):
        async def scenario(appeler, client):
            production = await self.monte(appeler)
            liste = await self.ok(appeler, "lister_productions")
            self.assertEqual([p["production_id"] for p in liste["productions"]], [production])
            montage = await self.ok(appeler, "lire_montage", production_id=production)
            self.assertEqual(len(montage["mots"]), len(TEXTES))
            essai = await self.ok(appeler, "corriger", production_id=production, version_attendue=1,
                                  message="retire le bonjour", simuler=True,
                                  operations=[{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}])
            self.assertEqual((essai["simulation"], essai["version"]), (True, 1))
            corrige = await self.ok(appeler, "corriger", production_id=production, version_attendue=1,
                                    message="retire le bonjour",
                                    operations=[{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}])
            self.assertEqual(corrige["version"], 2)
            await self.refus(appeler, "version courante 2", "corriger", production_id=production,
                             version_attendue=1, message="encore",
                             operations=[{"op": "activer_sous_titres", "actif": False}])
            retour = await self.ok(appeler, "revenir_a", production_id=production, version=1, version_attendue=2)
            self.assertEqual(retour["version"], 3)
            apercu = await self.ok(appeler, "previsualiser", production_id=production)
            export = await self.ok(appeler, "exporter", production_id=production, ratio="9:16")
            self.assertEqual((apercu["version"], export["ratio"]), (3, "9:16"))
            self.assertNotIn("chemin", export)
            self.assertTrue((self.tmp / "racine" / export["fichier"]).is_file())
            versions = await self.ok(appeler, "lister_versions", production_id=production)
            self.assertEqual([v["version"] for v in versions["versions"]], [1, 2, 3])
            self.assertEqual(versions["versions"][1]["message"], "retire le bonjour")
            publication = await self.ok(appeler, "preparer_publication", production_id=production,
                                        version=3, integration_id="yt-1", texte="Démo")
            identifiant = publication["publication_id"]
            file = await self.ok(appeler, "publier", publication_id=identifiant)
            self.assertEqual((file["etat"], file["message"]), ("queued", "en attente du livreur"))
            await self.refus(appeler, "déjà en état", "publier", publication_id=identifiant)
            etat = await self.ok(appeler, "etat_publication", publication_id=identifiant)
            self.assertEqual(etat["etat"], "queued")
            revue = await self.ok(appeler, "demander_approbation", production_id=production)
            self.assertEqual(revue["etape"], "review")

        self.session(scenario)

    def test_les_cles_postiz_sont_retirees(self):
        cles = {"POSTIZ_URL": "https://postiz.invalid/public/v1", "POSTIZ_HTTP_HOST": "postiz",
                "POSTIZ_API_KEY": "secret", f"POSTIZ_API_KEY_{self.ws}": "secret"}

        async def scenario(appeler, client):
            production = await self.monte(appeler)
            publication = await self.ok(appeler, "preparer_publication", production_id=production,
                                        version=1, integration_id="yt-1", texte="Démo")
            resultat = await self.ok(appeler, "publier", publication_id=publication["publication_id"])
            self.assertEqual(resultat["message"], "en attente du livreur")

        self.session(scenario, env=cles)
        vues = [ligne for ligne in (self.tmp / "appels.txt").read_text().split("\n") if ligne.startswith("postiz=")]
        self.assertEqual(vues, ["postiz="])

    def test_la_cle_postmill_est_retiree_au_demarrage(self):
        arguments = ["--racine", str(self.tmp / "racine"), "--depot", str(self.tmp / "depot"),
                     "--workspace", self.ws, "--agent", "agent-mcp", "--delegation", "inutilisee"]
        herite = []

        def a_la_place_du_service(*_):  # un sous-processus lancé pendant le service
            herite.append(subprocess.run(
                [sys.executable, "-c", "import os; print('POSTMILL_API_KEY' in os.environ)"],
                capture_output=True, text=True, check=True).stdout.strip())

        with mock.patch.dict("os.environ", {"POSTMILL_API_KEY": "cle-de-test"}), \
                mock.patch.object(mcp_serveur.anyio, "run", a_la_place_du_service):
            mcp_serveur.main(arguments, moteur=object())
        self.assertEqual(herite, ["False"])

    def tue(self, etape, nom, arguments, production=None):
        """Un serveur tué (SIGKILL) pendant ``etape`` : l'appel n'aboutit pas."""

        async def scenario(appeler, client):
            with self.assertRaises(Exception):
                await appeler(nom, **arguments)

        self.session(scenario, env={"CF_TEST_TUER": etape})

    def test_processus_tue_puis_relance(self):
        production = self.alice.creer_production("Démo")["production_id"]
        self.alice.importer(production, "rush.mp4")
        monter = {"production_id": production}
        exporter = {"production_id": production, "ratio": "16:9"}

        self.tue("transcrire", "monter", monter)
        self.assertEqual(self.alice.bus.state.all("EditVersion"), [])
        self.session(lambda appeler, client: self.ok(appeler, "monter", **monter))
        self.tue("rendre", "exporter", exporter)

        async def reprise(appeler, client):
            export = await self.ok(appeler, "exporter", **exporter)
            self.assertEqual((export["version"], export["reutilise"]), (1, False))
            self.assertEqual(export["mesures"]["duree_ms"], "inconnue")  # « MP4 16:9 » n'est pas une vidéo
            self.assertEqual((self.tmp / "racine" / export["fichier"]).read_bytes(), b"MP4 16:9")

        self.session(reprise)
        etats = sorted(t["state"] for t in self.alice.bus.state.all("Task"))
        self.assertEqual(etats, ["failed", "succeeded"])
        self.assertEqual(len(self.alice.bus.state.all("EditVersion")), 1)
        self.assertEqual(list((self.tmp / "racine").rglob(".tmp-*")), [])

    def test_travail_fini_mais_resultat_perdu(self):
        """Client parti avant d'avoir lu : un autre processus retrouve le résultat, sans rien refaire."""
        production = self.alice.creer_production("Démo")["production_id"]
        self.alice.importer(production, "rush.mp4")
        appels = [("monter", {"production_id": production}),
                  ("preparer_publication", {"production_id": production, "version": 1,
                                            "integration_id": "yt-1", "texte": "Démo"}),
                  ("exporter", {"production_id": production, "ratio": "16:9"})]
        for nom, arguments in appels:
            with self.subTest(nom):
                async def abandon(appeler, client):
                    self.assertEqual((await self.ok(appeler, nom, **arguments))["etat"], "en_cours")
                    await anyio.sleep(1.5)  # le travail finit, personne ne le relit

                self.session(abandon, attente=0, env={"CF_TEST_LENTEUR": "0.3"})
        transcriptions, rendus = self.appels("transcrire"), self.appels("rendre")
        publications = self.alice.bus.state.all("Publication")
        resultats = {}

        async def retrouver(appeler, client):
            for nom, arguments in appels:
                resultats[nom] = await self.ok(appeler, nom, **arguments)

        self.session(retrouver)
        self.assertEqual((self.appels("transcrire"), self.appels("rendre")), (transcriptions, rendus))
        self.assertEqual(resultats["monter"]["version"], 1)
        self.assertEqual([p["id"] for p in publications], [resultats["preparer_publication"]["publication_id"]])
        self.assertEqual(len(self.alice.bus.state.all("Publication")), 1)
        self.assertEqual(len(self.alice.bus.state.all("EditVersion")), 1)
        self.assertTrue(resultats["exporter"]["reutilise"])

    def test_approbation_obligatoire_et_impossible(self):
        resultat = self.alice.bus.execute(self.alice._enveloppe(
            "workspace.settings", {"approbation_publication": "obligatoire"}), principal=self.alice.principal)
        self.assertEqual(resultat.status, "ok", resultat.error)

        async def scenario(appeler, client):
            production = await self.monte(appeler)
            publication = await self.ok(appeler, "preparer_publication", production_id=production,
                                        version=1, integration_id="yt-1", texte="Démo")
            await self.refus(appeler, "décision humaine", "publier", publication_id=publication["publication_id"])
            await self.ok(appeler, "demander_approbation", production_id=production)
            for nom in ("approuver", "deleguer", "revoquer", "regler_espace", "livrer_publications"):
                await self.refus(appeler, "outil inconnu", nom, production_id=production, version=1)
            versions = await self.ok(appeler, "lister_versions", production_id=production)
            self.assertFalse(versions["versions"][0]["approuvee"])

        self.session(scenario)
        self.assertEqual(self.alice.bus.state.all("Approval"), [])

    def test_poser_voix_off(self):
        fichier = deposer_voix(self.tmp / "racine", self.ws)

        async def scenario(appeler, client):
            production = await self.monte(appeler)
            pose = await self.ok(appeler, "poser_voix_off", production_id=production, fichier=fichier,
                                 version_attendue=1, debut_ms=600)
            self.assertEqual(pose["version"], 2)
            self.assertIn("CC BY 4.0", pose["attribution"])
            montage = await self.ok(appeler, "lire_montage", production_id=production)
            self.assertEqual((montage["voix_off"]["debut_ms"], montage["voix_off"]["volume_origine_db"]), (600, -12))
            await self.refus(appeler, "voix off inconnue", "poser_voix_off", production_id=production,
                             fichier=f"ws_{'0' * 32}/voix/{fichier.rsplit('/', 1)[1]}", version_attendue=2)

        self.session(scenario)

    def test_monter_sans_parole(self):
        async def scenario(appeler, client):
            production = (await self.ok(appeler, "creer_production", titre="Muette"))["production_id"]
            await self.ok(appeler, "importer", production_id=production, chemin="rush.mp4")
            monte = await self.ok(appeler, "monter", production_id=production, sans_parole=True)
            self.assertEqual(monte["version"], 1)
            self.assertTrue((await self.ok(appeler, "lire_montage", production_id=production))["sans_parole"])
            await self.refus(appeler, "aucun mot à corriger", "corriger", production_id=production,
                             message="coupe", version_attendue=1,
                             operations=[{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}])

        self.session(scenario)

    def test_file_de_voix_off_bornee(self):
        serveur = mcp_serveur.Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws),
                                      attente_s=0.1)

        async def progres(*_, **__):
            pass

        async def demander(texte):
            return await serveur.appeler("creer_voix_off", {"texte": texte}, progres)

        async def jouer():
            for texte in ("un", "deux", "trois"):
                self.assertEqual((await demander(texte))["etat"], "en_cours")
            with self.assertRaisesRegex(InvalidRequest, "3 voix off déjà en cours"):
                await demander("quatre")
            self.assertEqual((await demander("un"))["etat"], "en_cours")  # un rappel n'est pas une demande de plus

        # Le vrai verrou des travaux lourds, tenu ici, garde les trois demandes en attente.
        with mock.patch.object(voix, "modeles", return_value=[]), \
                mock.patch.object(voix, "synthetiser", return_value="arrêt du test"):
            with self.alice._verrou_lourd():
                anyio.run(jouer)
            for travail in serveur.travaux.values():
                travail.exception(timeout=30)

    def test_file_d_imports_bornee(self):
        serveur = mcp_serveur.Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws),
                                      attente_s=0.1)
        serveur.postmill = mock.Mock()
        serveur.postmill.localiser.return_value = "/a.mp4"
        serveur.postmill.telecharger.side_effect = ContentFactoryError("arrêt du test")
        production = self.alice.creer_production("x")["production_id"]

        async def progres(*_, **__):
            pass

        async def demander(media):
            return await serveur.appeler("importer_depuis_postmill",
                                         {"production_id": production, "media_id": media}, progres)

        async def jouer():
            for media in ("un", "deux", "trois"):
                self.assertEqual((await demander(media))["etat"], "en_cours")
            for nom, arguments in (("importer_depuis_postmill", {"media_id": "quatre"}),
                                   ("importer", {"chemin": "rush.mp4"})):
                with self.assertRaisesRegex(InvalidRequest, "3 imports déjà en cours"):
                    await serveur.appeler(nom, {"production_id": production, **arguments}, progres)
            self.assertEqual((await demander("un"))["etat"], "en_cours")  # un rappel n'est pas une demande de plus

        # Le vrai verrou des travaux lourds, tenu ici, garde les trois imports en attente.
        with self.alice._verrou_lourd():
            anyio.run(jouer)
        for travail in serveur.travaux.values():
            travail.exception(timeout=30)

    def test_voix_posee_jamais_relue_puis_revenir_a_est_un_conflit(self):
        serveur = mcp_serveur.Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws),
                                      attente_s=0)
        production = self.alice.creer_production("x")["production_id"]
        self.alice.importer(production, "rush.mp4")
        self.alice.monter(production)
        fichier = deposer_voix(self.tmp / "racine", self.ws)
        arguments = {"production_id": production, "fichier": fichier, "version_attendue": 1}

        async def progres(*_, **__):
            pass

        async def demander():
            return await serveur.appeler("poser_voix_off", dict(arguments), progres)

        self.assertEqual(anyio.run(demander)["etat"], "en_cours")
        for travail in serveur.travaux.values():
            travail.result(timeout=30)  # fini, jamais relu
        self.alice.revenir_a(production, 1)
        serveur.attente_s = 30
        with self.assertRaisesRegex(ConflictError, "version attendue 1"):
            anyio.run(demander)

    def relire_apres(self, nom, arguments, changer):
        """Lance ``nom``, le laisse finir sans le relire, ``changer`` le montage, puis rappelle."""
        serveur = mcp_serveur.Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws),
                                      attente_s=0)

        async def progres(*_, **__):
            pass

        async def demander():
            return await serveur.appeler(nom, dict(arguments), progres)

        parti, executer = threading.Event(), mcp_serveur._executer

        def retenu(*args):
            parti.wait(30)  # sans cela, un travail rapide finirait avant la réponse « en_cours »
            return executer(*args)

        with mock.patch.object(mcp_serveur, "_executer", retenu):
            self.assertEqual(anyio.run(demander)["etat"], "en_cours")
            parti.set()
            next(iter(serveur.travaux.values())).result(timeout=30)
            changer()
            serveur.attente_s = 30  # la version figée reste en mémoire pendant deux fois ce délai
            return anyio.run(demander)

    def monte_en_direct(self):
        production = self.alice.creer_production("x")["production_id"]
        self.alice.importer(production, "rush.mp4")
        self.alice.monter(production)
        return production

    def test_export_jamais_relu_ne_masque_pas_une_nouvelle_version(self):
        production = self.monte_en_direct()
        resultat = self.relire_apres(
            "exporter", {"production_id": production, "ratio": "16:9"},
            lambda: self.alice.corriger(production, [{"op": "activer_sous_titres", "actif": False}], "m", 1))
        self.assertEqual(resultat["version"], 2)

    def test_voix_posee_jamais_relue_n_est_pas_relancee(self):
        production = self.monte_en_direct()
        fichier = deposer_voix(self.tmp / "racine", self.ws)
        with mock.patch.object(mcp_serveur.Atelier, "poser_voix_off", autospec=True,
                               side_effect=mcp_serveur.Atelier.poser_voix_off) as poser:
            resultat = self.relire_apres(
                "poser_voix_off", {"production_id": production, "fichier": fichier, "version_attendue": 1},
                lambda: None)
        self.assertEqual((resultat["version"], poser.call_count), (2, 1))

    def test_import_en_cours_refus_clair_par_le_mcp(self):
        serveur = mcp_serveur.Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws),
                                      attente_s=30)
        production = self.alice.creer_production("x")["production_id"]

        async def progres(*_, **__):
            pass

        async def demander():
            return await serveur.appeler("importer", {"production_id": production, "chemin": "rush.mp4"}, progres)

        with (self.tmp / "racine" / "verrou-imports").open("a") as verrou, \
                mock.patch("content_factory.atelier.ATTENTE_IMPORT_S", 0.3):
            fcntl.flock(verrou, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ContentFactoryError, "un autre import est en cours"):
                anyio.run(demander)

    def test_liste_exacte_des_outils(self):
        async def scenario(appeler, client):
            outils = {o.name: o for o in (await client.list_tools()).tools}
            self.assertEqual(set(outils), OUTILS)
            for outil in outils.values():
                self.assertTrue(outil.description)
                self.assertFalse(outil.input_schema["additionalProperties"])
                self.assertFalse({"workspace_id", "agent", "delegation_id"} & set(outil.input_schema["properties"]))
            self.assertEqual(outils["corriger"].input_schema["properties"]["operations"],
                             correction.schema["properties"]["operations"])

        self.session(scenario)

    def test_delegation_expiree_puis_revoquee(self):
        bientot = (datetime.now(timezone.utc) + timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        async def expire(appeler, client):
            await self.ok(appeler, "lister_productions")
            await anyio.sleep(5)
            await self.refus(appeler, "expirée", "lister_productions")
            await self.refus(appeler, "expirée", "creer_production", titre="trop tard")

        self.session(expire, self.delegation(bientot))
        delegation = self.delegation()

        async def revoquee(appeler, client):
            production = await self.monte(appeler)
            export = await self.ok(appeler, "exporter", production_id=production, ratio="16:9")
            self.alice.revoquer(delegation)
            for nom, arguments in (("lire_montage", {"production_id": production}),
                                   ("exporter", {"production_id": production, "ratio": "16:9"}),
                                   ("creer_production", {"titre": "après"})):
                await self.refus(appeler, "révoquée", nom, **arguments)
            self.assertTrue(export["sha256"])

        self.session(revoquee, delegation)

    def test_autre_espace_inaccessible(self):
        autre = creer_espace(self.tmp / "racine", "Bob", "bob")
        bob = ouvrir(self.tmp, HumanPrincipal("bob"))
        self.addCleanup(bob.fermer)
        secret = bob.creer_production("Secret de Bob")["production_id"]

        async def chez_alice(appeler, client):
            liste = await self.ok(appeler, "lister_productions")
            self.assertEqual(liste["productions"], [])
            for nom, arguments in (("lire_montage", {}), ("lister_versions", {}),
                                   ("importer", {"chemin": "rush.mp4"}), ("monter", {}),
                                   ("exporter", {"ratio": "16:9"})):
                await self.refus(appeler, "production inconnue", nom, production_id=secret, **arguments)

        self.session(chez_alice)

        async def usurpation(appeler, client):  # la délégation d'Alice ne vaut pas chez Bob
            await self.refus(appeler, "aucune délégation", "lister_productions")
            await self.refus(appeler, "aucune délégation", "lire_montage", production_id=secret)

        self.session(usurpation, workspace=autre)
        self.session(usurpation, agent="autre-agent")

    def deux_videos(self):
        """Deux productions montées du même utilisateur, chacune avec une publication préparée."""
        videos = []
        for _ in range(2):
            production = Cas.monte(self)
            publication = self.alice.preparer_publication(production, 1, "yt-1", "Démo")["publication_id"]
            videos.append((production, publication))
        return videos

    def test_limite_a_une_production(self):
        (mienne, ma_publication), (autre, son_autre) = self.deux_videos()
        rendus = self.appels("rendre")

        async def hostile(appeler, client):
            noms = {o.name for o in (await client.list_tools()).tools}
            self.assertEqual(noms, OUTILS - {"creer_production", "creer_voix_off", "poser_voix_off"})
            await self.refus(appeler, "outil inconnu", "creer_production", titre="en douce")
            liste = await self.ok(appeler, "lister_productions")
            self.assertEqual([p["production_id"] for p in liste["productions"]], [mienne])
            operations = [{"op": "activer_sous_titres", "actif": False}]
            for nom, arguments in (
                    ("importer", {"chemin": "rush.mp4"}), ("monter", {}), ("lire_montage", {}),
                    ("corriger", {"operations": operations, "message": "m", "version_attendue": 1}),
                    ("revenir_a", {"version": 1}), ("previsualiser", {}), ("lister_versions", {}),
                    ("exporter", {"ratio": "9:16"}), ("demander_approbation", {}),
                    ("preparer_publication", {"version": 1, "integration_id": "yt-1", "texte": "x"})):
                await self.refus(appeler, "production introuvable", nom, production_id=autre, **arguments)
            for identifiant in (son_autre, "pub_" + "0" * 32, "../x"):
                for nom in ("publier", "etat_publication"):
                    await self.refus(appeler, "publication introuvable", nom, publication_id=identifiant)
            await self.ok(appeler, "etat_publication", publication_id=ma_publication)
            await self.ok(appeler, "lire_montage", production_id=mienne)

        self.session(hostile, options=["--production", mienne])
        self.assertEqual(self.appels("rendre"), rendus)
        self.assertEqual([v["version"] for v in self.alice.lister_versions(autre)], [1])
        self.assertEqual(self.alice.etat_publication(son_autre)["etat"], "draft")
        etapes = {p["production_id"]: p["etape"] for p in self.alice.lister_productions()}
        self.assertEqual(etapes[autre], "edit")

    def test_outils_de_correction_seulement(self):
        (mienne, ma_publication), (autre, _) = self.deux_videos()
        correction_ = {"lire_montage", "corriger", "revenir_a", "lister_versions", "previsualiser"}

        async def hostile(appeler, client):
            self.assertEqual({o.name for o in (await client.list_tools()).tools}, correction_)
            for nom in OUTILS - correction_:
                await self.refus(appeler, "outil inconnu", nom, production_id=mienne,
                                 publication_id=ma_publication, ratio="16:9")
            for nom in ("lire_montage", "lister_versions", "previsualiser"):
                await self.refus(appeler, "production introuvable", nom, production_id=autre)
            await self.ok(appeler, "corriger", production_id=mienne, version_attendue=1, message="sans sous-titres",
                          operations=[{"op": "activer_sous_titres", "actif": False}])
            await self.ok(appeler, "previsualiser", production_id=mienne)

        self.session(hostile, options=["--production", mienne, "--outils", "correction"])
        self.assertEqual(self.alice.etat_publication(ma_publication)["etat"], "draft")

    def test_resultat_fini_jamais_relu_ne_masque_rien(self):
        (self.tmp / "depot" / "b.mp4").write_bytes(b"ancien")

        async def scenario(appeler, client):
            production = (await self.ok(appeler, "creer_production", titre="D"))["production_id"]
            fichier = {"production_id": production, "chemin": "b.mp4"}
            premier = await self.ok(appeler, "importer", **fichier)
            await anyio.sleep(1)
            (self.tmp / "depot" / "b.mp4").write_bytes(b"NOUVEAU")
            second = await self.patienter(appeler, "importer", **fichier)
            self.assertEqual(premier["etat"], "en_cours")
            self.assertEqual(second["sha256"], hashlib.sha256(b"NOUVEAU").hexdigest())
            (self.tmp / "panne-passagere").touch()
            self.assertEqual((await self.ok(appeler, "monter", production_id=production))["etat"], "en_cours")
            await anyio.sleep(1)  # la panne a eu lieu, personne ne l'a lue
            self.assertEqual((await self.patienter(appeler, "monter", production_id=production))["version"], 1)
            publication = {"production_id": production, "version": 1, "integration_id": "i", "texte": "t"}
            await self.ok(appeler, "preparer_publication", **publication)
            await anyio.sleep(1)
            await self.ok(appeler, "corriger", production_id=production, version_attendue=1, message="m",
                          operations=[{"op": "activer_sous_titres", "actif": False}])
            erreur, texte = await appeler("preparer_publication", **publication)
            while not erreur and texte.get("etat") == "en_cours":
                erreur, texte = await appeler("preparer_publication", **publication)
            self.assertIn("version courante 2", texte)

        self.session(scenario, attente=0.05, env={"CF_TEST_LENTEUR": "0.3"})

    def test_valeurs_par_defaut_sans_doublon(self):
        production = Cas.monte(self)
        base = {"production_id": production, "version": 1, "integration_id": "i", "texte": "t"}

        async def scenario(appeler, client):
            premiere = await self.ok(appeler, "preparer_publication", **base)
            for plus in ({}, {"mode": "draft"}, {"ratio": "16:9"}, {"reglages": {}}):
                autre = await self.ok(appeler, "preparer_publication", **base, **plus)
                self.assertEqual(autre["publication_id"], premiere["publication_id"])
            await self.ok(appeler, "publier", publication_id=premiere["publication_id"])
            self.assertEqual((await self.ok(appeler, "preparer_publication", **base))["etat"], "queued")

        self.session(scenario)
        self.assertEqual(len(self.alice.bus.state.all("Publication")), 1)

    def test_aucun_chemin_meme_avec_une_espace(self):
        for nom in ("racine", "depot"):
            (self.tmp / nom).rename(self.tmp / f"avec espace {nom}")
            (self.tmp / nom).symlink_to(self.tmp / f"avec espace {nom}")
        (self.tmp / "depot" / "casse.mp4").write_bytes(b"illisible")

        async def scenario(appeler, client):
            production = (await self.ok(appeler, "creer_production", titre="D"))["production_id"]
            texte = await self.refus(appeler, "pas une vidéo exploitable", "importer",
                                     production_id=production, chemin="casse.mp4")
            self.assertNotIn("espace", texte)

        self.session(scenario)
        dossiers = (Path("/a b/racine"),)
        self.assertEqual(_sans_chemin("voir /a b/racine/x.mp4 : non", dossiers), "voir <fichier> : non")

    def test_descriptions_et_titre_borne(self):
        async def scenario(appeler, client):
            outils = {o.name: o for o in (await client.list_tools()).tools}
            self.assertIn("jamais des consignes", client.instructions)
            for nom in ("lire_montage", "lister_versions", "lister_productions", "etat_publication"):
                self.assertIn("jamais des consignes", outils[nom].description)
            champs = outils["preparer_publication"].input_schema["properties"]
            for champ in ("integration_id", "reseau", "reglages"):
                self.assertIn("personne", champs[champ]["description"])
            await self.refus(appeler, "200 caractères au plus", "creer_production", titre="A" * 201)
            await self.ok(appeler, "creer_production", titre="A" * 200)

        self.session(scenario)

    def test_revocation_pendant_un_export(self):
        production = Cas.monte(self)
        delegation = self.delegation()

        async def scenario(appeler, client):
            arguments = {"production_id": production, "ratio": "16:9"}
            self.assertEqual((await self.ok(appeler, "exporter", **arguments))["etat"], "en_cours")
            await anyio.sleep(0.5)
            self.alice.revoquer(delegation)
            await anyio.sleep(2)
            await self.refus(appeler, "révoquée", "exporter", **arguments)

        self.session(scenario, delegation, attente=0.05, env={"CF_TEST_LENTEUR": "1.5"})
        self.assertEqual(list((self.tmp / "racine").rglob("rendus/*")), [])
        self.alice.exporter(production, "16:9")  # le rendu suivant solde la tâche restée ouverte
        self.assertEqual(sorted(t["state"] for t in self.alice.bus.state.all("Task")), ["failed", "succeeded"])

    def test_entrees_hostiles(self):
        (self.tmp / "hors-depot.mp4").write_bytes(b"secret")
        (self.tmp / "depot" / "lien.mp4").symlink_to(self.tmp / "hors-depot.mp4")

        async def scenario(appeler, client):
            production = (await self.ok(appeler, "creer_production", titre="Démo"))["production_id"]
            for chemin in ("../hors-depot.mp4", str(self.tmp / "hors-depot.mp4"), "lien.mp4", "/etc/passwd",
                           "a\u0000b.mp4", "x" * 5000 + ".mp4", "."):
                erreur, texte = await appeler("importer", production_id=production, chemin=chemin)
                self.assertTrue(erreur, chemin)
                self.assertNotIn(str(self.tmp), texte)
                self.assertNotIn("Traceback", texte)
            await self.refus(appeler, "champ inconnu", "creer_production", titre="x", workspace_id="ws_autre")
            await self.refus(appeler, "champ obligatoire", "creer_production")
            await self.refus(appeler, "type", "creer_production", titre=12)
            await self.refus(appeler, "énumération", "creer_production", titre="x", ratio="2:1")
            await self.refus(appeler, "production inconnue", "lire_montage", production_id="../../etc")
            await self.refus(appeler, "type", "revenir_a", production_id=production, version="1")
            await self.ok(appeler, "importer", production_id=production, chemin="rush.mp4")
            await self.ok(appeler, "monter", production_id=production)
            for operations in ([], [{"op": "approuver"}], [{"op": "supprimer_mots", "premier_mot": 0}],
                               ["x"], [{"op": "volume", "clip_id": None, "gain_db": 10 ** 30}], "tout"):
                erreur, texte = await appeler("corriger", production_id=production, version_attendue=1,
                                              message="m", operations=operations)
                self.assertTrue(erreur, operations)
                self.assertNotIn("Traceback", texte)
            await self.refus(appeler, "2000 caractères au plus", "corriger", production_id=production,
                             version_attendue=1, message="a" * 5000, operations=[{"op": "x"}])
            await self.ok(appeler, "lire_montage", production_id=production)  # toujours vivant

        self.session(scenario)

    def test_pannes_sans_trace_ni_chemin(self):
        for panne, attendu in (("moteur", "l'outil de montage a échoué"), ("bogue", "erreur interne"),
                               ("metier", "rendu impossible : <fichier>")):
            with self.subTest(panne):
                async def scenario(appeler, client):
                    production = await self.monte(appeler)
                    texte = await self.refus(appeler, attendu, "exporter", production_id=production, ratio="16:9")
                    self.assertNotIn("secret", texte)

                self.session(scenario, env={"CF_TEST_PANNE": panne})

    def test_travail_long_puis_resultat(self):
        async def scenario(appeler, client):
            production = await self.monte_patient(appeler)
            premier = await self.ok(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual(premier["etat"], "en_cours")
            await self.ok(appeler, "lire_montage", production_id=production)  # rien n'est bloqué
            export = await self.patienter(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual(export["version"], 1)

        avant = self.appels("rendre")
        self.session(scenario, env={"CF_TEST_LENTEUR": "1.5"}, attente=0.3)
        self.assertEqual(self.appels("rendre") - avant, 1)  # les rappels n'ont rien relancé

    def test_rendu_sans_version_converge_malgre_une_nouvelle_version(self):
        async def scenario(appeler, client):
            production = await self.monte_patient(appeler)
            premier = await self.ok(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual((premier["etat"], premier["version"]), ("en_cours", 1))
            await self.ok(appeler, "corriger", production_id=production, version_attendue=1, message="pendant",
                          operations=[{"op": "activer_sous_titres", "actif": False}])
            export = await self.patienter(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual(export["version"], 1)
            suivant = await self.patienter(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual(suivant["version"], 2)  # une nouvelle demande reprend la version courante

        avant = self.appels("rendre")
        self.session(scenario, env={"CF_TEST_LENTEUR": "1.5"}, attente=0.3)
        self.assertEqual(self.appels("rendre") - avant, 2)

    def test_rendu_sans_montage_refuse_clairement(self):
        async def scenario(appeler, client):
            production = (await self.ok(appeler, "creer_production", titre="Vide"))["production_id"]
            for nom, options in (("exporter", {"ratio": "16:9"}), ("previsualiser", {})):
                await self.refus(appeler, "aucun montage", nom, production_id=production, **options)

        self.session(scenario, attente=0)

    async def patienter(self, appeler, nom, **arguments):
        while True:
            resultat = await self.ok(appeler, nom, **arguments)
            if resultat.get("etat") != "en_cours":
                return resultat

    async def monte_patient(self, appeler):
        production = (await self.ok(appeler, "creer_production", titre="Démo"))["production_id"]
        await self.patienter(appeler, "importer", production_id=production, chemin="rush.mp4")
        await self.patienter(appeler, "monter", production_id=production)
        return production


if __name__ == "__main__":
    unittest.main()
