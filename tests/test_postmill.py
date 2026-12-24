"""Dépôt Postmill : refus de l'atelier et requête envoyée (serveur HTTP local, sans Postmill)."""

import hashlib
import http.server
import json
import os
import sys
import threading
import unittest
from unittest import mock

from content_factory import web
from content_factory.atelier import PERMISSIONS_AGENT, CommandeRefusee
from content_factory.moteurs import MakeMyClip

from content_factory.errors import ContentFactoryError, IntegrityError, InvalidRequest
from content_factory.identity import AgentPrincipal
from content_factory.postmill import Postmill
from tests.test_atelier import FUTUR, Cas, creer_espace, humain

CLE = "cle-de-test"


class Route(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        corps = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.recus.append((self.path, dict(self.headers), corps))
        self.send_response(self.server.statut)
        if self.server.statut == 302:
            self.send_header("Location", "/ailleurs")
        self.end_headers()
        self.wfile.write(json.dumps({"id": "f1", "path": "https://pm.example.test/uploads/a.mp4",
                                     "fuite": CLE}).encode())

    def log_message(self, *args):
        pass


class Depot(Cas):
    def setUp(self):
        super().setUp()
        self.serveur = http.server.HTTPServer(("127.0.0.1", 0), Route)
        self.serveur.recus, self.serveur.statut = [], 201
        threading.Thread(target=self.serveur.serve_forever, daemon=True).start()
        self.addCleanup(self.serveur.server_close)
        self.addCleanup(self.serveur.shutdown)
        self.postmill = Postmill(f"http://127.0.0.1:{self.serveur.server_port}", CLE, delai_s=10)
        self.fichier = self.tmp / "export.mp4"
        self.fichier.write_bytes(b"MP4 final")
        self.sha = hashlib.sha256(b"MP4 final").hexdigest()

    def test_requete_envoyee(self):
        depot = self.postmill.deposer(self.fichier, "Démo v1.mp4", self.sha)
        self.assertEqual(depot, {"fichier_id": "f1", "url": "https://pm.example.test/uploads/a.mp4"})
        chemin, entetes, corps = self.serveur.recus[0]
        self.assertEqual((chemin, entetes["Authorization"], entetes["Idempotency-Key"]),
                         ("/api/public/v1/upload", CLE, f"cf-{self.sha}"))
        self.assertIn(b'name="file"; filename="D-mo-v1.mp4"\r\nContent-Type: video/mp4\r\n\r\nMP4 final\r\n', corps)

    def test_erreur_http_et_redirection_sans_fuite(self):
        for statut in (401, 413, 500, 302):
            self.serveur.statut = statut
            with self.assertRaisesRegex(ContentFactoryError, f"HTTP {statut}") as refus:
                self.postmill.deposer(self.fichier, "a.mp4", self.sha)
            self.assertNotIn(CLE, str(refus.exception))
        self.assertEqual(len(self.serveur.recus), 4)  # redirection non suivie

    def test_configuration_refusee(self):
        for url, cle, attendu in (("", CLE, "POSTMILL_URL absente"),
                                  ("https://pm.example.test", "", "POSTMILL_API_KEY absente"),
                                  ("http://pm.example.test", CLE, "https obligatoire"),
                                  ("http://127.0.0.1.example.test", CLE, "https obligatoire"),
                                  ("https://u:p@pm.example.test", CLE, "sans identifiant")):
            with self.assertRaisesRegex(InvalidRequest, attendu):
                Postmill(url, cle).deposer(self.fichier, "a.mp4", self.sha)
        self.assertEqual(self.serveur.recus, [])

    def test_fichier_modifie(self):
        with self.assertRaises(IntegrityError):
            self.postmill.deposer(self.fichier, "a.mp4", "0" * 64)
        self.assertEqual(self.serveur.recus, [])

    def test_export_termine_seulement_et_dans_son_espace(self):
        alice = self.atelier(humain("alice"))
        production = alice.creer_production("Démo")["production_id"]
        alice.importer(production, "rush.mp4")
        alice.monter(production)
        with self.assertRaisesRegex(InvalidRequest, "aucun export terminé"):
            alice.export_termine(production, "9:16")
        rendu = alice.exporter(production, "9:16")
        export = alice.export_termine(production, "9:16")
        self.assertEqual((export["sha256"], export["version"]), (rendu["sha256"], 1))
        with self.assertRaisesRegex(InvalidRequest, "aucun export terminé"):
            alice.export_termine(production, "16:9")
        creer_espace(self.tmp / "racine", "Bob", "bob")
        with self.assertRaisesRegex(InvalidRequest, "production inconnue"):
            self.atelier(humain("bob")).export_termine(production, "9:16")

    def decider(self, production, decision, **champs):
        version = self.alice.lister_versions(production)[-1]["edit_version_id"]
        self.alice._commande("approval.decide", production_id=production, edit_version_id=version,
                             decision=decision, **champs)

    def test_version_refusee(self):
        production = self.monte()
        self.alice.exporter(production, "9:16")
        self.decider(production, "rejected")
        with self.assertRaisesRegex(InvalidRequest, "version 1 refusée"):
            self.alice.export_termine(production, "9:16")

    def test_publication_refusee_malgre_une_autre_approuvee(self):
        production = self.monte()
        refusee = self.alice.preparer_publication(production, 1, "integ-1", "Texte A", ratio="9:16")
        autre = self.alice.preparer_publication(production, 1, "integ-1", "Texte B", ratio="16:9")
        self.decider(production, "rejected", publication_id=refusee["publication_id"])
        self.decider(production, "approved", publication_id=autre["publication_id"])
        with self.assertRaisesRegex(InvalidRequest, "publication de cet export refusée"):
            self.alice.export_termine(production, "9:16")
        self.assertEqual(self.alice.export_termine(production, "16:9")["ratio"], "16:9")
        # Le même contenu approuvé ensuite lève le refus.
        self.decider(production, "approved", publication_id=refusee["publication_id"])
        self.assertEqual(self.alice.export_termine(production, "9:16")["ratio"], "9:16")

    def test_approbation_obligatoire_porte_sur_l_export(self):
        production = self.monte()
        self.alice._commande("workspace.settings", approbation_publication="obligatoire")
        identifiant = self.alice.preparer_publication(production, 1, "integ-1", "Texte", ratio="9:16")["publication_id"]
        self.alice.exporter(production, "16:9")
        with self.assertRaisesRegex(InvalidRequest, "approbation obligatoire"):
            self.alice.export_termine(production, "9:16")
        self.decider(production, "approved")  # la version seule ne couvre aucun export
        with self.assertRaisesRegex(InvalidRequest, "approbation obligatoire"):
            self.alice.export_termine(production, "9:16")
        self.decider(production, "approved", publication_id=identifiant)
        self.assertEqual(self.alice.export_termine(production, "9:16")["ratio"], "9:16")
        with self.assertRaisesRegex(InvalidRequest, "approbation obligatoire"):
            self.alice.export_termine(production, "16:9")

    def test_sans_la_permission_publication_enqueue(self):
        production = self.monte()
        self.alice.exporter(production, "9:16")
        droits = tuple(p for p in PERMISSIONS_AGENT if p != "publication.enqueue")
        delegation = self.alice.deleguer("sans-envoi", expire_le=FUTUR, permissions=droits)
        agent = self.atelier(AgentPrincipal("sans-envoi", scopes=droits, delegation_id=delegation))
        with self.assertRaisesRegex(CommandeRefusee, "publication.enqueue"):
            agent.export_termine(production, "9:16")


class CleHorsSousProcessus(unittest.TestCase):
    def test_agent_mcp_et_moteur_ne_l_heritent_pas(self):
        with mock.patch.dict("os.environ", {"POSTMILL_API_KEY": CLE}):
            for herite in (web._env_agent(), web._env_mcp(), MakeMyClip().env):
                self.assertNotIn("POSTMILL_API_KEY", herite)
            sortie = MakeMyClip()._lancer(
                [sys.executable, "-c", "import os; print('POSTMILL_API_KEY' in os.environ)"])
        self.assertEqual(sortie.strip(), b"False")

    def test_la_page_la_retire_au_demarrage(self):
        with mock.patch.dict("os.environ", {"POSTMILL_API_KEY": CLE}), \
                mock.patch.object(web, "Application", side_effect=ValueError("arrêt")), mock.patch("sys.stderr"):
            self.assertEqual(web.main([]), 1)
            self.assertNotIn("POSTMILL_API_KEY", os.environ)


if __name__ == "__main__":
    unittest.main()
