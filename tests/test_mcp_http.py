"""Serveur MCP en HTTP (PLT-1083) : vrai client du SDK, serveur en sous-processus, moteur factice."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

try:
    import anyio
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from content_factory import mcp_http
except ImportError:
    Client = None

from content_factory.identity import HumanPrincipal
from tests.test_atelier import FUTUR, Cas, creer_espace, ouvrir

DEPOT_CODE = Path(__file__).resolve().parents[1]
ALICE, BOB, EGARE = "jeton-alice-d-essai", "jeton-bob-d-essai", "jeton-egare-d-essai"


def empreinte(jeton):
    return hashlib.sha256(jeton.encode()).hexdigest()


@unittest.skipIf(Client is None, "extra « mcp » non installé")
class ServeurHttp(Cas):
    def setUp(self):
        super().setUp()
        (self.tmp / "depot-bob").mkdir()
        self.ws_bob = creer_espace(self.tmp / "racine", "Bob", "bob")
        bob = ouvrir(self.tmp, HumanPrincipal("bob"), workspace_id=self.ws_bob)
        self.acces = [
            self.entree("alice", ALICE, self.ws, "depot", self.alice.deleguer("agent-a", expire_le=FUTUR), "agent-a"),
            self.entree("bob", BOB, self.ws_bob, "depot-bob", bob.deleguer("agent-b", expire_le=FUTUR), "agent-b")]
        # La délégation d'Alice présentée sur l'espace de Bob : elle ne doit rien ouvrir.
        self.acces.append(self.entree("egare", EGARE, self.ws_bob, "depot-bob",
                                      self.acces[0]["delegation_id"], "agent-a"))
        self.processus = None
        self.addCleanup(self.arreter)

    def entree(self, nom, jeton, ws, depot, delegation, agent):
        return {"nom": nom, "jeton_sha256": empreinte(jeton), "workspace_id": ws, "agent": agent,
                "delegation_id": delegation, "depot": str(self.tmp / depot)}

    def ecrire_acces(self, acces):
        fichier = self.tmp / "acces.json"
        fichier.write_text(json.dumps({"acces": acces}))
        return fichier

    def demarrer(self, **env):
        with socket.socket() as prise:
            prise.bind(("127.0.0.1", 0))
            port = prise.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.journal = self.tmp / "serveur.log"
        with open(self.journal, "a") as journal:
            self.processus = subprocess.Popen(
                [sys.executable, "-m", "tests.serveur_http_factice"], cwd=DEPOT_CODE,
                stdout=journal, stderr=journal,
                env={"PATH": os.environ["PATH"], "PYTHONPATH": str(DEPOT_CODE),
                     "CF_RACINE": str(self.tmp / "racine"), "CF_HTTP_ACCES": str(self.ecrire_acces(self.acces)),
                     "CF_HTTP_HOTES": f"127.0.0.1:{port}", "CF_HTTP_PORT": str(port), **env})
        for _ in range(200):
            try:
                if self.http("GET", "/sante")[0] == 200:
                    return
            except OSError:
                time.sleep(0.05)
        self.fail(self.journal.read_text())

    def arreter(self, brutal=False):
        if self.processus and self.processus.poll() is None:
            self.processus.kill() if brutal else self.processus.terminate()
            self.processus.wait(timeout=20)

    def http(self, methode, chemin, corps=None, entetes=None):
        requete = urllib.request.Request(self.url + chemin, corps, entetes or {}, method=methode)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(requete, timeout=20) as reponse:
                return reponse.status, reponse.read()
        except urllib.error.HTTPError as erreur:
            return erreur.code, erreur.read()

    def lister(self, jeton=ALICE, **entetes):
        corps = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
        tous = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18", **entetes}
        if jeton is not None:
            tous["Authorization"] = f"Bearer {jeton}"
        return self.http("POST", "/mcp", corps, tous)

    def client(self, jeton, scenario):
        async def jouer():
            with anyio.fail_after(60):
                async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {jeton}"}, trust_env=False) as http:
                    async with Client(streamable_http_client(self.url + "/mcp", http_client=http)) as client:
                        async def appeler(nom, **arguments):
                            reponse = await client.call_tool(nom, arguments)
                            texte = reponse.content[0].text
                            return reponse.is_error, texte if reponse.is_error else json.loads(texte)

                        return await scenario(appeler, client)

        return anyio.run(jouer)

    async def patienter(self, appeler, nom, **arguments):
        while True:
            erreur, resultat = await appeler(nom, **arguments)
            self.assertFalse(erreur, resultat)
            if resultat.get("etat") != "en_cours":
                return resultat

    async def monter(self, appeler):
        production = (await self.patienter(appeler, "creer_production", titre="Démo"))["production_id"]
        await self.patienter(appeler, "importer", production_id=production, chemin="rush.mp4")
        await self.patienter(appeler, "monter", production_id=production)
        return production

    def test_jeton_host_origin_et_taille(self):
        self.demarrer()
        self.assertEqual(self.lister()[0], 200)
        for jeton in (None, "faux", "", empreinte(ALICE)):  # l'empreinte n'est pas un jeton
            self.assertEqual(self.lister(jeton)[0], 401, jeton)
        self.assertEqual(self.lister(None, Authorization=f"Basic {ALICE}")[0], 401)
        self.assertEqual(self.lister(Host="attaquant.example")[0], 421)
        self.assertEqual(self.lister(Origin="https://attaquant.example")[0], 403)
        self.assertEqual(self.http("POST", "/mcp", b" " * (mcp_http.CORPS_MAX + 1), {
            "Authorization": f"Bearer {ALICE}", "Content-Type": "application/json"})[0], 413)
        self.arreter()
        for jeton in (ALICE, BOB, "faux", empreinte(ALICE)):
            self.assertNotIn(jeton, self.journal.read_text())

    def test_chacun_son_espace_et_aucune_approbation(self):
        self.demarrer()

        async def alice(appeler, client):
            production = await self.monter(appeler)
            outils = {o.name for o in (await client.list_tools()).tools}
            self.assertFalse(outils & {"approuver", "deleguer", "decider_publication"}, outils)
            erreur, texte = await appeler("approuver", production_id=production, version=1)
            self.assertTrue(erreur and "outil inconnu" in texte, texte)
            # L'identité ne vient jamais d'un argument.
            erreur, texte = await appeler("lire_montage", production_id=production, workspace_id=self.ws_bob)
            self.assertTrue(erreur and "champ inconnu" in texte, texte)
            return production

        production = self.client(ALICE, alice)

        async def bob(appeler, client):
            self.assertEqual((await appeler("lister_productions"))[1]["productions"], [])
            for nom, arguments in (("lire_montage", {}), ("lister_versions", {}), ("exporter", {"ratio": "16:9"})):
                erreur, texte = await appeler(nom, production_id=production, **arguments)
                self.assertTrue(erreur and "production inconnue" in texte, texte)

        self.client(BOB, bob)

        async def egare(appeler, client):
            erreur, texte = await appeler("lister_productions")
            self.assertTrue(erreur, texte)
            self.assertNotIn(production, texte)

        self.client(EGARE, egare)

    def test_approbation_obligatoire_bloque_l_agent(self):
        self.alice._commande("workspace.settings", approbation_publication="obligatoire")
        self.demarrer()

        async def scenario(appeler, client):
            production = await self.monter(appeler)
            publication = await self.patienter(appeler, "preparer_publication", production_id=production,
                                               version=1, integration_id="yt-1", texte="Démo")
            erreur, texte = await appeler("publier", publication_id=publication["publication_id"])
            self.assertTrue(erreur and "décision humaine" in texte, texte)

        self.client(ALICE, scenario)
        self.assertEqual(self.alice.bus.state.all("Approval"), [])

    def test_l_agent_ne_met_jamais_en_file(self):
        self.demarrer()  # approbation facultative ; la délégation d'Alice permet publication.publish

        async def scenario(appeler, client):
            production = await self.monter(appeler)
            for texte, options in (("brouillon", {}), ("maintenant", {"mode": "now"}),
                                   ("programmé", {"mode": "schedule", "date": FUTUR})):
                publication = await self.patienter(appeler, "preparer_publication", production_id=production,
                                                   version=1, integration_id="yt-1", texte=texte, **options)
                self.assertEqual(publication["etat"], "draft")
                erreur, refus = await appeler("publier", publication_id=publication["publication_id"])
                self.assertTrue(erreur and "décision humaine" in refus and "en attente d'accord" in refus, refus)
            erreur, revue = await appeler("demander_approbation", production_id=production)
            self.assertFalse(erreur, revue)
            self.assertEqual(revue["etape"], "review")

        self.client(ALICE, scenario)
        self.assertEqual([p["state"] for p in self.alice.bus.state.all("Publication")], ["draft"] * 3)

    def test_amorcer_ne_delegue_pas_la_mise_en_file(self):
        rendu = mcp_http.amorcer(self.tmp / "racine", "carole", "agent-c", FUTUR)
        permissions = self.alice.bus.state.get("Delegation", rendu["delegation_id"])["permissions"]
        self.assertIn("publication.enqueue", permissions)
        self.assertNotIn("publication.publish", permissions)

    def test_redemarrage_pendant_un_export(self):
        self.demarrer(CF_HTTP_ATTENTE="0.3", CF_TEST_LENTEUR="3")

        async def avant(appeler, client):
            production = await self.monter(appeler)
            debut = time.monotonic()
            erreur, resultat = await appeler("exporter", production_id=production, ratio="16:9")
            self.assertEqual(resultat["etat"], "en_cours")
            self.assertLess(time.monotonic() - debut, 2.5)  # l'appel n'attend pas le rendu
            await anyio.sleep(0.5)
            return production

        production = self.client(ALICE, avant)
        self.arreter(brutal=True)
        self.demarrer()

        async def apres(appeler, client):
            export = await self.patienter(appeler, "exporter", production_id=production, ratio="16:9")
            self.assertEqual(export["version"], 1)
            self.assertTrue((self.tmp / "racine" / export["fichier"]).is_file())

        self.client(ALICE, apres)
        self.assertEqual(sorted(t["state"] for t in self.alice.bus.state.all("Task")), ["failed", "succeeded"])

    def test_fichier_d_acces_refuse(self):
        cle = self.tmp / "cle"
        cle.write_text("cle-commune")
        a, b = self.acces[0], self.acces[1]
        for acces, attendu in (
                ([], "aucun accès"),
                ([{**a, "jeton_sha256": ALICE}], "64 caractères"),
                ([a, {**b, "jeton_sha256": a["jeton_sha256"]}], "en double"),
                ([a, {**b, "depot": a["depot"]}], "dossier de dépôt"),
                ([{**a, "postmill_cle_fichier": str(cle)}, {**b, "postmill_cle_fichier": str(cle)}], "clé Postmill"),
                ([{**a, "postmill_cle_fichier": str(self.tmp / "absent")}], "FileNotFoundError"),
                ([{**a, "scopes": "tous"}], "mal formé")):
            with self.subTest(attendu), self.assertRaisesRegex(SystemExit, attendu):
                mcp_http.lire_acces(self.ecrire_acces(acces))


if __name__ == "__main__":
    unittest.main()
