"""Publication Postiz (PLT-873) : règles, requêtes, erreurs, idempotence.

Le transport est injecté : ces tests ne prouvent rien sur une vraie instance
(``python3 -m content_factory.essai_postiz`` le fait).
"""

import hashlib
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

from content_factory.entities import make_entity, new_id, utcnow_iso
from content_factory.errors import InvalidEntity
from content_factory.publication import Livreur, PostizClient, PostizError, client_depuis_env
from tests.test_delegation import DEBUT, HERMES, iso
from tests.test_reserves import Parcours

CLE = "cle-secrete-d-essai"
CONTENU = b"faux export mp4"
SHA = hashlib.sha256(CONTENU).hexdigest()
TEXTE = "Épisode 12 & la suite"


def post(cree_le, **champs):
    """Un élément de ``GET /posts``, identifiant ``cuid`` daté."""
    nombre, texte = int(cree_le * 1000), ""
    while nombre:
        nombre, reste = divmod(nombre, 36)
        texte = "0123456789abcdefghijklmnopqrstuvwxyz"[reste] + texte
    return {"id": f"c{texte}{'0' * 16}", "integration": {"id": "int-1"}, "state": "DRAFT",
            "publishDate": iso(cree_le), "content": "<p>Épisode 12 &amp; la suite</p>", **champs}


class Transport:
    """Réponses programmées, appels notés. ``reponses[(méthode, route)]``."""

    def __init__(self):
        self.appels = []
        self.reponses = {
            ("POST", "/upload"): (200, {"id": "m1", "path": "https://postiz.example/uploads/m1.mp4"}),
            ("POST", "/posts"): (201, [{"postId": "post-1", "integration": "int-1"}]),
            ("GET", "/posts"): (200, {"posts": []}),
        }

    def __call__(self, methode, url, entetes, corps, delai):
        route = url.split("/public/v1", 1)[1].split("?")[0]
        self.appels.append((methode, route, entetes, corps))
        reponse = self.reponses[methode, route]
        if isinstance(reponse, BaseException):
            raise reponse
        return reponse[0], json.dumps(reponse[1]).encode()

    def nombre(self, methode="POST", route="/posts"):
        return sum(1 for m, r, _, _ in self.appels if (m, r) == (methode, route))


class Base(Parcours):
    def setUp(self):
        super().setUp()
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.export = Path(dossier.name) / "export.mp4"
        self.export.write_bytes(CONTENU)
        self.version = self.deposer()
        self.rendu(self.version, SHA)
        self.transport = Transport()
        client = PostizClient("https://postiz.example/api/public/v1", CLE, transport=self.transport)
        self.livreur = Livreur(self.bus, lambda _: self.export, lambda _: client)

    def rendu(self, version, sha):
        """Comme l'atelier : tâche ``render`` terminée, empreinte et version en sortie."""
        tache = self.ok("alice", "task.enqueue", {"production_id": self.production, "kind": "render"})["task_id"]
        self.ok("alice", "task.complete", {"task_id": tache, "output_refs": [{
            "bucket": "exports", "key": f"exports/{self.espace}/{self.production}/v.mp4",
            "sha256": sha, "edit_version_id": version}]})

    def preparer(self, **champs):
        return self.ok("alice", "publication.enqueue", {
            "production_id": self.production, "edit_version_id": self.version, "caption": TEXTE,
            "target": {"integration_id": "int-1", "network": "youtube", "settings": {"title": "essai"}},
            "export_sha256": SHA, **champs})["publication_id"]

    def publier(self, publication, qui="alice"):
        return self.ok(qui, "publication.publish", {"production_id": self.production, "publication_id": publication})

    def agent(self):
        delegation = make_entity(
            "Delegation", id=new_id("Delegation"), workspace_id=self.espace, delegator="alice", agent=HERMES,
            permissions=["publication.publish", "approval.decide", "workspace.settings", "publication.debloquer"],
            expires_at=iso(DEBUT + 3600), created_at=iso(DEBUT))
        self.state.put("Delegation", delegation)
        return self.hermes(delegation["id"])

    def lue(self, publication):
        return self.state.get("Publication", publication)

    def etape(self):
        return self.state.get("Production", self.production)["stage"]


class TestRegles(Base):
    def test_facultative_un_agent_publie_et_l_audit_le_dit(self):
        publication = self.preparer()
        self.assertTrue(self.publier(publication, self.agent())["sans_approbation"])
        self.assertIs(True, self.audit.events[-1]["payload"]["sans_approbation"])
        self.assertEqual("queued", self.lue(publication)["state"])
        self.assertEqual([], self.transport.appels)  # la commande n'envoie rien

    def test_un_agent_ne_fabrique_ni_approbation_ni_reglage(self):
        agent, publication = self.agent(), self.preparer()
        for kind, charge in (
                ("approval.decide", {"production_id": self.production, "edit_version_id": self.version,
                                     "decision": "approved", "publication_id": publication}),
                ("workspace.settings", {"approbation_publication": "facultative"}),
                ("publication.debloquer", {"production_id": self.production, "publication_id": publication})):
            with self.subTest(kind=kind):
                self.refuse("décision humaine", agent, kind, charge)

    def test_reglage_par_un_owner_seulement(self):
        self.imposer_approbation()
        self.refuse("non autorisé", "bob", "workspace.settings", {"approbation_publication": "facultative"})
        self.ok("alice", "workspace.settings", {"approbation_publication": "facultative"})
        self.publier(self.preparer(), self.agent())

    def test_une_version_rejetee_n_est_pas_publiable(self):
        publication = self.preparer()
        self.decider(self.version, "rejected")
        for qui in ("alice", self.agent()):
            self.refuse("rejetée", qui, "publication.publish",
                        {"production_id": self.production, "publication_id": publication})

    def test_obligatoire_l_approbation_couvre_le_contenu_exact(self):
        self.imposer_approbation()
        publication, autre = self.preparer(), self.preparer()
        self.decider(self.version)  # la version seule ne suffit pas
        self.avancer("review", "approved")
        charge = {"production_id": self.production, "publication_id": publication}
        self.refuse("contenu exact", "alice", "publication.publish", charge)
        self.ok("carol", "approval.decide", {**charge, "edit_version_id": self.version, "decision": "approved"})
        self.refuse("contenu exact", "alice", "publication.publish", {**charge, "publication_id": autre})
        approuvee = self.lue(publication)
        self.rendu(self.version, "0" * 64)
        for champ, valeur in (("caption", "autre"), ("target", {"integration_id": "int-2"}),
                              ("export_sha256", "0" * 64), ("date", "2027-01-01T00:00:00Z"), ("mode", "now")):
            with self.subTest(champ=champ):
                self.state.put("Publication", dict(approuvee, **{champ: valeur}))
                self.refuse("contenu exact", "alice", "publication.publish", charge)
        self.state.put("Publication", approuvee)
        self.assertFalse(self.publier(publication)["sans_approbation"])
        # Modifiée en base après la mise en file : le livreur refuse aussi.
        self.state.put("Publication", dict(self.lue(publication), caption="autre"))
        self.assertEqual("failed", self.livreur.livrer(publication)["state"])
        self.assertEqual([], self.transport.appels)

    def test_rejet_entre_la_mise_en_file_et_l_envoi(self):
        publication = self.preparer()
        self.publier(publication)
        self.decider(self.version, "rejected")
        self.assertEqual("failed", self.livreur.livrer(publication)["state"])
        self.assertEqual([], self.transport.appels)


class TestEnvoi(Base):
    def en_file(self, **champs):
        publication = self.preparer(**champs)
        self.publier(publication)
        return publication

    def test_brouillon_par_defaut_requete_et_double_appel(self):
        publication = self.en_file()
        for _ in range(2):
            self.assertEqual("sent_draft", self.livreur.livrer(publication)["state"])
        self.assertEqual(1, self.transport.nombre())
        _, _, entetes, corps = self.transport.appels[-1]
        charge = json.loads(corps)
        self.assertEqual(CLE, entetes["Authorization"])
        self.assertEqual("draft", charge["type"])
        self.assertEqual({"title": "essai", "__type": "youtube"}, charge["posts"][0]["settings"])
        self.assertEqual({"content": TEXTE, "image": [{"id": "m1", "path": "https://postiz.example/uploads/m1.mp4"}]},
                         charge["posts"][0]["value"][0])
        self.assertIn(CONTENU, self.transport.appels[0][3])
        self.assertNotEqual("published", self.etape())

    def test_programmation_clot_la_production(self):
        publication = self.en_file(mode="schedule", date="2027-01-01T09:00:00Z")
        self.assertEqual("scheduled", self.livreur.livrer(publication)["state"])
        self.assertEqual("published", self.etape())

    def test_refus_definitif_et_temporaire(self):
        publication = self.en_file()
        self.transport.reponses["POST", "/posts"] = (401, {"msg": CLE})
        resultat = self.livreur.livrer(publication)
        self.assertEqual("failed", resultat["state"])
        self.assertNotIn(CLE, json.dumps([resultat, self.audit.events]))
        self.publier(publication)
        self.transport.reponses["POST", "/posts"] = (429, {})
        for attendu in ("queued",) * 4 + ("failed",):
            self.assertEqual(attendu, self.livreur.livrer(publication)["state"])

    def test_reponse_perdue_le_post_existe(self):
        publication = self.en_file(date="2027-01-01T09:00:00Z")
        self.transport.reponses["POST", "/posts"] = TimeoutError()
        trouve = post(DEBUT + 1, publishDate="2027-01-01T09:00:00.000Z")
        self.transport.reponses["GET", "/posts"] = (200, {"posts": [trouve]})
        resultat = self.livreur.livrer(publication)
        self.assertEqual(("sent_draft", trouve["id"]), (resultat["state"], resultat["external_post_id"]))
        self.assertEqual(1, self.transport.nombre())

    def test_dans_le_doute_aucun_nouvel_envoi(self):
        for panne in (TimeoutError(), (500, {}), (201, {"inattendu": True})):
            with self.subTest(panne=panne):
                publication = self.en_file()
                self.transport.reponses["POST", "/posts"] = panne
                avant = self.transport.nombre()
                for _ in range(3):
                    self.assertEqual("uncertain", self.livreur.livrer(publication)["state"])
                self.assertEqual(avant + 1, self.transport.nombre())
                self.refuse("déjà en état", "alice", "publication.publish",
                            {"production_id": self.production, "publication_id": publication})
                self.ok("alice", "publication.debloquer",
                        {"production_id": self.production, "publication_id": publication})
                self.assertEqual("failed", self.lue(publication)["state"])

    def test_coupure_apres_envoi_avant_enregistrement(self):
        publication = self.en_file()
        self.state.put("Publication", dict(self.lue(publication), state="sending", sent_at=iso(DEBUT)))
        charge = {"production_id": self.production, "publication_id": publication}
        self.assertEqual("sending", self.livreur.livrer(publication)["state"])
        self.refuse("rien à débloquer", "alice", "publication.debloquer", charge)
        self.maintenant = DEBUT + 16 * 60
        self.assertEqual("uncertain", self.livreur.livrer(publication)["state"])
        self.ok("alice", "publication.debloquer", charge)
        self.assertEqual(0, self.transport.nombre())

    def test_connexion_refusee_repasse_en_file(self):
        publication = self.en_file()
        self.transport.reponses["POST", "/posts"] = urllib.error.URLError(ConnectionRefusedError())
        self.assertEqual("queued", self.livreur.livrer(publication)["state"])

    def test_export_different_de_l_empreinte(self):
        publication = self.en_file()
        self.export.write_bytes(b"autre rendu")
        self.assertEqual("failed", self.livreur.livrer(publication)["state"])
        self.assertEqual([], self.transport.appels)

    def test_sans_cle_la_publication_attend(self):
        publication = self.en_file()
        self.livreur.client_pour = lambda _: None
        resultat = self.livreur.livrer(publication)
        self.assertEqual(("queued", "en attente de configuration Postiz"), (resultat["state"], resultat["error"]))


class TestRelecture(Base):
    """Les points de la relecture de #25, un test chacun."""

    def charge(self, publication):
        return {"production_id": self.production, "publication_id": publication}

    def decision(self, publication, valeur):
        self.ok("carol", "approval.decide", {**self.charge(publication), "edit_version_id": self.version,
                                             "decision": valeur})

    def test_1_approuver_a_ne_leve_pas_le_refus_de_b(self):
        a, b = self.preparer(), self.preparer(caption="texte refusé")
        self.decision(b, "rejected")
        self.decision(a, "approved")
        copie = self.preparer(caption="texte refusé")
        for publication in (b, copie):
            self.refuse("depuis le refus", self.agent(), "publication.publish", self.charge(publication))
        self.publier(a)
        self.decision(b, "approved")
        self.publier(b)

    def test_1_le_refus_ignore_date_et_mode_pas_l_approbation(self):
        b = self.preparer(caption="Texte refusé")
        self.decision(b, "rejected")
        self.decision(self.preparer(caption="autre"), "approved")
        for champs in ({"mode": "now"}, {"date": "2027-01-01T00:00:00Z"},
                       {"caption": "  texte   REFUSÉ "}, {"caption": "Texte\u00a0refuse\u0301"},
                       {"target": {"integration_id": "int-1", "settings": {"title": "autre"}}}):
            with self.subTest(champs=champs):
                copie = self.preparer(**{"caption": "Texte refusé", **champs})
                self.refuse("depuis le refus", self.agent(), "publication.publish", self.charge(copie))
        # Réécrit, ou destiné à un autre compte : nouveau contenu.
        self.publier(self.preparer(caption="texte entièrement réécrit"))
        self.publier(self.preparer(caption="Texte refusé", target={"integration_id": "int-2"}))
        # Approuver une variante ne lève le refus que pour ce contenu exact.
        now, date = self.preparer(caption="Texte refusé", mode="now"), self.preparer(
            caption="Texte refusé", date="2027-01-01T00:00:00Z")
        self.decision(now, "approved")
        self.publier(now)
        for publication in (b, date):
            self.refuse("depuis le refus", "alice", "publication.publish", self.charge(publication))

    def test_2_le_rapprochement_n_adopte_que_le_post_de_cet_envoi(self):
        for mode, leurre in (
                ("draft", post(DEBUT - 3600, publishDate=iso(DEBUT))),
                ("draft", post(DEBUT + 1, state="PUBLISHED")),
                ("draft", post(DEBUT + 1, publishDate=iso(DEBUT - 3600))),
                ("draft", post(DEBUT + 1, id="vieux-brouillon")),
                ("now", post(DEBUT + 1, state="QUEUE")),
                ("now", post(DEBUT + 1, state="ERROR"))):
            with self.subTest(mode=mode, leurre=leurre):
                publication = self.preparer(mode=mode)
                self.publier(publication)
                self.transport.reponses["POST", "/posts"] = TimeoutError()
                self.transport.reponses["GET", "/posts"] = (200, {"posts": [leurre]})
                self.assertEqual("uncertain", self.livreur.livrer(publication)["state"])
                self.assertNotEqual("published", self.etape())

    def test_3_debloquer_refuse_un_envoi_en_cours(self):
        publication, base = self.preparer(), self.transport

        def pendant(methode, url, *reste):
            if url.endswith("/posts") and methode == "POST":
                self.refuse("rien à débloquer", "alice", "publication.debloquer", self.charge(publication))
            return base(methode, url, *reste)

        client = PostizClient("https://postiz.example/public/v1", CLE, transport=pendant)
        self.livreur.client_pour = lambda _: client
        self.publier(publication)
        self.assertEqual("sent_draft", self.livreur.livrer(publication)["state"])

    def test_4_une_publication_fautive_n_arrete_pas_la_file(self):
        mauvaise, bonne = self.preparer(), self.preparer()
        self.publier(mauvaise)
        self.publier(bonne)
        bon = self.livreur.client_pour(self.espace)
        clients = iter([lambda: PostizClient("https://postiz.example/public/v1", "cle\n"), lambda: bon])
        self.livreur.client_pour = lambda _: next(clients)()
        self.assertEqual(["failed", "sent_draft"], [p["state"] for p in self.livreur.livrer_en_attente()])

    def test_4_reponses_inattendues(self):
        for route, reponse, etat in (
                ("/upload", (200, {"id": {"a": 1}, "path": ["x"]}), "queued"),
                ("/posts", (201, [{"postId": None}]), "uncertain"),
                ("/posts", RecursionError(), "uncertain")):
            with self.subTest(route=route, reponse=reponse):
                self.setUp()
                publication = self.preparer()
                self.publier(publication)
                self.transport.reponses["POST", route] = reponse
                self.transport.reponses["GET", "/posts"] = (200, {"posts": ["x"]})
                self.assertIn(self.livreur.livrer(publication)["state"], (etat, "failed"))
        profond = PostizClient("https://postiz.example/public/v1", CLE, transport=lambda *a: (200, b"[" * 200_000))
        with self.assertRaises(PostizError):
            profond.integrations()

    def test_5_l_export_doit_venir_d_un_rendu_de_la_version(self):
        for sha in ("0" * 64, SHA):
            if sha == SHA:  # rendu de l'ancienne version seulement
                self.version = self.deposer()
            self.refuse("export inconnu", self.agent(), "publication.publish",
                        self.charge(self.preparer(export_sha256=sha)))

    def test_6_tout_est_revu_avant_l_envoi(self):
        def revoquer():
            delegation = self.state.all("Delegation")[-1]["id"]
            self.ok("alice", "delegation.revoke", {"delegation_id": delegation})

        def echouer():
            self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": "failed"})

        for changement in (revoquer, echouer, self.imposer_approbation):
            with self.subTest(changement=changement.__name__):
                self.setUp()
                publication = self.preparer()
                self.publier(publication, self.agent())
                changement()
                self.assertEqual("failed", self.livreur.livrer(publication)["state"])
                self.assertEqual([], self.transport.appels)

    def test_7_reponse_bornee_url_stricte_et_refus_identique(self):
        for reponse in (b" " * 1_000_001 + b"[]",):
            client = PostizClient("https://postiz.example/public/v1", CLE, transport=lambda *a: (200, reponse))
            with self.assertRaises(PostizError):
                client.integrations()
        for url in ("https://postiz.example:abc/public/v1", "https://postiz.example:99999/public/v1",
                    "https://postiz.example:0/", "http://127.0.0.1\\@evil.example/",
                    "http://127.0.0.1%2f@evil/", "http://127.0.0.1 .evil/x"):
            with self.subTest(url=url), self.assertRaises(InvalidEntity):
                PostizClient(url, CLE)
        publication, erreurs = self.preparer(), []
        for _ in range(2):
            erreurs.append(self.refuse("aucune délégation", self.hermes("deleg_" + "0" * 32),
                                       "publication.publish", self.charge(publication)).error)
            self.imposer_approbation()
        self.assertEqual(*erreurs)


class TestConfiguration(unittest.TestCase):
    def test_une_cle_par_workspace(self):
        a, b, c = (new_id("Workspace") for _ in range(3))
        env = {"POSTIZ_URL": "https://postiz.example/api/public/v1",
               f"POSTIZ_API_KEY_{a}": "cle-a", f"POSTIZ_API_KEY_{b}": "cle-b", "POSTIZ_API_KEY": "commune"}
        self.assertEqual(["cle-a", "cle-b"], [client_depuis_env(w, env)._cle for w in (a, b)])
        self.assertIsNone(client_depuis_env(c, env))
        self.assertIsNone(client_depuis_env(a, {}))

    def test_url_et_cle(self):
        PostizClient("http://127.0.0.1:3000/public/v1", CLE)
        PostizClient("http://postiz.interne:5000/api/public/v1", CLE, hote_http="postiz.interne")
        for url in ("http://postiz.example/public/v1", "http://localhost:3000/public/v1", "ftp://127.0.0.1/",
                    "http://127.0.0.1.example.org/", "https://u:p@postiz.example/public/v1"):
            with self.subTest(url=url), self.assertRaises(InvalidEntity):
                PostizClient(url, CLE, hote_http="postiz.interne")
        with self.assertRaises(InvalidEntity) as erreur:
            PostizClient("https://postiz.example/public/v1", CLE + "\n")
        self.assertNotIn(CLE, str(erreur.exception))
