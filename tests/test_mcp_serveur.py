"""Serveur MCP (PRD-213), avec le vrai client du SDK et le serveur en sous-processus."""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import anyio
    from mcp import Client, StdioServerParameters
except ImportError:
    Client = None

from content_factory import correction
from content_factory.identity import HumanPrincipal
from tests.test_atelier import FUTUR, TEXTES, Cas, creer_espace, ouvrir

DEPOT_CODE = Path(__file__).resolve().parents[1]
OUTILS = {"creer_production", "lister_productions", "importer", "monter", "lire_montage", "corriger",
          "revenir_a", "previsualiser", "lister_versions", "exporter", "demander_approbation",
          "preparer_publication", "publier", "etat_publication"}


@unittest.skipIf(Client is None, "extra « mcp » non installé")
class ServeurMcp(Cas):
    def delegation(self, expire_le=FUTUR, **options):
        return self.alice.deleguer("agent-mcp", expire_le=expire_le, **options)

    def session(self, scenario, delegation=None, *, workspace=None, env=None, attente=None, agent="agent-mcp"):
        """Lance le serveur et joue ``scenario(appeler, client)`` ; ``appeler`` rend (erreur, résultat)."""
        arguments = ["-m", "tests.serveur_mcp_factice", "--racine", str(self.tmp / "racine"),
                     "--depot", str(self.tmp / "depot"), "--workspace", workspace or self.ws,
                     "--agent", agent, "--delegation", delegation or self.delegation()]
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
            await self.refus(appeler, "Postiz n'est pas configuré", "publier", publication_id=identifiant)
            etat = await self.ok(appeler, "etat_publication", publication_id=identifiant)
            self.assertEqual(etat["etat"], "draft")
            revue = await self.ok(appeler, "demander_approbation", production_id=production)
            self.assertEqual(revue["etape"], "review")

        self.session(scenario)

    def test_publier_avec_cle_met_en_file_sans_envoyer(self):
        cle = {"POSTIZ_URL": "https://postiz.invalid/public/v1", f"POSTIZ_API_KEY_{self.ws}": "cle-de-test"}

        async def scenario(appeler, client):
            production = await self.monte(appeler)
            publication = await self.ok(appeler, "preparer_publication", production_id=production,
                                        version=1, integration_id="yt-1", texte="Démo")
            resultat = await self.ok(appeler, "publier", publication_id=publication["publication_id"])
            self.assertEqual(resultat["etat"], "queued")

        self.session(scenario, env=cle)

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
            await self.refus(appeler, "message trop long", "corriger", production_id=production,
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
