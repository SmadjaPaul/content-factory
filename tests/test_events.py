"""Événements de workflow et webhooks sortants (PRD-212).

L'événement est la trace de coordination (l'agent qui suit l'avancement) ;
le webhook est la même trace poussée vers l'extérieur, signée.
"""

import json
import unittest

from content_factory.events import (SIGNATURE_HEADER, EventBus, HttpDeliverer,
                                    RecordingDeliverer, Webhook, sign, verify)


class TestEventBus(unittest.TestCase):
    def setUp(self):
        self.deliverer = RecordingDeliverer()
        self.bus = EventBus(deliverer=self.deliverer)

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

        livreur = HttpDeliverer(post=post, backoff=0)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        url, corps, entetes = captures[0]
        self.assertEqual("https://exemple.test/hook", url)
        self.assertTrue(entetes[SIGNATURE_HEADER].startswith("sha256="))
        self.assertTrue(livreur.deliveries[0].ok)

    def test_un_echec_http_est_repris(self):
        appels: list[int] = []

        def post(url, corps, entetes):
            appels.append(1)
            return (500, "boom") if len(appels) < 3 else (204, "")

        livreur = HttpDeliverer(post=post, max_attempts=3, backoff=0)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        self.assertEqual(3, len(appels))

    def test_un_echec_definitif_est_consigne(self):
        def post(url, corps, entetes):
            return 500, "boom"

        livreur = HttpDeliverer(post=post, max_attempts=2, backoff=0)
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

        livreur = HttpDeliverer(post=post, max_attempts=3, backoff=0)
        webhook = Webhook(id="wh_1", url="https://exemple.test/hook", workspace_id="ws_1",
                          secret=b"secret-de-test-32-octets-minimum")
        self.assertTrue(livreur.deliver(webhook, self.evenement))
        self.assertEqual(2, len(appels))


class TestSignature(unittest.TestCase):
    def test_une_signature_fabriquee_ne_pas_valider(self):
        secret = b"secret-de-test-32-octets-minimum"
        self.assertTrue(verify(secret, "corps", sign(secret, "corps")))
        self.assertFalse(verify(secret, "corps", sign(secret, "autre")))

    def test_un_secret_vide_refuse_toute_signature(self):
        self.assertFalse(verify(b"", "corps", sign(b"", "corps")))


if __name__ == "__main__":
    unittest.main()
