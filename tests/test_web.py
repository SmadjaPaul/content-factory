"""Page web locale (PRD-211) : isolement des utilisateurs, contrôles HTTP, travaux et agent."""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from content_factory import web
from content_factory.errors import ContentFactoryError
from content_factory.moteurs.base import ErreurMoteur
from tests.test_atelier import FauxMoteur, sonde

#: Agent simulé : lit la demande sur stdin et la configuration MCP, puis agit sous sa délégation.
AGENT = '''
import json, os, sys, time
from pathlib import Path
from content_factory.atelier import Atelier
from content_factory.identity import AgentPrincipal
message = sys.stdin.read().split("--- DEMANDE ---\\n", 1)[1].strip()
config = json.loads(Path(sys.argv[1]).read_text())["mcpServers"]["content_factory"]
args = config["args"][2:]
o = dict(zip(args[::2], args[1::2]))
Path(sys.argv[2]).write_text(json.dumps({"message": message, "args": o, "argv": sys.argv, "pid": os.getpid(),
    "postiz": sorted(n for n in os.environ if n.startswith("POSTIZ_"))}))
if message == "survivant":
    time.sleep(8)
if message == "echec":
    print("detail " + o["--racine"], file=sys.stderr); sys.exit(3)
if message == "deconnecte":
    print("Not logged in"); sys.exit(1)
if message == "lent":
    time.sleep(60)
if message == "muet":
    sys.exit(0)
if message == "rien":
    print("Je ne change rien, voir " + o["--racine"] + "/x"); sys.exit(0)
permissions = ("production.transition", "edit.version.commit", "review.comment.add")
atelier = Atelier(Path(o["--racine"]), None, AgentPrincipal(o["--agent"], scopes=permissions,
                  delegation_id=o["--delegation"]), depot=Path(o["--depot"]), workspace_id=o["--workspace"],
                  sonde=lambda p: None)
production = os.environ["CF_PRODUCTION"]
if message.startswith("ailleurs "):
    production = message.split()[1]
version = atelier.lister_versions(production)[-1]["version"]
atelier.corriger(production, [{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}], message, version)
print("Fait.")
'''


#: Agent simulé qui passe par le vrai serveur MCP, comme la CLI.
AGENT_MCP = '''
import json, sys, anyio
from pathlib import Path
from mcp import Client, StdioServerParameters
serveur = json.loads(Path(sys.argv[1]).read_text())["mcpServers"]["content_factory"]
autre = sys.stdin.read().split("--- DEMANDE ---\\n", 1)[1].strip()
visee = serveur["args"][serveur["args"].index("--production") + 1]
async def jouer():
    async with Client(StdioServerParameters(**serveur)) as client:
        async def appeler(nom, **arguments):
            try:
                r = await client.call_tool(nom, arguments)
                return [bool(r.is_error), r.content[0].text]
            except Exception as erreur:
                return [True, str(erreur)]
        retire = dict(version_attendue=1, message="coupe",
                      operations=[{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}])
        trace = {"outils": sorted(t.name for t in (await client.list_tools()).tools),
                 "ailleurs": await appeler("corriger", production_id=autre, **retire),
                 "creer": await appeler("creer_production", titre="x"),
                 "ici": await appeler("corriger", production_id=visee, **retire)}
        Path(sys.argv[2]).write_text(json.dumps(trace))
anyio.run(jouer)
print("Fait.")
'''


class Client:
    def __init__(self, port):
        self.port, self.cookie, self.csrf = port, None, None

    def requete(self, methode, chemin, corps=None, *, entetes=None, sans=()):
        h = {"Host": f"127.0.0.1:{self.port}"}
        if self.cookie:
            h["Cookie"] = self.cookie
        if methode == "POST":
            h["Origin"] = f"http://127.0.0.1:{self.port}"
            h["X-CSRF"] = self.csrf or ""
            if corps is None or isinstance(corps, dict):
                corps = json.dumps(corps or {}).encode()
            h["Content-Length"] = str(len(corps))
        h.update(entetes or {})
        for nom in sans:
            h.pop(nom, None)
        c = HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(methode, chemin, skip_host=True, skip_accept_encoding=True)
        for nom, valeur in h.items():
            c.putheader(nom, valeur)
        c.endheaders(corps if corps else None)
        r = c.getresponse()
        donnees = r.read()
        c.close()
        if r.headers.get("Set-Cookie"):
            self.cookie = r.headers["Set-Cookie"].split(";")[0]
        return r.status, donnees, r.headers

    def json(self, methode, chemin, corps=None, **options):
        statut, donnees, _ = self.requete(methode, chemin, corps, **options)
        objet = json.loads(donnees)
        if "csrf" in objet:
            self.csrf = objet["csrf"]
        return statut, objet

    def connecter(self, utilisateur):
        self.json("GET", "/api/session")
        statut, objet = self.json("POST", "/api/connexion", {"utilisateur": utilisateur})
        assert statut == 200, objet
        return self


class Cas(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name).resolve()
        (self.tmp / "agent.py").write_text(AGENT)
        self.trace_agent = self.tmp / "agent.json"
        commande = shlex.join([sys.executable, str(self.tmp / "agent.py"), "{mcp_config}", str(self.trace_agent)])
        self.moteur = FauxMoteur(self.tmp / "appels.txt")
        env = mock.patch.dict("os.environ", {"PYTHONPATH": str(Path(web.__file__).parent.parent)})
        env.start()
        self.addCleanup(env.stop)
        self.app = web.Application(self.tmp / "donnees", self.moteur, sonde=sonde, commande_agent=commande,
                                   delai_agent_s=20, envoi_max=1000)
        self.addCleanup(self.app.arreter)
        self.serveur = web.Serveur(self.app, 0)
        self.port = self.serveur.server_address[1]
        threading.Thread(target=self.serveur.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.serveur.server_close)
        self.addCleanup(self.serveur.shutdown)

    def client(self, utilisateur="alice"):
        return Client(self.port).connecter(utilisateur)

    def travailler(self):
        while self.app.traiter_un():
            pass

    def creer(self, client, titre="Démo"):
        statut, objet = client.json("POST", "/api/productions", {"titre": titre, "ratio": "16:9"})
        self.assertEqual(statut, 201, objet)
        return objet["production_id"]

    def production(self, client, titre="Démo", *, contenu=b"video originale"):
        pid = self.creer(client, titre)
        statut, objet = self.envoyer(client, pid, contenu)
        self.assertEqual(statut, 201, objet)
        self.assertEqual(client.json("POST", f"/api/productions/{pid}/montage")[0], 202)
        self.travailler()
        return pid

    def envoyer(self, client, pid, contenu, nom="rush.mp4"):
        return client.json("POST", f"/api/productions/{pid}/rush", contenu, entetes={"X-Nom": nom})

    def detail(self, client, pid):
        statut, objet = client.json("GET", f"/api/productions/{pid}")
        self.assertEqual(statut, 200, objet)
        return objet

    def demander(self, client, pid, message):
        statut, objet = client.json("POST", f"/api/productions/{pid}/demandes", {"message": message})
        self.assertEqual(statut, 202, objet)
        self.travailler()
        return client.json("GET", f"/api/demandes/{objet['id']}")[1]

    def empreinte(self):
        """Tout ce qui est durable : base de l'atelier, travaux et fichiers vidéo."""
        lignes = []
        for base, table in ((self.app.racine / "atelier.sqlite3", "entites"),
                            (self.app.prive / "travaux.sqlite3", "travaux")):
            connexion = sqlite3.connect(base)
            lignes.append(connexion.execute(f"select * from {table} order by rowid").fetchall())
            connexion.close()
        lignes.append(sorted((str(p), p.stat().st_size) for p in self.app.racine.rglob("*.mp4")))
        return hashlib.sha256(repr(lignes).encode()).hexdigest()


class Parcours(Cas):
    def test_de_bout_en_bout(self):
        a = self.client()
        pid = self.production(a)
        self.assertEqual([v["video"] for v in self.detail(a, pid)["versions"]], [True])
        temoin = self.tmp / "temoin"
        demande = self.demander(a, pid, f"retire <script>alert(1)</script> \"le\" début; $(touch {temoin}) `id`")
        self.assertEqual((demande["etat"], demande["resultat"]), ("fait", 2), demande)
        # La demande passe par stdin, mot pour mot : ni shell, ni ligne de commande.
        trace = json.loads(self.trace_agent.read_text())
        self.assertEqual(trace["message"], demande["message"])
        self.assertNotIn("alert", " ".join(trace["argv"]))
        self.assertFalse(temoin.exists())
        self.assertTrue(trace["args"]["--agent"].startswith("agent-page-dem_"))
        d = self.detail(a, pid)
        self.assertEqual([v["auteur"] for v in d["versions"]], ["vous", "agent"])
        self.assertTrue(all(v["video"] for v in d["versions"]))
        # La délégation temporaire est révoquée et ne permet pas de publier.
        atelier = self.app.atelier("alice")
        delegations = atelier.bus.state.all("Delegation")
        atelier.fermer()
        self.assertEqual(len(delegations), 1)
        self.assertTrue(delegations[0].get("revoked_at"), delegations[0])
        self.assertNotIn("publication.publish", delegations[0]["permissions"])

        statut, retour = a.json("POST", f"/api/productions/{pid}/revenir", {"version": 1, "version_attendue": 2})
        self.assertEqual((statut, retour["version"]), (201, 3))
        self.travailler()
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/valider", {"version": 2})[0], 409)
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/valider", {"version": 3})[0], 200)
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/valider", {"version": 3})[0], 409)
        self.assertEqual(self.detail(a, pid)["production"]["etape"], "approved")
        for ratio in ("16:9", "9:16"):
            statut, objet = a.json("POST", f"/api/productions/{pid}/versions/3/exports", {"ratio": ratio})
            self.assertEqual(statut, 202, objet)
            self.travailler()
            self.assertEqual(a.json("GET", f"/api/exports/{objet['id']}")[1]["etat"], "fait")
            statut, octets, entetes = a.requete("GET", f"/api/exports/{objet['id']}/fichier")
            self.assertEqual((statut, octets), (200, b"MP4 " + ratio.encode()))
            self.assertIn("attachment", entetes["Content-Disposition"])

    def test_aucun_chemin_interne_dans_les_reponses(self):
        a = self.client()
        pid = self.production(a)
        self.demander(a, pid, "rien")
        a.json("POST", f"/api/productions/{pid}/versions/1/exports", {"ratio": "9:16"})
        panne = ErreurMoteur(f"ffmpeg: {self.tmp}/x/y.mp4 illisible")
        with mock.patch.object(self.moteur, "rendre", side_effect=panne), mock.patch("sys.stderr"):
            self.travailler()
        for chemin in ("/api/session", "/api/productions", f"/api/productions/{pid}"):
            texte = a.requete("GET", chemin)[1].decode()
            self.assertNotIn(str(self.tmp), texte)
            self.assertNotRegex(texte, r"/(Users|private|var|tmp|home)/")
        self.assertIn("outil de montage a échoué", a.requete("GET", f"/api/productions/{pid}")[1].decode())

    def test_agent_absent_en_echec_sans_version_et_delai(self):
        a = self.client()
        pid = self.production(a)
        bonne = self.app.commande_agent
        self.app.commande_agent = "/nulle/part/agent"
        d = self.demander(a, pid, "coupe")
        self.assertEqual(d["etat"], "bloque")
        self.assertIn("introuvable", d["raison"])
        self.assertNotIn("nulle", d["raison"])
        self.app.commande_agent = bonne
        self.assertEqual(a.json("POST", f"/api/demandes/{d['id']}/relancer")[0], 202)
        self.travailler()
        self.assertEqual(a.json("GET", f"/api/demandes/{d['id']}")[1]["etat"], "fait")
        self.assertEqual(a.json("POST", f"/api/demandes/{d['id']}/relancer")[0], 409)
        with mock.patch("sys.stderr"):
            d = self.demander(a, pid, "echec")
        self.assertEqual(d["etat"], "echec")
        self.assertIn("code 3", d["raison"])
        self.assertNotIn(str(self.tmp), json.dumps(d))
        d = self.demander(a, pid, "rien")
        self.assertEqual((d["etat"], d["raison"]), ("non_realisable", None))
        self.assertIn("Je ne change rien", d["reponse"])
        self.assertIn("[chemin]", d["reponse"])
        self.assertEqual(a.json("POST", f"/api/demandes/{d['id']}/relancer")[0], 202)
        self.travailler()
        self.assertEqual(self.demander(a, pid, "muet")["etat"], "echec")
        self.assertNotIn(str(self.tmp), d["reponse"])
        with mock.patch("sys.stderr"):
            d = self.demander(a, pid, "deconnecte")
        self.assertEqual(d["etat"], "bloque")
        self.assertIn("auth login", d["raison"])
        self.app.delai_agent_s = 0.5
        debut = time.monotonic()
        with mock.patch("sys.stderr"):
            d = self.demander(a, pid, "lent")
        self.assertLess(time.monotonic() - debut, 15)
        self.assertIn("délai", d["raison"])
        self.assertEqual(len(self.detail(a, pid)["versions"]), 2)

    def test_commande_par_defaut(self):
        self.app.commande_agent = None
        with mock.patch.object(web, "trouver_claude", return_value="/bin/claude"), \
                mock.patch.object(self.app, "etat_agent", return_value={"pret": True}):
            commande = self.app._commande_agent(Path("mcp.json"))
        self.assertEqual(commande[:2], ["/bin/claude", "-p"])
        self.assertIn("--strict-mcp-config", commande)
        self.assertEqual(commande[commande.index("--tools") + 1], "")
        outils = commande[commande.index("--allowedTools") + 1].split(",")
        self.assertTrue(all(o.startswith("mcp__content_factory__") for o in outils), outils)
        self.assertNotRegex(" ".join(commande), r"Bash|Read|Write|WebFetch|approuver|publier|skip-permissions")
        with mock.patch.object(web, "trouver_claude", return_value=None):
            with self.assertRaises(web.Refus):
                self.app._commande_agent(Path("mcp.json"))

    def test_reprise_apres_arret(self):
        a = self.client()
        pid = self.production(a)
        i = self.app.ajouter("alice", pid, "correction", version=1, message="x")
        self.app.sql("update travaux set etat='en_cours' where id=?", i)
        self.app._reprendre()
        self.assertEqual(a.json("GET", f"/api/demandes/{i}")[1]["etat"], "echec")
        with self.assertRaisesRegex(Exception, "utilise déjà"):
            web.Application(self.tmp / "donnees", self.moteur)


class Isolement(Cas):
    """Trois utilisateurs : aucun ne lit ni ne modifie les objets des deux autres."""

    def test_toutes_les_routes(self):
        clients = {u: self.client(u) for u in web.UTILISATEURS}
        objets = {}
        for u, c in clients.items():
            pid = self.production(c, f"Vidéo de {u}", contenu=b"rush de " + u.encode())
            demande = self.demander(c, pid, "rien")["id"]
            export = c.json("POST", f"/api/productions/{pid}/versions/1/exports", {"ratio": "9:16"})[1]["id"]
            self.travailler()
            atelier = self.app.atelier(u)
            publication = atelier.preparer_publication(pid, 1, "yt-1", "Texte", ratio="9:16")["publication_id"]
            atelier.fermer()
            objets[u] = {"prod": pid, "dem": demande, "exp": export, "brut": self.creer(c, "brouillon"),
                         "pub": publication}

        def appels(o):
            p, d, e, b, x = o["prod"], o["dem"], o["exp"], o["brut"], o["pub"]
            return [("GET", f"/api/productions/{p}", None), ("POST", f"/api/productions/{p}/rush", b"x"),
                    ("POST", f"/api/productions/{b}/rush", b"x"), ("POST", f"/api/productions/{b}/montage", {}),
                    ("POST", f"/api/productions/{p}/montage", {}),
                    ("POST", f"/api/productions/{p}/demandes", {"message": "coupe"}),
                    ("GET", f"/api/demandes/{d}", None), ("POST", f"/api/demandes/{d}/relancer", {}),
                    ("POST", f"/api/productions/{p}/revenir", {"version": 1, "version_attendue": 1}),
                    ("POST", f"/api/productions/{p}/valider", {"version": 1}),
                    ("POST", f"/api/productions/{p}/versions/1/apercu", {}),
                    ("GET", f"/api/productions/{p}/versions/1/video", None),
                    ("POST", f"/api/productions/{p}/versions/1/exports", {"ratio": "16:9"}),
                    ("GET", f"/api/exports/{e}", None), ("GET", f"/api/exports/{e}/fichier", None),
                    ("GET", f"/api/productions/{p}/publications/{x}/video", None),
                    ("POST", f"/api/productions/{p}/publications/{x}/decision",
                     {"decision": "approuver", "empreinte": "x"})]

        # La liste couvre chaque route qui désigne un objet : une route ajoutée fait échouer le test.
        for _, motif, nom in web.Gestionnaire.ROUTES:
            if motif.groups:
                self.assertTrue(any(motif.fullmatch(c) for _, c, _ in appels(objets["alice"])), nom)
        avant = self.empreinte()
        essais = 0
        for voleur, c in clients.items():
            for victime, o in objets.items():
                if voleur == victime:
                    continue
                for methode, chemin, corps in appels(o):
                    statut, donnees, _ = c.requete(methode, chemin, corps, entetes={"X-Nom": "a.mp4"})
                    self.assertEqual(statut, 404, f"{voleur} -> {victime} : {methode} {chemin} {donnees}")
                    self.assertNotIn(victime.encode(), donnees)
                    essais += 1
        self.assertEqual(essais, 6 * 17)
        self.assertEqual(self.empreinte(), avant)
        for u, c in clients.items():
            ids = {p["production_id"] for p in c.json("GET", "/api/productions")[1]["productions"]}
            self.assertEqual(ids, {objets[u]["prod"], objets[u]["brut"]})
            self.assertEqual(c.requete("GET", f"/api/productions/{objets[u]['prod']}/versions/1/video")[0], 200)
        # Sans utilisateur choisi : rien.
        anonyme = Client(self.port)
        anonyme.json("GET", "/api/session")
        for methode, chemin, corps in [*appels(objets["alice"]), ("GET", "/api/productions", None),
                                       ("POST", "/api/productions", {"titre": "x"})]:
            self.assertEqual(anonyme.requete(methode, chemin, corps)[0], 401, chemin)
        self.assertEqual(self.empreinte(), avant)


class AccordPublication(Cas):
    """Accord par publication depuis la page, en mode obligatoire, avec le vrai atelier."""

    def setUp(self):
        super().setUp()
        self.a = self.client()
        self.pid = self.production(self.a)
        atelier = self.atelier()
        atelier._commande("workspace.settings", approbation_publication="obligatoire")
        self.pub = atelier.preparer_publication(self.pid, 1, {"integration_id": "yt-1", "network": "youtube"},
                                                "Mon texte", ratio="9:16")["publication_id"]

    def atelier(self):
        atelier = self.app.atelier("alice")
        self.addCleanup(atelier.fermer)
        return atelier

    def affichee(self):
        publications = self.detail(self.a, self.pid)["publications"]
        self.assertEqual([p["publication_id"] for p in publications], [self.pub])
        return publications[0]

    def decider(self, client, decision, empreinte, *, pid=None, pub=None, motif="Texte à revoir", refus_vu=None):
        return client.json("POST", f"/api/productions/{pid or self.pid}/publications/{pub or self.pub}/decision",
                           {"decision": decision, "empreinte": empreinte, "motif": motif, "refus_vu": refus_vu})

    def video(self, client, pid=None):
        return client.requete("GET", f"/api/productions/{pid or self.pid}/publications/{self.pub}/video")

    def depot_bloque(self):
        with self.assertRaises(ContentFactoryError):
            self.atelier().export_termine(self.pid, "9:16")

    def sans_decision(self):
        self.assertEqual(self.atelier().bus.state.all("Approval"), [])
        self.depot_bloque()

    def test_accord_puis_depot_permis(self):
        p = self.affichee()
        self.assertEqual((p["ratio"], p["integration"]["integration_id"], p["texte"], p["mode"], p["date"]),
                         ("9:16", "yt-1", "Mon texte", "draft", None))
        # La vidéo de la publication (9:16), pas la dernière rendue par la page ou par l'atelier (16:9).
        self.atelier().exporter(self.pid, "16:9")
        statut, donnees, _ = self.video(self.a)
        self.assertEqual((statut, hashlib.sha256(donnees).hexdigest()), (200, p["sha256"]))
        self.depot_bloque()
        self.assertEqual(self.decider(self.a, "approuver", p["empreinte"])[0], 200)
        self.assertEqual(self.atelier().export_termine(self.pid, "9:16")["sha256"], p["sha256"])
        self.assertEqual(self.detail(self.a, self.pid)["publications"], [])
        self.assertEqual(self.decider(self.a, "refuser", p["empreinte"])[0], 409)

    def test_refus_puis_depot_bloque(self):
        p = self.affichee()
        self.assertEqual(self.decider(self.a, "refuser", p["empreinte"], motif=" ")[0], 400)
        self.assertEqual(self.decider(self.a, "refuser", p["empreinte"])[0], 200)
        self.depot_bloque()
        decisions = self.atelier().bus.state.all("Approval")
        self.assertEqual([(d["decision"], d["reason"], d["publication_id"]) for d in decisions],
                         [("rejected", "Texte à revoir", self.pub)])
        self.assertEqual(self.affichee()["refus"]["motif"], "Texte à revoir")

    def refuser(self):
        p = self.affichee()
        self.assertEqual(self.decider(self.a, "refuser", p["empreinte"])[0], 200)
        return self.affichee()

    def decisions(self):
        return [d["decision"] for d in self.atelier().bus.state.all("Approval")]

    def test_refus_puis_accord_sur_le_meme_contenu(self):
        p = self.refuser()
        # Un onglet qui n'a pas vu le refus ne le lève pas, et un refus ne se répète pas.
        self.assertEqual(self.decider(self.a, "approuver", p["empreinte"])[0], 409)
        self.assertEqual(self.decider(self.a, "refuser", p["empreinte"], refus_vu=p["refus"]["id"])[0], 409)
        self.depot_bloque()
        statut, objet = self.decider(self.a, "approuver", p["empreinte"], refus_vu=p["refus"]["id"])
        self.assertEqual(statut, 200, objet)
        self.assertEqual(self.atelier().export_termine(self.pid, "9:16")["sha256"], p["sha256"])
        self.assertEqual(self.decisions(), ["rejected", "approved"])
        self.assertEqual(self.detail(self.a, self.pid)["publications"], [])

    def test_refus_sur_production_deja_approuvee_puis_sortie(self):
        self.assertEqual(self.decider(self.a, "approuver", self.affichee()["empreinte"])[0], 200)
        premiere = self.pub
        self.pub = self.atelier().preparer_publication(self.pid, 1, "yt-1", "Autre texte",
                                                       ratio="16:9")["publication_id"]
        self.refuser()
        self.depot_bloque()  # le refus vaut aussi pour la version
        valider = lambda: self.a.json("POST", f"/api/productions/{self.pid}/valider", {"version": 1})
        statut, objet = valider()
        self.assertEqual(statut, 200, objet)
        self.assertEqual(valider()[0], 409)
        self.assertTrue(self.atelier().export_termine(self.pid, "9:16"))
        with self.assertRaisesRegex(ContentFactoryError, "publication de cet export refusée"):
            self.atelier().export_termine(self.pid, "16:9")
        self.assertIsNotNone(self.affichee()["refus"])
        self.assertNotEqual(premiere, self.pub)

    def test_role_sans_droit_ne_leve_pas_un_refus(self):
        self.refuser()
        atelier = self.atelier()
        [membre] = atelier.bus.state.find("Membership", subject="alice")
        for role in ("editor", "publisher"):
            atelier.bus.state.put("Membership", dict(membre, role=role))
            p = self.affichee()  # le refus reste visible
            statut, objet = self.decider(self.a, "approuver", p["empreinte"], refus_vu=p["refus"]["id"])
            self.assertEqual(statut, 400, objet)
            self.assertIn("non autorisé", objet["erreur"])
            self.assertEqual(self.a.json("POST", f"/api/productions/{self.pid}/valider", {"version": 1})[0], 400)
        self.assertEqual(self.decisions(), ["rejected"])
        self.depot_bloque()

    def test_role_sans_droit_refuse(self):
        p = self.affichee()
        atelier = self.atelier()
        [membre] = atelier.bus.state.find("Membership", subject="alice")
        for role in ("editor", "publisher"):
            atelier.bus.state.put("Membership", dict(membre, role=role))
            for decision in ("approuver", "refuser"):
                statut, objet = self.decider(self.a, decision, p["empreinte"])
                self.assertEqual(statut, 400, objet)
                self.assertIn("non autorisé", objet["erreur"])
        self.sans_decision()

    def test_autre_espace_et_autre_production_refuses(self):
        p = self.affichee()
        autre = self.production(self.a, "Autre", contenu=b"autre video")
        b = self.client("bruno")
        chez_bruno = self.creer(b)
        for client, pid, attendu in ((b, self.pid, 404), (b, chez_bruno, 400), (self.a, autre, 400)):
            self.assertEqual(self.video(client, pid)[0], attendu)
            for decision in ("approuver", "refuser"):
                statut, objet = self.decider(client, decision, p["empreinte"], pid=pid)
                self.assertEqual(statut, attendu, objet)
                self.assertIn("introuvable" if attendu == 404 else "publication inconnue", objet["erreur"])
        self.sans_decision()

    def test_texte_change_depuis_l_affichage(self):
        p = self.affichee()
        state = self.atelier().bus.state
        state.put("Publication", dict(state.get("Publication", self.pub), caption="Autre texte"))
        statut, objet = self.decider(self.a, "approuver", p["empreinte"])
        self.assertEqual(statut, 409, objet)
        self.assertIn("a changé", objet["erreur"])
        self.sans_decision()

    def test_video_changee_depuis_l_affichage(self):
        p = self.affichee()
        Path(self.atelier().video_publication(self.pid, self.pub)).write_bytes(b"autre contenu")
        self.assertEqual(self.video(self.a)[0], 409)
        statut, objet = self.decider(self.a, "approuver", p["empreinte"])
        self.assertEqual(statut, 409, objet)
        self.assertIn("vidéo", objet["erreur"])
        self.sans_decision()

    def test_nouvelle_version_depuis_l_affichage(self):
        p = self.affichee()
        self.atelier().corriger(self.pid, [{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}],
                                "coupe", 1)
        self.assertEqual(self.detail(self.a, self.pid)["publications"], [])
        self.assertEqual(self.decider(self.a, "approuver", p["empreinte"])[0], 409)
        self.sans_decision()


class Securite(Cas):
    def test_hote_et_origine(self):
        a = self.client()
        for hote in ("evil.test", f"127.0.0.1.evil.test:{self.port}", f"127.0.0.1:{self.port + 1}", "127.0.0.1", ""):
            self.assertEqual(a.requete("GET", "/api/productions", entetes={"Host": hote})[0], 421, hote)
            self.assertEqual(a.requete("GET", "/", entetes={"Host": hote})[0], 421, hote)
        self.assertEqual(a.requete("GET", "/api/productions", sans=("Host",))[0], 421)
        self.assertEqual(a.requete("GET", "/api/productions", entetes={"Host": f"localhost:{self.port}"})[0], 200)
        for origine in ("http://evil.test", "null", f"https://127.0.0.1:{self.port}",
                        f"http://127.0.0.1:{self.port + 1}", f"http://localhost:{self.port}"):
            for methode in ("POST", "GET"):
                corps = {"titre": "x"} if methode == "POST" else None
                self.assertEqual(a.requete(methode, "/api/productions", corps,
                                           entetes={"Origin": origine})[0], 403, origine)
        self.assertEqual(a.requete("POST", "/api/productions", {"titre": "x"}, sans=("Origin",))[0], 403)
        self.assertEqual(a.json("GET", "/api/productions")[1]["productions"], [])
        self.assertEqual(self.serveur.server_address[0], "127.0.0.1")

    def test_cookie_csrf_et_entetes(self):
        a = self.client()
        _, _, entetes = Client(self.port).requete("GET", "/api/session")
        for attribut in ("HttpOnly", "SameSite=Strict"):
            self.assertIn(attribut, entetes["Set-Cookie"])
        self.assertIn("default-src 'none'", entetes["Content-Security-Policy"])
        self.assertNotIn("unsafe", entetes["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", entetes)
        nom, _, valeur = a.cookie.partition("=")
        charge, _, signature = valeur.partition(".")
        faux = web._b64(json.dumps({"u": "bruno", "s": "x", "e": int(time.time()) + 99}).encode())
        for cookie in (f"{nom}={faux}.{signature}", f"{nom}={charge}.", f"{nom}={charge}.AAAA",
                       f"{nom}={faux}", f"{nom}=\xe9.\xe9", f"{nom}=..", "autre=1"):
            self.assertEqual(a.requete("GET", "/api/productions", entetes={"Cookie": cookie})[0], 401, cookie)
        b = self.client("bruno")
        for jeton in ("", "faux", b.csrf, "\xe9"):
            self.assertEqual(a.requete("POST", "/api/productions", {"titre": "x"},
                                       entetes={"X-CSRF": jeton})[0], 403, jeton)
        self.assertEqual(a.requete("POST", "/api/productions", {"titre": "x"}, sans=("X-CSRF",))[0], 403)
        self.assertEqual(a.json("GET", "/api/productions")[1]["productions"], [])
        with mock.patch.object(web.time, "time", return_value=time.time() + web.SESSION_S + 5):
            self.assertEqual(a.requete("GET", "/api/productions")[0], 401)
        inconnu = Client(self.port).connecter("alice")
        self.assertEqual(inconnu.json("POST", "/api/connexion", {"utilisateur": "root"})[0], 400)

    def test_traversee_de_chemin(self):
        a = self.client()
        pid = self.production(a)
        for chemin in ("/../web.py", "/page/index.html", "/app.js/../../web.py", "//etc/passwd",
                       "/%2e%2e/%2e%2e/etc/passwd", "/api/productions/..%2f..%2fweb/secret",
                       f"/api/productions/{pid}/versions/../video", "/api/exports/../fichier",
                       f"/api/productions/{pid}/versions/99/video", f"/api/productions/{pid}/versions/-1/video"):
            self.assertEqual(a.requete("GET", chemin)[0], 404, chemin)
        neuf = self.creer(a, "../../x")
        self.assertEqual(self.envoyer(a, neuf, b"contenu", "..%2F..%2F..%2Fpwn.mp4")[0], 201)
        self.assertEqual(list(self.tmp.rglob("pwn*")), [])
        noms = [p.name for p in self.app.racine.rglob("originaux/*")]
        self.assertTrue(noms and all(re.fullmatch(r"[0-9a-f]{64}\.mp4", n) for n in noms), noms)
        self.assertEqual(list(self.app.depots.rglob("*.mp4")), [])
        for mauvais in ("x.sh", "x", "x.mp4.exe", ""):
            self.assertEqual(self.envoyer(a, neuf, b"c", mauvais)[0], 415, mauvais)

    def test_envoi_borne(self):
        a = self.client()
        pid = self.creer(a)
        url = f"/api/productions/{pid}/rush"
        self.assertEqual(self.envoyer(a, pid, b"x" * 1001)[0], 413)
        # Annonce énorme sans corps : refusée sans rien lire.
        for longueur, attendu in (("999999999999", 413), ("-1", 411), ("abc", 411), ("1" * 30, 411)):
            statut = a.requete("POST", url, b"", entetes={"X-Nom": "a.mp4", "Content-Length": longueur})[0]
            self.assertEqual(statut, attendu, longueur)
        self.assertEqual(self.envoyer(a, pid, b"")[0], 400)
        self.assertEqual(a.requete("POST", "/api/productions", b"x" * (web.JSON_MAX + 1))[0], 413)
        self.assertEqual(a.requete("POST", "/api/productions", b"[" * 60000)[0], 400)
        # Envoi coupé avant la fin : rien ne reste.
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall((f"POST {url} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                       f"Origin: http://127.0.0.1:{self.port}\r\nCookie: {a.cookie}\r\nX-CSRF: {a.csrf}\r\n"
                       "X-Nom: a.mp4\r\nContent-Length: 500\r\n\r\nabc").encode())
            s.shutdown(socket.SHUT_WR)
            self.assertIn(b"400", s.recv(100))
        self.assertEqual(list(self.app.depots.rglob("*.mp4")), [])
        self.assertEqual(self.detail(a, pid)["production"]["etape"], "draft")

    def test_range(self):
        a = self.client()
        pid = self.production(a)
        url, tout = f"/api/productions/{pid}/versions/1/video", b"MP4 16:9"

        def lire(plage):
            statut, octets, h = a.requete("GET", url, entetes={"Range": plage})
            return statut, octets, h.get("Content-Range")

        self.assertEqual(lire("bytes=0-2"), (206, b"MP4", "bytes 0-2/8"))
        self.assertEqual(lire("bytes=4-"), (206, b"16:9", "bytes 4-7/8"))
        self.assertEqual(lire("bytes=-2"), (206, b":9", "bytes 6-7/8"))
        self.assertEqual(lire("bytes=-999"), (206, tout, "bytes 0-7/8"))
        self.assertEqual(lire("bytes=2-999999999999"), (206, tout[2:], "bytes 2-7/8"))
        for hors in ("bytes=8-", "bytes=999999999-", "bytes=-0"):
            self.assertEqual(lire(hors), (416, b"", "bytes */8"), hors)
        for ignore in ("bytes=5-2", "bytes=-", "bytes=a-b", "bytes=0-1,3-4", "items=0-1",
                       "bytes=" + "9" * 5000 + "-", "bytes=0-1" + ",0-1" * 500):
            self.assertEqual(lire(ignore)[:2], (200, tout), ignore[:30])

    def test_html_et_messages_hostiles(self):
        a = self.client()
        titre = "<img src=x onerror=alert(1)>"
        pid = self.production(a, titre)
        _, octets, h = a.requete("GET", f"/api/productions/{pid}")
        self.assertEqual(h["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(json.loads(octets)["production"]["titre"], titre)
        for mauvais in ("", "  ", "a\x00b", "x" * 2001, 3, "\ud800"):
            self.assertEqual(a.json("POST", f"/api/productions/{pid}/demandes", {"message": mauvais})[0], 400)
        script = (web.PAGE / "app.js").read_text()
        for interdit in (".innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(interdit, script)
        for nom in ("index.html", "app.css", "app.js"):
            self.assertNotRegex((web.PAGE / nom).read_text(), r"(https?:)?//[a-z0-9-]+\.[a-z]{2,}")


class ExportSansMesure(Cas):
    def test_la_page_ne_mesure_pas_un_export_dont_elle_ignore_les_mesures(self):
        a = self.client()
        with mock.patch("content_factory.atelier.mesurer", return_value={}) as mesure:
            pid = self.production(a)
            statut, objet = a.json("POST", f"/api/productions/{pid}/versions/1/exports", {"ratio": "9:16"})
            self.assertEqual(statut, 202, objet)
            self.travailler()
        self.assertEqual(a.json("GET", f"/api/exports/{objet['id']}")[1]["etat"], "fait")
        mesure.assert_not_called()


#: Vrai serveur dans son propre processus, moteur et sonde factices.
SERVEUR = '''
import os, signal, sys, time
from pathlib import Path
from content_factory import atelier, web
from tests.test_atelier import FauxMoteur, sonde
atelier.FfmpegToolchain = lambda: type("S", (), {"probe": staticmethod(sonde)})()
web.MakeMyClip = lambda: FauxMoteur(Path(sys.argv[2]))
if os.environ.get("TEST_SANS_GARDE"):  # pour tester la seconde ligne : la reprise au démarrage
    web._gardee = lambda commande, lien, delai_s: commande
if trace := os.environ.get("TEST_TUER_AVANT_LA_NOTE"):
    def tuer(pid):  # l'agent tourne, son PID n'est pas encore noté
        while not (Path(trace).is_file() and Path(trace).read_text().endswith("}")):
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGKILL)
    web._heure_de_demarrage = tuer
sys.exit(web.main(["--racine", sys.argv[1], "--port", "0"]))
'''


def vivant(pid):
    ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(ps.stdout.strip()) and not ps.stdout.strip().startswith("Z")


def attendre(condition, delai=20):
    fin = time.monotonic() + delai
    while not condition():
        if time.monotonic() > fin:
            raise AssertionError("condition jamais remplie")
        time.sleep(0.05)


class ArretBrutal(Cas):
    """Point 1 : de vrais processus tués."""

    def _tuer_pendant_un_agent(self, *numeros, **reglages):
        a = self.client()
        pid_production = self.production(a)
        self.serveur.shutdown()
        self.app.arreter()
        env = {**os.environ, "CF_AGENT_COMMANDE": self.app.commande_agent, **reglages}
        serveur = subprocess.Popen([sys.executable, "-c", SERVEUR, str(self.tmp / "donnees"),
                                    str(self.tmp / "appels.txt")], env=env, cwd=env["PYTHONPATH"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(serveur.wait)
        self.addCleanup(serveur.kill)
        self.addCleanup(serveur.stdout.close)
        port = int(serveur.stdout.readline().split("127.0.0.1:")[1].split("/")[0])
        client = Client(port).connecter("alice")
        demande = client.json("POST", f"/api/productions/{pid_production}/demandes", {"message": "survivant"})[1]["id"]
        attendre(lambda: self.trace_agent.is_file() and self.trace_agent.read_text().endswith("}"))
        agent = json.loads(self.trace_agent.read_text())["pid"]

        def note() -> bool:
            # Le serveur note le PID après avoir lancé l'agent : le tuer avant ne laisse aucune trace
            # à la reprise, et ce n'est pas le cas testé ici.
            with contextlib.closing(sqlite3.connect(self.tmp / "donnees" / "web" / "travaux.sqlite3")) as base:
                return base.execute("select pid from travaux where id=?", (demande,)).fetchone()[0] == agent

        attendre(note)
        for numero in numeros:
            serveur.send_signal(numero)
        serveur.wait(timeout=15)
        return pid_production, demande, agent

    def _verifier(self, production, demande, agent):
        app = web.Application(self.tmp / "donnees", self.moteur, sonde=sonde)
        self.addCleanup(app.arreter)
        attendre(lambda: not vivant(agent), 5)
        ligne = app.travail("alice", demande, "correction")
        self.assertEqual((ligne["etat"], ligne["raison"]), ("echec", web.INTERROMPU))
        atelier = app.atelier("alice")
        self.addCleanup(atelier.fermer)
        self.assertEqual(len(atelier.lister_versions(production)), 1)
        self.assertTrue(all(d.get("revoked_at") for d in atelier.bus.state.all("Delegation")))
        self.assertEqual(list(app.prive.glob("agent-*")), [])

    def test_sigkill(self):
        production, demande, agent = self._tuer_pendant_un_agent(signal.SIGKILL, TEST_SANS_GARDE="1")
        self.assertTrue(vivant(agent), "l'agent survit au serveur tué : c'est le cas à traiter")
        self._verifier(production, demande, agent)

    def test_sigkill_entre_le_lancement_et_la_note_du_pid(self):
        a = self.client()
        production = self.production(a)
        self.serveur.shutdown()
        self.app.arreter()
        env = {**os.environ, "CF_AGENT_COMMANDE": self.app.commande_agent,
               "TEST_TUER_AVANT_LA_NOTE": str(self.trace_agent)}
        serveur = subprocess.Popen([sys.executable, "-c", SERVEUR, str(self.tmp / "donnees"),
                                    str(self.tmp / "appels.txt")], env=env, cwd=env["PYTHONPATH"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(serveur.wait)
        self.addCleanup(serveur.kill)
        self.addCleanup(serveur.stdout.close)
        port = int(serveur.stdout.readline().split("127.0.0.1:")[1].split("/")[0])
        client = Client(port).connecter("alice")
        demande = client.json("POST", f"/api/productions/{production}/demandes", {"message": "survivant"})[1]["id"]
        self.assertEqual(serveur.wait(timeout=20), -signal.SIGKILL)
        agent = json.loads(self.trace_agent.read_text())["pid"]
        attendre(lambda: not vivant(agent), 5)  # avant tout redémarrage
        with contextlib.closing(sqlite3.connect(self.tmp / "donnees" / "web" / "travaux.sqlite3")) as base:
            self.assertEqual(base.execute("select pid from travaux where id=?", (demande,)).fetchone(), (None,))
        self._verifier(production, demande, agent)

    def test_la_garde_tue_au_delai_sans_le_serveur(self):
        lien_lu, lien_tenu = os.pipe()
        self.addCleanup(os.close, lien_tenu)  # « serveur » vivant mais muet
        debut = time.monotonic()
        garde = subprocess.Popen(web._gardee([sys.executable, "-c", "import time; time.sleep(30)"], lien_lu, 1),
                                 pass_fds=(lien_lu,), start_new_session=True)
        os.close(lien_lu)
        self.addCleanup(garde.wait)
        self.addCleanup(garde.kill)
        self.assertEqual(garde.wait(timeout=10), -signal.SIGKILL)
        self.assertGreaterEqual(time.monotonic() - debut, 1)

    def test_sigterm(self):
        production, demande, agent = self._tuer_pendant_un_agent(signal.SIGTERM)
        attendre(lambda: not vivant(agent), 5)
        self._verifier(production, demande, agent)

    def test_deux_signaux_a_la_suite(self):
        production, demande, agent = self._tuer_pendant_un_agent(signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
        attendre(lambda: not vivant(agent), 5)
        self._verifier(production, demande, agent)

    def test_sighup(self):
        production, demande, agent = self._tuer_pendant_un_agent(signal.SIGHUP)
        attendre(lambda: not vivant(agent), 5)
        self._verifier(production, demande, agent)

    def test_un_pid_reattribue_est_epargne(self):
        paquet = self.tmp / "faux" / "content_factory"
        paquet.mkdir(parents=True)
        (paquet / "__init__.py").touch()
        (paquet / "mcp_serveur.py").write_text("import time; time.sleep(30)")

        def dormir(*arguments, commande=("-c", "import time; time.sleep(30)")):
            p = subprocess.Popen([sys.executable, *commande, *arguments], start_new_session=True,
                                 env={**os.environ, "PYTHONPATH": str(paquet.parent)}, cwd=paquet.parent)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            return p

        serveur_mcp = ("-m", "content_factory.mcp_serveur", "--racine", "/un dossier", "--agent")
        autre, notre = dormir(), dormir()
        orphelin = dormir("agent-page-dem_x", "--outils", "correction", commande=serveur_mcp)
        # Étrangers qui citent le sujet : un autre programme, un autre sujet, un shell.
        etrangers = [dormir("agent-page-dem_x"), dormir("agent-page-dem_xy", commande=serveur_mcp),
                     dormir("python", *serveur_mcp, "agent-page-dem_x"),
                     dormir("/x/python", *serveur_mcp, "agent-page-dem_x")]
        attendre(lambda: all(web._heure_de_demarrage(p.pid) for p in (autre, notre, orphelin, *etrangers)))
        web._tuer_orphelins(autre.pid, "Thu Jan  1 00:00:00 1970", "agent-page-dem_y")
        self.assertIsNone(autre.poll())
        web._tuer_orphelins(notre.pid, web._heure_de_demarrage(notre.pid), "agent-page-dem_y")
        self.assertEqual(notre.wait(5), -signal.SIGKILL)
        web._tuer_orphelins(None, None, "agent-page-dem_x")
        self.assertEqual(orphelin.wait(5), -signal.SIGKILL)
        self.assertEqual([p.poll() for p in (autre, *etrangers)], [None] * 5)


#: CLI ``claude`` factice : ``auth status`` puis un appel ``-p`` en flux JSON.
CLAUDE = '''#!/bin/sh
if [ "$1" = auth ]; then echo "{\\"loggedIn\\": $(cat "$(dirname "$0")/connecte")}"; exit 0; fi
D="$(dirname "$0")"
printf '%s\\n' "$@" > "$D/argv"
ls -A . > "$D/dossier"
env | cut -d= -f1 > "$D/noms"
echo "$CLAUDE_CODE_DISABLE_CLAUDE_MDS$CLAUDE_CODE_DISABLE_AUTO_MEMORY" > "$D/memoire"
cat > /dev/null
echo '{"type":"system","subtype":"init","tools":["mcp__content_factory__lire_montage"]}'
echo '{"type":"result","result":"Je ne peux pas.","permission_denials":[{"tool_name":"Bash"}]}'
'''


class Retours(Cas):
    """Relecture de la PR 31, points 2 à 10."""

    def faux_claude(self, connecte="true"):
        dossier = self.tmp / "Application Support" / "claude dir"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / "claude").write_text(CLAUDE)
        (dossier / "claude").chmod(0o700)
        (dossier / "connecte").write_text(connecte)
        return dossier

    def test_2_une_seule_production(self):
        a = self.client()
        visee, autre = self.production(a, "Visée"), self.production(a, "Autre", contenu=b"autre rush")
        d = self.demander(a, visee, "coupe")
        args = json.loads(self.trace_agent.read_text())["args"]
        self.assertEqual((args["--production"], args["--outils"]), (visee, "correction"))
        self.assertEqual(d["etat"], "fait")
        # Un serveur MCP qui ne bornerait rien : la page le voit après coup.
        d = self.demander(a, visee, f"ailleurs {autre}")
        self.assertEqual(d["etat"], "echec")
        self.assertIn("« Autre »", d["raison"])

    @unittest.skipUnless(web._mcp_disponible(), "serveur MCP (PRD-213) ou paquet « mcp » absent")
    def test_2_le_vrai_serveur_mcp_borne_l_agent(self):
        a = self.client()
        visee, autre = self.production(a, "Visée"), self.production(a, "Autre", contenu=b"autre rush")
        (self.tmp / "agent.py").write_text(AGENT_MCP)
        d = self.demander(a, visee, autre)
        trace = json.loads(self.trace_agent.read_text())
        self.assertEqual((d["etat"], d["resultat"]), ("fait", 2), (d, trace))
        self.assertTrue(set(web.OUTILS_AGENT) <= set(trace["outils"]), trace["outils"])
        self.assertFalse({"publier", "exporter", "creer_production", "importer"} & set(trace["outils"]))
        self.assertTrue(trace["ailleurs"][0] and trace["creer"][0], trace)
        self.assertFalse(trace["ici"][0], trace)
        self.assertEqual(len(self.detail(a, autre)["versions"]), 1)
        self.assertEqual(self.detail(a, visee)["versions"][-1]["resume"], ["Paroles retirées : « bonjour »."])

    def test_3_cli_connexion_mcp_et_postiz(self):
        dossier = self.faux_claude("false")
        a = self.client()
        pid = self.production(a)
        self.app.commande_agent = None
        env = {"CF_CLAUDE": str(dossier / "claude"), "POSTIZ_API_KEY_X": "valeur-d-essai",
               "POSTIZ_URL": "http://localhost:9", "postiz_token": "valeur-d-essai", "CF_POSTIZ_CLE": "valeur-d-essai", "CF_AGENT_MODELE": ""}
        with mock.patch.dict("os.environ", env), mock.patch.object(web, "_mcp_disponible", return_value=True), \
                mock.patch("sys.stderr"):
            d = self.demander(a, pid, "coupe")
            self.assertEqual(d["etat"], "bloque")
            self.assertIn(f"{shlex.quote(str(dossier / 'claude'))} auth login", d["raison"])
            agent = a.json("GET", "/api/productions")[1]["agent"]
            self.assertFalse(agent["pret"])
            self.assertTrue(agent["commande"].endswith(" auth login"))
            (dossier / "connecte").write_text("true")
            a.json("POST", f"/api/demandes/{d['id']}/relancer")
            self.travailler()
        argv = (dossier / "argv").read_text().split("\n")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        noms = (dossier / "noms").read_text().split()
        self.assertFalse([n for n in noms if n.upper().startswith("POSTIZ_")])
        self.assertNotIn("CF_POSTIZ_CLE", noms)
        self.assertFalse([n for n in web._env_mcp() if "POSTIZ" in n.upper()])
        # Point 9 : dossier vide, ni CLAUDE.md ni mémoire.
        self.assertEqual((dossier / "dossier").read_text(), "")
        self.assertEqual((dossier / "memoire").read_text().strip(), "11")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(a.json("GET", f"/api/demandes/{d['id']}")[1]["etat"], "non_realisable")
        self.assertEqual(a.json("GET", f"/api/demandes/{d['id']}")[1]["reponse"], "Je ne peux pas.")
        # Sans le paquet mcp dans l'interpréteur choisi : en attente.
        with mock.patch.dict("os.environ", {**env, "CF_MCP_PYTHON": "/usr/bin/false"}):
            self.assertFalse(web._mcp_disponible())
            etat = self.app.etat_agent(neuf=True)
        self.assertFalse(etat["pret"])
        self.assertIn("mcp", etat["message"])

    def test_3_recherche_de_la_cli(self):
        maison = self.tmp / "maison"
        livree = maison / "Library/Application Support/Claude/claude-code-fixed/a/claude.app/Contents/MacOS/claude"
        livree.parent.mkdir(parents=True)
        livree.write_text("#!/bin/sh\n")
        livree.chmod(0o700)
        vide = {"HOME": str(maison), "PATH": "/nulle-part", "CF_CLAUDE": ""}
        with mock.patch.dict("os.environ", vide), mock.patch.object(web.sys, "platform", "darwin"):
            self.assertEqual(web.trouver_claude(), str(livree))
            self.assertEqual(web.commande_de_connexion(str(livree)),
                             f'"$HOME/{livree.relative_to(maison)}" auth login')
            dossier = self.faux_claude()
            with mock.patch.dict("os.environ", {"PATH": str(dossier)}):
                self.assertEqual(web.trouver_claude(), str(dossier / "claude"))
                self.assertEqual(web.commande_de_connexion(str(dossier / "claude")), "claude auth login")
            with mock.patch.dict("os.environ", {"CF_CLAUDE": str(livree), "PATH": str(dossier)}):
                self.assertEqual(web.trouver_claude(), str(livree))

    def test_3_lancer_sh(self):
        racine = Path(web.__file__).parent.parent
        outils, venv, journal = self.tmp / "outils", self.tmp / "venv", self.tmp / "lancement"
        outils.mkdir()
        faux = self.tmp / "python"
        # Ce « python » note ses appels ; ``-m venv`` crée une copie de lui-même sans le paquet mcp.
        faux.write_text(f'''#!/bin/sh
echo "$0 $*" >> "{journal}"
case "$*" in
  "-m venv "*) mkdir -p "$3/bin"; cp "{faux}" "$3/bin/python" ;;
  "-c import mcp") test -e "{self.tmp}/installe" ;;
  "-m pip install"*) touch "{self.tmp}/installe" ;;
esac
''')
        faux.chmod(0o700)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp), "CF_PYTHON": str(faux), "CF_VENV": str(venv),
               "CF_OUTILS": str(outils)}
        for attendu in (1, 1):  # la seconde fois, rien à installer
            fait = subprocess.run([str(racine / "lancer.sh"), "--port", "1"], env=env, capture_output=True,
                                  text=True, timeout=60)
            self.assertEqual(fait.returncode, 0, fait.stderr)
            appels = journal.read_text()
            self.assertEqual(appels.count("-m pip install"), attendu, appels)
        self.assertIn("mcp==", appels)
        self.assertIn(f"{venv}/bin/python -m content_factory.web --port 1", appels)

    def test_4_restes_effaces_au_demarrage(self):
        self.app.arreter()
        (self.app.depots / "alice" / f"{'0f' * 16}.mp4").write_bytes(b"x")
        (self.app.depots / "alice" / "rush choisi.mp4").write_bytes(b"x")  # pas à nous : gardé
        (self.app.depots / "alice" / "dossier").mkdir()
        (self.app.prive / "agent-abc").mkdir()
        app = web.Application(self.tmp / "donnees", self.moteur, sonde=sonde)
        self.addCleanup(app.arreter)
        self.assertEqual(sorted(p.name for p in app.depots.glob("*/*")), ["dossier", "rush choisi.mp4"])
        self.assertEqual(list(app.prive.glob("agent-*")), [])

    def test_4_un_envoi_en_cours_porte_un_nom_efface_au_demarrage(self):
        vus = []

        def importer(_, production, nom):
            vus.append(nom)
            return {"duree_ms": 1}

        a = self.client()
        with mock.patch.object(web.Atelier, "importer", importer):
            self.assertEqual(self.envoyer(a, self.creer(a), b"x", "Mon Rush.MOV")[0], 201)
        self.assertRegex(vus[0], web._ENVOI)

    def test_panne_ou_demande_impossible(self):
        def flux(outils, **resultat):
            return "\n".join(json.dumps(o) for o in (
                {"type": "system", "subtype": "init", "tools": outils}, {"type": "result", **resultat}))

        a = self.client()
        pid = self.production(a)
        bons = ["mcp__content_factory__corriger"]
        for sortie, etat, texte in (
            (flux(bons, result="Pas de musique ici."), "non_realisable", "Pas de musique ici."),
            (flux(bons, result="Trop de tours.", is_error=True), "echec", "arrêté sans créer"),
            (flux(bons, result="", subtype="error_max_turns"), "echec", "arrêté sans créer"),
            (flux([], result="Je n'ai aucun outil."), "echec", "outils de montage"),
        ):
            with mock.patch.object(self.app, "_lancer_agent", return_value=(0, sortie, "")), mock.patch("sys.stderr"):
                d = self.demander(a, pid, "ajoute une musique")
            self.assertEqual(d["etat"], etat, sortie)
            self.assertIn(texte, d["raison"] or d["reponse"])
        self.assertEqual(len(self.detail(a, pid)["versions"]), 1)

    def test_5_ancien_onglet(self):
        a = self.client()
        pid = self.production(a)
        a.json("POST", "/api/connexion", {"utilisateur": "bruno"})
        for methode, chemin in (("GET", "/api/productions"), ("GET", f"/api/productions/{pid}"),
                                ("POST", "/api/productions")):
            statut, objet = a.json(methode, chemin, entetes={"X-Utilisateur": "alice"})
            self.assertEqual((statut, objet.get("recharger")), (409, True), chemin)
            self.assertNotIn("productions", objet)
        self.assertEqual(a.json("GET", "/api/productions", entetes={"X-Utilisateur": "bruno"})[0], 200)

    @unittest.skipUnless(shutil.which("node"), "node absent")
    def test_6_duree(self):
        ligne = next(l for l in (web.PAGE / "app.js").read_text().splitlines() if l.startswith("const duree"))
        sortie = subprocess.run(["node", "-e", ligne + "console.log([59600, 119600, 61000].map(duree).join('|'))"],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(sortie, "1 min 00 s|2 min 00 s|1 min 01 s")

    def test_6_autres_methodes_et_file_attente(self):
        a = self.client()
        for methode in ("HEAD", "PUT", "OPTIONS", "DELETE", "PATCH", "TRACE", "INCONNUE"):
            statut, octets, h = a.requete(methode, "/")
            self.assertEqual(statut, {"HEAD": 200, "INCONNUE": 501}.get(methode, 405), methode)
            self.assertIn("default-src 'none'", h["Content-Security-Policy"], methode)
            if methode == "HEAD":
                self.assertEqual(octets, b"")
            if methode != "INCONNUE":
                self.assertEqual(a.requete(methode, "/", entetes={"Host": "evil.test"})[0], 421, methode)
                self.assertEqual(a.requete(methode, "/", entetes={"Origin": "http://evil.test"})[0], 403, methode)
        pid = self.production(a)
        statut, octets, h = a.requete("HEAD", f"/api/productions/{pid}/versions/1/video")
        self.assertEqual((statut, octets, h["Content-Length"]), (200, b"", "8"))
        self.assertGreaterEqual(web.Serveur.request_queue_size, 128)

    def test_7_un_agent_lent_ne_bloque_pas_les_rendus(self):
        a, b = self.client(), self.client("bruno")
        pa, pb = self.production(a), self.production(b, contenu=b"rush b")
        self.app.demarrer()
        demande = a.json("POST", f"/api/productions/{pa}/demandes", {"message": "survivant"})[1]["id"]
        attendre(lambda: a.json("GET", f"/api/demandes/{demande}")[1]["etat"] == "en_cours")
        export = b.json("POST", f"/api/productions/{pb}/versions/1/exports", {"ratio": "9:16"})[1]["id"]
        attendre(lambda: b.json("GET", f"/api/exports/{export}")[1]["etat"] == "fait", 6)
        self.assertEqual(a.json("GET", f"/api/demandes/{demande}")[1]["etat"], "en_cours")

    def test_le_travailleur_survit_a_une_base_verrouillee(self):
        a = self.client()
        pid = self.production(a)
        vrai, refus = self.app._finir, []

        def finir(identifiant, etat, **champs):
            if len(refus) < 3:  # « en_cours », puis « fait » et « echec » du second essai
                if etat != "en_cours" or not refus:
                    refus.append(etat)
                    raise sqlite3.OperationalError("database is locked")
            vrai(identifiant, etat, **champs)

        with mock.patch.object(self.app, "_finir", finir), mock.patch("sys.stderr"):
            self.app.demarrer()
            url = f"/api/productions/{pid}/versions/1/exports"
            bloque = a.json("POST", url, {"ratio": "9:16"})[1]["id"]
            attendre(lambda: a.json("GET", f"/api/exports/{bloque}")[1]["etat"] == "echec")
            suivant = a.json("POST", url, {"ratio": "9:16"})[1]["id"]
            attendre(lambda: a.json("GET", f"/api/exports/{suivant}")[1]["etat"] == "fait")
        self.assertEqual(refus, ["en_cours", "fait", "echec"])

    def test_correction_faite_malgre_un_etat_non_ecrit(self):
        a = self.client()
        pid = self.production(a)
        identifiant = self.app.ajouter("alice", pid, "correction", version=1, message="coupe")
        with mock.patch.object(self.app, "_finir", side_effect=[None, sqlite3.OperationalError("x"),
                                                                sqlite3.OperationalError("x")]):
            with self.assertRaises(sqlite3.OperationalError):
                self.app.traiter_un(("correction",))
        self.app.sql("update travaux set etat='en_cours' where id=?", identifiant)
        self.app._solder(("correction",), "Erreur interne : relancez.")
        d = a.json("GET", f"/api/demandes/{identifiant}")[1]
        self.assertEqual((d["etat"], d["resultat"], d["raison"]), ("fait", 2, None))

    def test_agent_arrete_si_son_pid_ne_peut_pas_etre_ecrit(self):
        a = self.client()
        pid = self.production(a)
        vrai, lances = self.app.sql, []

        def sql(requete, *valeurs):
            if requete.startswith("update travaux set pid"):
                lances.append(valeurs[0])
                raise sqlite3.OperationalError("database is locked")
            return vrai(requete, *valeurs)

        with mock.patch.object(self.app, "sql", sql), mock.patch("sys.stderr"):
            self.assertEqual(self.demander(a, pid, "lent")["etat"], "echec")
        self.assertFalse(vivant(lances[0]))

    def test_apercu_hors_de_la_limite_de_file(self):
        a = self.client()
        pid = self.production(a)
        demandes = [a.json("POST", f"/api/productions/{pid}/demandes", {"message": f"coupe {i}"})[1]["id"]
                    for i in range(web.TRAVAUX_EN_ATTENTE_MAX)]
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/demandes", {"message": "de trop"})[0], 429)
        self.app.traiter_un(("correction",))
        premiere = a.json("GET", f"/api/demandes/{demandes[0]}")[1]
        self.assertEqual((premiere["etat"], premiere["resultat"], premiere["raison"]), ("fait", 2, None))
        self.assertEqual(a.json("POST", f"/api/demandes/{demandes[0]}/relancer")[0], 409)
        # File de nouveau pleine : le retour crée bien sa version et ne répond pas « trop de travaux ».
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/demandes", {"message": "encore"})[0], 202)
        statut, objet = a.json("POST", f"/api/productions/{pid}/revenir", {"version": 1, "version_attendue": 2})
        self.assertEqual((statut, objet.get("version")), (201, 3), objet)

    def test_apercus_en_attente_bornes(self):
        a = self.client()
        pid = self.production(a)
        self.demander(a, pid, "coupe")
        maximum = web.TRAVAUX_EN_ATTENTE_MAX
        for courante in range(2, maximum + 8):  # « Revenir » en boucle, sans laisser rendre
            corps = {"version": 1 if courante % 2 == 0 else 2, "version_attendue": courante}
            statut, objet = a.json("POST", f"/api/productions/{pid}/revenir", corps)
            self.assertEqual((statut, objet.get("version")), (201, courante + 1), objet)
        attente = "select count(*) from travaux where sorte='apercu' and etat='en_attente'"
        self.assertEqual(self.app.sql(attente)[0][0], maximum)
        self.assertEqual(a.json("POST", f"/api/productions/{pid}/versions/{courante + 1}/apercu")[0], 429)
        self.assertEqual(self.app.sql(attente)[0][0], maximum)

    def test_pas_de_relance_d_une_correction_deja_faite(self):
        a = self.client()
        pid = self.production(a)
        panne = ContentFactoryError("révocation impossible")
        with mock.patch.object(web.Atelier, "revoquer", side_effect=panne):
            d = self.demander(a, pid, "coupe")
        self.assertEqual((d["etat"], d["resultat"]), ("echec", 2), d)
        self.assertEqual(a.json("POST", f"/api/demandes/{d['id']}/relancer")[0], 409)
        self.travailler()
        self.assertEqual(len(self.detail(a, pid)["versions"]), 2)

    def test_8_textes(self):
        page, script = (web.PAGE / "index.html").read_text(), (web.PAGE / "app.js").read_text()
        self.assertNotIn('$("rush").hidden', script)
        self.assertIn("déjà la dernière version", page)
        self.assertIn('v.auteur === "agent" && v.message', script)
        self.assertIn('non_realisable: "Non réalisable"', script)

    def test_10_la_page_est_dans_le_paquet(self):
        import tomllib
        racine = Path(web.__file__).parent.parent
        donnees = tomllib.loads((racine / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]
        inclus = {p for motif in donnees["content_factory"] for p in (racine / "content_factory").glob(motif)}
        self.assertLessEqual({web.PAGE / n for n, _ in web.STATIQUES.values()}, inclus)


if __name__ == "__main__":
    unittest.main()
