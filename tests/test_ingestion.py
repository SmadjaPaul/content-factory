"""Tests du chemin d'ingestion : hash, proxy, reprise, cloisonnement, suppression."""

import hashlib
import unittest

from content_factory.errors import IntegrityError, InvalidRequest, PermissionDenied
from content_factory.models import Asset, row_to_asset
from content_factory.retention import RetentionService
from content_factory.signing import verify
from content_factory.storage import PREFIX_TEMP

from .helpers import (
    FakeMediaToolchain, PRODUCTION_A, SECRET, StorageCase, WORKSPACE_A, WORKSPACE_B, chunks,
    make_ingestion, seed_workspace,
)

PAYLOAD = b"rush-video-bytes" * 32


class IngestionTests(StorageCase):
    """Rush hashé et lisible via proxy, reprise après échec, cloisonnement, suppression."""

    def setUp(self) -> None:
        super().setUp()
        self.media = FakeMediaToolchain()
        self.ingestion = make_ingestion(self.store, self.objects, self.media, self.settings,
                                        self.clock)
        self.alice = seed_workspace(self.store, workspace_id=WORKSPACE_A,
                                    subject="alice@example.org", role="editor",
                                    production_id=PRODUCTION_A)
        self.bob = seed_workspace(self.store, workspace_id=WORKSPACE_B,
                                  subject="bob@example.org", role="admin")
        self.carol = seed_workspace(self.store, workspace_id=WORKSPACE_A,
                                    subject="carol@example.org", role="viewer")

    def ingest(self, payload: bytes = PAYLOAD, **kwargs) -> Asset:
        """Déroule un upload complet (ouverture, parties, finalisation)."""
        ticket = self.ingestion.begin_upload(
            self.alice, workspace_id=WORKSPACE_A, filename="rush-01.mov",
            declared_size=len(payload), production_id=PRODUCTION_A,
            mime_type="video/quicktime", **kwargs)
        for number, part in enumerate(chunks(payload, self.settings.upload_part_size), start=1):
            self.ingestion.upload_part(self.alice, ticket["session_id"], number, part)
        return self.ingestion.complete_upload(self.alice, ticket["session_id"])

    def test_rush_ingere_verifie_par_hash_et_lisible_via_proxy(self) -> None:
        asset = self.ingest()
        self.assertEqual((asset.kind, asset.size_bytes, asset.duration_ms, asset.sha256),
                         ("original", len(PAYLOAD), 300_000,
                          hashlib.sha256(PAYLOAD).hexdigest()))
        self.assertTrue(asset.storage_key.startswith("originals/"))
        self.assertEqual(asset.provenance["source"], "upload-direct")

        children = [row_to_asset(row)
                    for row in self.store.list("assets", parent_asset_id=asset.id)]
        proxy = next(child for child in children if child.kind == "proxy")
        thumbnail = next(child for child in children if child.kind == "thumbnail")
        self.assertEqual((proxy.status, proxy.sha256),
                         ("ready", hashlib.sha256(b"PROXY" + PAYLOAD[:16]).hexdigest()))
        with self.objects.open(proxy.storage_key) as handle:
            self.assertTrue(handle.read().startswith(b"PROXY"))
        self.assertEqual(thumbnail.mime_type, "image/jpeg")
        self.assertEqual(list(self.objects.list(PREFIX_TEMP)), [])
        self.assertEqual(len(list(self.objects.list("originals/"))), 1)

    def test_reprise_apres_echec_d_upload(self) -> None:
        payload = b"z" * 64
        ticket = self.ingestion.begin_upload(self.alice, workspace_id=WORKSPACE_A,
                                             filename="rush.mov", declared_size=len(payload),
                                             mime_type="video/quicktime")
        session_id = ticket["session_id"]
        parts = chunks(payload, self.settings.upload_part_size)
        self.ingestion.upload_part(self.alice, session_id, 1, parts[0])
        with self.assertRaises(InvalidRequest):
            self.ingestion.complete_upload(self.alice, session_id)

        # reprise : le client renvoie la partie 1 puis les parties restantes
        ack = self.ingestion.upload_part(self.alice, session_id, 1, parts[0])
        self.assertEqual(ack["parts"], [1])
        for number, part in enumerate(parts[1:], start=2):
            self.ingestion.upload_part(self.alice, session_id, number, part)
        asset = self.ingestion.complete_upload(self.alice, session_id)
        self.assertEqual(asset.sha256, hashlib.sha256(payload).hexdigest())
        self.assertEqual(asset.provenance["parts"], len(parts))
        self.assertEqual(list(self.objects.list(PREFIX_TEMP)), [])

    def test_hash_non_conforme_refuse_et_retire_l_objet(self) -> None:
        ticket = self.ingestion.begin_upload(self.alice, workspace_id=WORKSPACE_A,
                                             filename="rush.mov", declared_size=len(PAYLOAD),
                                             sha256="0" * 64)
        self.ingestion.upload_part(self.alice, ticket["session_id"], 1, PAYLOAD)
        with self.assertRaises(IntegrityError):
            self.ingestion.complete_upload(self.alice, ticket["session_id"])
        self.assertEqual(self.store.get("upload_sessions", ticket["session_id"])["status"],
                         "failed")
        self.assertEqual(list(self.objects.list("originals/")), [])

    def test_abandon_de_session_supprime_les_temporaires(self) -> None:
        ticket = self.ingestion.begin_upload(self.alice, workspace_id=WORKSPACE_A,
                                             filename="rush.mov", declared_size=len(PAYLOAD))
        self.ingestion.upload_part(self.alice, ticket["session_id"], 1, PAYLOAD)
        self.ingestion.abort_upload(self.alice, ticket["session_id"])
        self.assertEqual(list(self.objects.list(PREFIX_TEMP)), [])
        self.assertEqual(self.store.get("upload_sessions", ticket["session_id"])["status"],
                         "aborted")

    def test_utilisateur_d_un_autre_workspace_ne_peut_pas_acceder_aux_assets(self) -> None:
        asset = self.ingest()
        actions = (lambda: self.ingestion.get_asset(self.bob, asset.id),
                   lambda: self.ingestion.signed_url(self.bob, asset.id),
                   lambda: self.ingestion.list_assets(self.bob, workspace_id=WORKSPACE_A),
                   lambda: self.ingestion.begin_upload(self.bob, workspace_id=WORKSPACE_A,
                                                      filename="rush.mov",
                                                      declared_size=len(PAYLOAD)))
        for action in actions:
            with self.assertRaises(PermissionDenied):
                action()

    def test_lecteur_ne_peut_pas_ingerer_ni_supprimer(self) -> None:
        asset = self.ingest()
        with self.assertRaises(PermissionDenied):
            self.ingestion.delete_asset(self.carol, asset.id, reason="nettoyage")
        with self.assertRaises(PermissionDenied):
            self.ingestion.begin_upload(self.carol, workspace_id=WORKSPACE_A,
                                        filename="rush.mov", declared_size=len(PAYLOAD))

    def test_url_signee_limitee_dans_le_temps(self) -> None:
        asset = self.ingest()
        signed = self.ingestion.signed_url(self.alice, asset.id, purpose="proxy")
        self.assertEqual(signed.expires_at, int(self.clock.now) + self.settings.url_ttl_seconds)
        self.assertNotEqual(signed.asset_id, asset.id)

        token = signed.url.rsplit("/", 1)[-1]
        payload = verify(SECRET, token, now=self.clock.now)
        self.assertEqual((payload["a"], payload["w"], payload["p"]),
                         (signed.asset_id, WORKSPACE_A, "proxy"))

        self.clock.advance(self.settings.url_ttl_seconds + 1)
        with self.assertRaises(InvalidRequest):
            verify(SECRET, token, now=self.clock.now)

    def test_signature_invalide_refusee(self) -> None:
        asset = self.ingest()
        token = self.ingestion.signed_url(self.alice, asset.id).url.rsplit("/", 1)[-1]
        with self.assertRaises(PermissionDenied):
            verify(b"autre-secret-de-signature-de-32-octets", token, now=self.clock.now)

    def test_suppression_controlee_puis_purge_avec_tracabilite(self) -> None:
        asset = self.ingest()
        with self.assertRaises(InvalidRequest):
            self.ingestion.delete_asset(self.alice, asset.id, reason="   ")

        deleted = self.ingestion.delete_asset(self.alice, asset.id, reason="doublon")
        self.assertEqual((deleted.status, deleted.delete_reason), ("deleted", "doublon"))
        self.assertEqual(deleted.provenance["deleted_by"], self.alice.subject)
        self.assertEqual(len(list(self.objects.list("originals/"))), 1)

        retention = RetentionService(store=self.store, objects=self.objects,
                                      settings=self.settings, clock=self.clock)
        self.clock.advance(self.settings.deleted_asset_retention_days * 86400 + 1)
        self.assertEqual(retention.purge_deleted_assets()["assets_purged"], 1)

        self.assertEqual(list(self.objects.list("originals/")), [])
        self.assertEqual(list(self.objects.list("proxies/")), [])
        row = self.store.get("assets", asset.id)
        self.assertEqual(row["status"], "purged")
        self.assertEqual(row["sha256"], asset.sha256)
        self.assertIn("deleted_by", row["provenance"])


if __name__ == "__main__":
    unittest.main()
