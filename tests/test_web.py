"""Page web locale (PRD-211) : isolement des utilisateurs, contrôles HTTP, travaux et agent."""

import hashlib
import json
import os
import re
import shlex
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from content_factory import web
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
Path(sys.argv[2]).write_text(json.dumps({"message": message, "args": o, "argv": sys.argv}))
if message == "echec":
    print("detail " + o["--racine"], file=sys.stderr); sys.exit(3)
if message == "deconnecte":
    print("Not logged in"); sys.exit(1)
if message == "lent":
    time.sleep(60)
if message == "rien":
    print("Je ne change rien, voir " + o["--racine"] + "/x"); sys.exit(0)
permissions = ("production.transition", "edit.version.commit", "review.comment.add")
atelier = Atelier(Path(o["--racine"]), None, AgentPrincipal(o["--agent"], scopes=permissions,
                  delegation_id=o["--delegation"]), depot=Path(o["--depot"]), workspace_id=o["--workspace"],
                  sonde=lambda p: None)
production = os.environ["CF_PRODUCTION"]
version = atelier.lister_versions(production)[-1]["version"]
atelier.corriger(production, [{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}], message, version)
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
        self.assertEqual(d["etat"], "echec")
        self.assertIn("sans créer de nouvelle version", d["raison"])
        self.assertIn("[chemin]", d["reponse"])
        self.assertNotIn(str(self.tmp), d["reponse"])
        with mock.patch("sys.stderr"):
            d = self.demander(a, pid, "deconnecte")
        self.assertEqual(d["etat"], "bloque")
        self.assertIn("/login", d["raison"])
        self.app.delai_agent_s = 0.5
        debut = time.monotonic()
        with mock.patch("sys.stderr"):
            d = self.demander(a, pid, "lent")
        self.assertLess(time.monotonic() - debut, 15)
        self.assertIn("délai", d["raison"])
        self.assertEqual(len(self.detail(a, pid)["versions"]), 2)

    def test_commande_par_defaut(self):
        self.app.commande_agent = None
        with mock.patch.object(web.shutil, "which", return_value="/bin/claude"), \
                mock.patch.object(web.importlib.util, "find_spec", return_value=object()):
            commande = self.app._commande_agent(Path("mcp.json"))
        self.assertEqual(commande[:2], ["/bin/claude", "-p"])
        self.assertIn("--strict-mcp-config", commande)
        self.assertEqual(commande[commande.index("--tools") + 1], "")
        outils = commande[commande.index("--allowedTools") + 1].split(",")
        self.assertTrue(all(o.startswith("mcp__content_factory__") for o in outils), outils)
        self.assertNotRegex(" ".join(commande), r"Bash|Read|Write|WebFetch|approuver|publier|skip-permissions")
        with mock.patch.object(web.shutil, "which", return_value=None):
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
            objets[u] = {"prod": pid, "dem": demande, "exp": export, "brut": self.creer(c, "brouillon")}

        def appels(o):
            p, d, e, b = o["prod"], o["dem"], o["exp"], o["brut"]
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
                    ("GET", f"/api/exports/{e}", None), ("GET", f"/api/exports/{e}/fichier", None)]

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
        self.assertEqual(essais, 6 * 15)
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


if __name__ == "__main__":
    unittest.main()
