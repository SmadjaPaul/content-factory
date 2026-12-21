"""Périmètre du moteur de rendu : open source seul, jamais un quota cloud.

Le rendu ne doit dépendre d'aucun quota cloud HeyGen/Studio : le garde-fou
est vérifié **avant** l'invocation du moteur, et les bibliothèques dont la
licence n'est pas compatible (Guney Motion Kit, GPL-3.0) sont exclues.
"""

import unittest

from content_factory.errors import InvalidRequest, PermissionDenied
from content_factory.license import (
    CLOUD_CAPACITIES,
    EXCLUDED_LIBRARIES,
    OSS_CAPACITIES,
    RendererGate,
    default_gate,
    excluded_libraries,
)


class TestPerimetreOSS(unittest.TestCase):
    """Les capacités open source autorisées sont explicitement listées."""

    def test_le_cli_open_source_est_autorise(self):
        garde = default_gate("ws_" + "0" * 32)
        for capacite in ("cli-render", "cli-check", "cli-preview", "cli-snapshot"):
            garde.check(capacite)

    def test_les_capacites_cloud_sont_refusees(self):
        garde = default_gate("ws_" + "0" * 32)
        for capacite in ("avatar", "avatarslip", "hyperframes-cloud", "heygen-quota"):
            with self.assertRaises(PermissionDenied):
                garde.check(capacite)

    def test_une_capacite_inconnue_est_refusee(self):
        garde = default_gate("ws_" + "0" * 32)
        with self.assertRaises(InvalidRequest):
            garde.check("rendu-magique")

    def test_un_lot_de_capacites_est_verifie_d_un_bloc(self):
        garde = default_gate("ws_" + "0" * 32)
        with self.assertRaises(PermissionDenied):
            garde.require_oss_only(["cli-render", "hyperframes-cloud"])

    def test_les_ensembles_oss_et_cloud_sont_disjoints(self):
        self.assertEqual(set(), OSS_CAPACITIES & CLOUD_CAPACITIES)

    def test_le_garde_fou_est_serialisable(self):
        payload = default_gate("ws_" + "0" * 32).to_dict()
        self.assertIn("allowed", payload)
        self.assertIn("blocked", payload)
        self.assertNotIn("token", payload)


class TestBibliothequesExclues(unittest.TestCase):
    """Guney Motion Kit est exclu : sa licence GPL-3.0 n'est pas compatible."""

    def test_guney_motion_kit_est_exclu(self):
        self.assertIn("guney-motion-kit", excluded_libraries())

    def test_le_motif_de_l_exclusion_mentionne_la_licence(self):
        motif = EXCLUDED_LIBRARIES["guney-motion-kit"]
        self.assertIn("GPL-3.0", motif)
        self.assertIn("revue de compatibilité", motif)

    def test_une_bibliotheque_exclue_ne_pas_etre_capacite_du_moteur(self):
        garde = default_gate("ws_" + "0" * 32)
        with self.assertRaises(InvalidRequest):
            garde.check("guney-motion-kit")


class TestGardeFouDuService(unittest.TestCase):
    """Le service de rendu applique le garde-fou avant d'appeler le moteur."""

    def setUp(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from content_factory.house_style import HouseStyleRegistry
        from content_factory.render import RenderService
        from content_factory.storage import LocalObjectStore

        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = RenderService(objects=LocalObjectStore(Path(self.tmp.name) / "objects"),
                                     styles=HouseStyleRegistry())

    def test_le_service_refuse_un_garde_fou_bloquant(self):
        from content_factory.render import RenderJob

        garde = RendererGate(workspace_id="ws_" + "0" * 32,
                             allowed=frozenset(), blocked=frozenset({"cli-render"}))
        self.service.gate = garde
        job = self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id="prod_" + "0" * 32,
            document_digest="sha256:" + "0" * 64, ratios=("9:16",), style_ref="defaut"))
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(PermissionDenied):
            self.service.run(job.id, worker="worker-1",
                             renderer=lambda composition, ratio: b"octets")
        # Le refus échoue le job : il ne reste pas bloqué en « leased ».
        self.assertEqual("failed", self.service.get(job.id).state)


if __name__ == "__main__":
    unittest.main()
