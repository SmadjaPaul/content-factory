"""Tests de l'import Immich : sélection explicite, confirmation, cloisonnement."""

import unittest

from content_factory.authz import AccessControl
from content_factory.errors import ImportNotAuthorized, PermissionDenied
from content_factory.immich import ImmichImportService

from .helpers import (
    FakeImmichClient, FakeMediaToolchain, StorageCase, WORKSPACE_A, WORKSPACE_B,
    make_ingestion, seed_workspace,
)

ALBUM = {"id": "album-1", "albumName": "Tournage", "assetIds": ["immich-1", "immich-2"]}
ASSETS = {f"immich-{index}": {"id": f"immich-{index}",
                              "originalFileName": f"plan-{index}.mov",
                              "mimeType": "video/quicktime"} for index in (1, 2, 3)}
PAYLOADS = {f"immich-{index}": f"plan-{index}".encode() * 8 for index in (1, 2, 3)}


class ImmichImportTests(StorageCase):
    """Import refusé sans confirmation ni sélection ; cloisonnement par workspace."""

    def setUp(self) -> None:
        super().setUp()
        self.authz = AccessControl(self.store)
        self.ingestion = make_ingestion(self.store, self.objects, FakeMediaToolchain(),
                                        self.settings, self.clock, authz=self.authz)
        self.admin = seed_workspace(self.store, workspace_id=WORKSPACE_A,
                                    subject="alice@example.org", role="admin")
        self.bob = seed_workspace(self.store, workspace_id=WORKSPACE_B,
                                  subject="bob@example.org", role="admin")
        self.client = FakeImmichClient(albums={"album-1": ALBUM}, assets=ASSETS,
                                       payloads=PAYLOADS)
        self.service = ImmichImportService(store=self.store, authz=self.authz,
                                           ingestion=self.ingestion, client=self.client,
                                           clock=self.clock)

    def test_import_non_confirme_est_refuse(self) -> None:
        with self.assertRaises(ImportNotAuthorized):
            self.service.import_selection(self.admin, workspace_id=WORKSPACE_A,
                                          asset_ids=["immich-1"], confirm=False)
        self.assertEqual(self.client.calls, [])

    def test_import_sans_selection_explicite_est_refuse(self) -> None:
        with self.assertRaises(ImportNotAuthorized):
            self.service.import_selection(self.admin, workspace_id=WORKSPACE_A, confirm=True)
        self.assertEqual(self.client.calls, [])

    def test_import_avec_selection_et_confirmation_cree_les_assets(self) -> None:
        assets = self.service.import_selection(self.admin, workspace_id=WORKSPACE_A,
                                               asset_ids=["immich-1"], confirm=True)
        asset = assets[0]
        self.assertEqual((len(assets), asset.provenance["source"],
                          asset.provenance["immich_asset_id"]), (1, "immich", "immich-1"))
        self.assertIsNone(asset.provenance["immich_album_id"])
        self.assertTrue(asset.sha256)

        batch = self.store.get("immich_imports", asset.provenance["immich_batch_id"])
        self.assertEqual((batch["status"], batch["confirmed"], batch["asset_ids"]),
                         ("completed", True, ["immich-1"]))

    def test_import_album_explicite_ignore_les_autres_assets(self) -> None:
        assets = self.service.import_selection(self.admin, workspace_id=WORKSPACE_A,
                                               album_id="album-1", confirm=True)
        self.assertEqual([asset.provenance["immich_asset_id"] for asset in assets],
                         ["immich-1", "immich-2"])
        self.assertNotIn("immich-3", self.client.calls)
        self.assertNotIn("list_all_assets", self.client.calls)

    def test_import_hors_workspace_refuse(self) -> None:
        with self.assertRaises(PermissionDenied):
            self.service.import_selection(self.bob, workspace_id=WORKSPACE_A,
                                          asset_ids=["immich-1"], confirm=True)

    def test_echec_d_import_trace_le_lot(self) -> None:
        self.client.payloads.pop("immich-1")
        with self.assertRaises(KeyError):
            self.service.import_selection(self.admin, workspace_id=WORKSPACE_A,
                                          asset_ids=["immich-1"], confirm=True)
        batch = self.store.list("immich_imports")[0]
        self.assertEqual(batch["status"], "failed")
        self.assertTrue(batch["error"])


if __name__ == "__main__":
    unittest.main()
