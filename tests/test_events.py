"""Événements de workflow et webhooks sortants (PRD-212).

L'événement est la trace de coordination (l'agent qui suit l'avancement) ;
le webhook est la même trace poussée vers l'extérieur, signée.
"""

import json
import time
import unittest

from content_factory.errors import InvalidRequest
from content_factory.events import (SIGNATURE_HEADER, EventBus, HttpDeliverer,
                                    RecordingDeliverer, Webhook, sign, validate_webhook_url,
                                    verify)


def resolveur_public(host):
    """Résolveur de test : une adresse publique (documentation exclue)."""
    return ["93.184.216.34"]


class TestEventBus(unittest.TestCase):
    def setUp(self):
        self.deliverer = RecordingDeliverer()
        self.bus = EventBus(deliverer=self.deliverer, resolver=resolveur_public)

    def _publier(self, type_evenement="production.created", workspace_id="ws_1"):
        return self.bus.publish(type_evenement, workspace_id=workspace_id,
                                payload={"production_id": "prod_1"}, event_id="evt_1",
                                at="2026-12-21T10:00:00.000Z")

    def test_un_evenement_est_historise(self):
        evenement = self._publier()
        self.assertEqual("production.created", evenement.type)
        self.assertEqual([evenement], self.bus.events())

    def test_un_type_inconnu_est_refuse(self):
        with self.assertRaises(ValueError):
            self.bus.publish("pas.un.type", workspace_id="ws_1", payload={}, event_id="e",
                             at="2026-12-21T10:00:00.000Z")

    def test_les_evenements_sont_filtres_par_workspace(self):
        self._publier(workspace_id="ws_1")
        self.bus.publish("task.enqueued", workspace_id="ws_2", payload={}, event_id="evt_2",
                         at="2026-12-21T10:01:00.000Z")
        self.assertEqual(1, len(self.bus.events("ws_1")))
        self.assertEqual(2, len(self.bus.events()))

    def test_les_evenements_sont_filtres_par_type(self):
        self._publier("task.enqueued")
        self._publier("production.created")
        self.assertEqual(1, len(self.bus.events(type_evenement="task.enqueued")))

    def test_un_evenement_est_retrouve_par_son_identifiant(self):
        self._publier()
        self.assertIsNotNone(self.bus.get("evt_1"))
        self.assertIsNone(self.bus.get("evt_inexistant"))

    def test_un_webhook_interesse_recoit_l_evenement(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          events=("production.created",), secret=b"secret-de-test-32-octets-minimum")
        self.bus.subscribe(webhook)
        self._publier()
        self.assertEqual(1, len(self.deliverer.deliveries))

    def test_un_webhook_non_interesse_ne_reçoit_rien(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          events=("task.enqueued",), secret=b"secret-de-test-32-octets-minimum")
        self.bus.subscribe(webhook)
        self._publier("production.created")
        self.assertEqual([], self.deliverer.deliveries)

    def test_un_webhook_d_un_autre_workspace_ne_reçoit_rien(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_2",
                          secret=b"secret-de-test-32-octets-minimum")
        self.bus.subscribe(webhook)
        self._publier("production.created", workspace_id="ws_1")
        self.assertEqual([], self.deliverer.deliveries)

    def test_le_desabonnement_arrete_la_livraison(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.bus.subscribe(webhook)
        self.bus.unsubscribe("wh_1")
        self._publier()
        self.assertEqual([], self.deliverer.deliveries)

    def test_le_corpus_envoye_est_du_json_et_la_signature_est_verifiable(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.bus.subscribe(webhook)
        self._publier()
        _, evenement, corps, signature = self.deliverer.deliveries[0]
        charge = json.loads(corps)
        self.assertEqual("evt_1", charge["id"])
        self.assertTrue(verify(webhook.secret, corps.decode(), signature))


class TestHttpDeliverer(unittest.TestCase):
    def setUp(self):
        self.bus = EventBus()
        self.evenement = self.bus.publish("task.completed", workspace_id="ws_1",
                                           payload={"task_id": "task_1"}, event_id="evt_1",
                                           at="2026-12-21T10:00:00.000Z")

    def test_une_livraison_reussie_est_signee(self):
        captures: list[tuple[str, bytes, dict]] = []

        def post(url, corps, entetes):
            captures.append((url, corps, entetes))
            return 204, ""

        livreur = HttpDeliverer(post=post, backoff=0, resolver=resolveur_public)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        url, corps, entetes = captures[0]
        self.assertEqual("https://exemple.test/hook", url)
        self.assertRegex(entetes[SIGNATURE_HEADER], r"^t=\d+,v1=[0-9a-f]{64}$")
        self.assertTrue(verify(webhook.secret, corps.decode(), entetes[SIGNATURE_HEADER]))
        self.assertTrue(livreur.deliveries[0].ok)

    def test_un_echec_http_est_repris(self):
        appels: list[int] = []

        def post(url, corps, entetes):
            appels.append(1)
            return (500, "boom") if len(appels) < 3 else (204, "")

        livreur = HttpDeliverer(post=post, max_attempts=3, backoff=0, resolver=resolveur_public)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        self.assertEqual(3, len(appels))

    def test_un_echec_definitif_est_consigne(self):
        def post(url, corps, entetes):
            return 500, "boom"

        livreur = HttpDeliverer(post=post, max_attempts=2, backoff=0, resolver=resolveur_public)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertFalse(livreur.deliver(webhook, self.evenement))
        self.assertFalse(livreur.deliveries[0].ok)
        self.assertIn("500", livreur.deliveries[0].error)

    def test_une_erreur_reseau_est_reprise(self):
        appels: list[int] = []

        def post(url, corps, entetes):
            appels.append(1)
            if len(appels) == 1:
                raise OSError("réseau indisponible")
            return 200, "ok"

        livreur = HttpDeliverer(post=post, max_attempts=3, backoff=0, resolver=resolveur_public)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        self.assertEqual(2, len(appels))


class TestSignature(unittest.TestCase):
    SECRET = b"secret-de-test-32-octets-minimum"

    def test_une_signature_fabriquee_ne_pas_valider(self):
        self.assertTrue(verify(self.SECRET, "corps", sign(self.SECRET, "corps")))
        self.assertFalse(verify(self.SECRET, "corps", sign(self.SECRET, "autre")))

    def test_un_secret_vide_refuse_toute_signature(self):
        with self.assertRaises(InvalidRequest):
            sign(b"", "corps")
        self.assertFalse(verify(b"", "corps", sign(self.SECRET, "corps")))

    def test_une_signature_hors_fenetre_est_refusee(self):
        ancienne = sign(self.SECRET, "corps", timestamp=int(time.time()) - 3600)
        self.assertFalse(verify(self.SECRET, "corps", ancienne))

    def test_l_horodatage_est_couvert_par_la_signature(self):
        signature = sign(self.SECRET, "corps", timestamp=1000)
        falsifiee = signature.replace("t=1000", f"t={int(time.time())}")
        self.assertFalse(verify(self.SECRET, "corps", falsifiee))

    def test_un_rejeu_dans_la_fenetre_est_refuse_avec_le_cache(self):
        vues: set[str] = set()
        signature = sign(self.SECRET, "corps")
        self.assertTrue(verify(self.SECRET, "corps", signature, seen=vues))
        self.assertFalse(verify(self.SECRET, "corps", signature, seen=vues))

    def test_un_en_tete_mal_forme_est_refuse(self):
        for entete in ("", "sha256=abc", "t=x,v1=abc", "t=1,v1=é", None):
            with self.subTest(entete=entete):
                self.assertFalse(verify(self.SECRET, "corps", entete))

    def test_le_secret_n_apparait_pas_dans_repr(self):
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=self.SECRET)
        self.assertNotIn("secret-de-test", repr(webhook))


class TestProtectionSsrf(unittest.TestCase):
    def test_les_urls_dangereuses_sont_refusees(self):
        for url in ("http://exemple.test/hook", "file:///etc/passwd", "ftp://exemple.test/",
                    "https://127.0.0.1/hook", "https://169.254.169.254/latest/meta-data",
                    "https://10.96.0.1/", "https://192.168.1.10/", "https://[::1]/",
                    "https://[::ffff:127.0.0.1]/", "https://[fe80::1]/", "https://0.0.0.0/",
                    "https://localhost/hook", "https://api.localhost/",
                    "https://user:pass@exemple.test/", "https:///sans-hote", "https://exemple.test:99999/"):
            with self.subTest(url=url), self.assertRaises(InvalidRequest):
                validate_webhook_url(url, resolver=resolveur_public)

    def test_un_hote_invalide_ou_nat64_est_refuse_sans_erreur_brute(self):
        with self.assertRaises(InvalidRequest):
            validate_webhook_url("https://" + "a" * 70 + ".com/")  # résolveur système
        with self.assertRaises(InvalidRequest):
            validate_webhook_url("https://[64:ff9b::a9fe:a9fe]/")

        def resolveur_casse(host):
            raise UnicodeError("label too long")
        with self.assertRaises(InvalidRequest):
            validate_webhook_url("https://exemple.test/", resolver=resolveur_casse)

    def test_un_webhook_ne_change_pas_de_workspace_et_ses_types_sont_connus(self):
        bus = EventBus(resolver=resolveur_public)
        bus.subscribe(Webhook(id="wh", url="https://exemple.test/", workspace_id="ws_1",
                              secret=b"s" * 32))
        with self.assertRaises(InvalidRequest):
            bus.subscribe(Webhook(id="wh", url="https://exemple.test/", workspace_id="ws_2",
                                  secret=b"t" * 32))
        for types in ("production.created", ("pas.un.type",)):
            with self.subTest(types=types), self.assertRaises(InvalidRequest):
                bus.subscribe(Webhook(id="wh2", url="https://exemple.test/", workspace_id="ws_1",
                                      events=types, secret=b"s" * 32))

    def test_un_nom_resolu_vers_une_ip_privee_est_refuse(self):
        for adresses in (["10.0.0.5"], ["93.184.216.34", "127.0.0.1"], ["169.254.169.254"], []):
            with self.subTest(adresses=adresses), self.assertRaises(InvalidRequest):
                validate_webhook_url("https://interne.exemple.test/", resolver=lambda h: adresses)

    def test_une_url_publique_est_acceptee(self):
        self.assertEqual("https://exemple.test/hook",
                         validate_webhook_url("https://exemple.test/hook", resolver=resolveur_public))

    def test_l_abonnement_refuse_une_url_interne_et_un_secret_court(self):
        bus = EventBus(resolver=lambda h: ["10.0.0.5"])
        with self.assertRaises(InvalidRequest):
            bus.subscribe(Webhook(id="wh", url="https://interne.test/", workspace_id="ws_1",
                                  secret=b"x" * 32))
        bus = EventBus(resolver=resolveur_public)
        with self.assertRaises(InvalidRequest):
            bus.subscribe(Webhook(id="wh", url="https://exemple.test/", workspace_id="ws_1",
                                  secret=b"court"))

    def test_la_livraison_revalide_l_url_rebinding(self):
        appels: list[str] = []

        def post(url, corps, entetes):
            appels.append(url)
            return 204, ""

        bus = EventBus()
        evenement = bus.publish("task.completed", workspace_id="ws_1", payload={},
                                event_id="evt_1", at="2026-12-21T10:00:00.000Z")
        livreur = HttpDeliverer(post=post, backoff=0, resolver=lambda h: ["127.0.0.1"])
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"s" * 32)
        self.assertFalse(livreur.deliver(webhook, evenement))
        self.assertEqual([], appels)

    def test_une_redirection_ou_un_4xx_n_est_pas_repris(self):
        appels: list[int] = []

        def post(url, corps, entetes):
            appels.append(1)
            return 302, ""

        bus = EventBus()
        evenement = bus.publish("task.completed", workspace_id="ws_1", payload={},
                                event_id="evt_1", at="2026-12-21T10:00:00.000Z")
        livreur = HttpDeliverer(post=post, max_attempts=3, backoff=0, resolver=resolveur_public)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"s" * 32)
        self.assertFalse(livreur.deliver(webhook, evenement))
        self.assertEqual(1, len(appels))


if __name__ == "__main__":
    unittest.main()
