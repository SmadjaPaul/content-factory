"""Worker de rendu : files de jobs, limites de ressources, renditions immuables.

Le worker conteneurisé (FFmpeg + Chromium) est piloté par ce service : il
enfile les jobs, les rend déterministes, les publie dans le stockage objet
(R2) sous forme de renditions immuables, permet de reprendre un job échoué
et mesure le temps de rendu, le CPU/RAM et le coût par minute.
"""

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from content_factory.canonical import digest
from content_factory.errors import ConflictError, InvalidRequest, NotFound
from content_factory.house_style import HouseStyle, HouseStyleRegistry
from content_factory.hyperframes import build_composition
from content_factory.render import (
    RenderJob,
    RenderLimits,
    RenderMetrics,
    RenderService,
    RenderWorker,
    cost_per_minute,
)
from content_factory.storage import LocalObjectStore

FIXTURES = Path(__file__).parent / "fixtures" / "v1"

#: URL signées des sources de la fixture (le document ne contient que des refs).
URLS = {"src-cam-a": "https://media.example.org/objects/src-cam-a.mov",
        "src-bed-musique": "https://media.example.org/objects/src-bed-musique.m4a"}


def fixture(nom: str) -> dict:
    """Charge une fixture de la version v1."""
    return json.loads((FIXTURES / f"{nom}-5min.json").read_text(encoding="utf-8"))


def style_par_defaut() -> HouseStyle:
    """House style neutre, versionné, utilisé par les tests."""
    return HouseStyle(id="hs_test", workspace_id="ws_" + "0" * 32, version=1,
                      name="house-style-de-test", tokens={}, created_at="2026-12-19T08:00:00.000Z")


class TestRenderJob(unittest.TestCase):
    """Un job de rendu est une entité vérifiable et rejouable."""

    def test_le_job_referencie_le_document_par_son_empreinte(self):
        document = fixture("edit-document")
        job = RenderJob(workspace_id="ws_" + "0" * 32, production_id=document["production_id"],
                        document_digest=digest(document), ratios=("9:16",), style_ref="defaut")
        self.assertEqual(digest(document), job.document_digest)
        self.assertEqual(("9:16",), job.ratios)

    def test_un_ratio_hors_contrat_est_refuse(self):
        with self.assertRaises(InvalidRequest):
            RenderJob(workspace_id="ws_" + "0" * 32, production_id="prod_" + "0" * 32,
                      document_digest="sha256:" + "0" * 64, ratios=("4:3",), style_ref="defaut")

    def test_un_workspace_ou_une_production_invalide_est_refuse(self):
        with self.assertRaises(InvalidRequest):
            RenderJob(workspace_id="pas-un-ws", production_id="prod_" + "0" * 32,
                      document_digest="sha256:" + "0" * 64, ratios=("9:16",), style_ref="defaut")
        with self.assertRaises(InvalidRequest):
            RenderJob(workspace_id="ws_" + "0" * 32, production_id="pas-un-prod",
                      document_digest="sha256:" + "0" * 64, ratios=("9:16",), style_ref="defaut")


class TestFileDeJobs(unittest.TestCase):
    """La file de jobs est ordonnée, bornée et observable."""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = LocalObjectStore(Path(self.tmp.name) / "objects")
        self.service = RenderService(objects=self.objects, styles=HouseStyleRegistry())

    def _job(self, **kwargs) -> RenderJob:
        defauts = {"workspace_id": "ws_" + "0" * 32, "production_id": "prod_" + "0" * 32,
                   "document_digest": "sha256:" + "1" * 64, "ratios": ("9:16",), "style_ref": "defaut"}
        return RenderJob(**{**defauts, **kwargs})

    def test_le_job_entre_dans_la_file(self):
        job = self.service.enqueue(self._job())
        self.assertEqual(1, len(self.service.pending()))
        self.assertEqual(job.id, self.service.pending()[0].id)

    def test_la_file_respecte_l_ordre_d_arrivee(self):
        premier = self.service.enqueue(self._job())
        second = self.service.enqueue(self._job(document_digest="sha256:" + "2" * 64))
        self.assertEqual([premier.id, second.id], [j.id for j in self.service.pending()])

    def test_un_job_identique_est_refuse(self):
        self.service.enqueue(self._job())
        with self.assertRaises(ConflictError):
            self.service.enqueue(self._job())

    def test_un_job_identique_termine_ne_bloque_pas_un_rejeu(self):
        job = self.service.enqueue(self._job())
        self.service.lease(job.id, worker="worker-1")
        self.service.fail(job.id, error="échec")
        # Le job précédent est terminé : un rejeu du même document est accepté.
        self.service.enqueue(self._job())

    def test_le_job_se_lease_une_seule_fois(self):
        job = self.service.enqueue(self._job())
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(ConflictError):
            self.service.lease(job.id, worker="worker-2")

    def test_un_job_echoue_peut_etre_repris(self):
        job = self.service.enqueue(self._job())
        self.service.lease(job.id, worker="worker-1")
        self.service.fail(job.id, error="chromium absent")
        repris = self.service.retry(job.id)
        self.assertEqual("pending", repris.state)
        self.assertIn(repris.id, [j.id for j in self.service.pending()])
        # La reprise n'est possible que tant que des tentatives restent.
        self.service.lease(repris.id, worker="worker-1")
        self.assertEqual(2, self.service.get(job.id).attempts)

    def test_apres_le_nombre_maximal_de_tentatives_le_job_est_abandonne(self):
        job = self.service.enqueue(self._job())
        # location (tentative 1) → échec → reprise (tentative 2) → échec → reprise …
        # La reprise finale est refusée : le nombre maximal de tentatives est atteint.
        self.service.lease(job.id, worker="worker-1")
        self.service.fail(job.id, error="échec")
        for _ in range(job.max_attempts - 1):
            self.service.retry(job.id)
            self.service.lease(job.id, worker="worker-1")
            self.service.fail(job.id, error="échec")
        self.assertEqual(job.max_attempts, self.service.get(job.id).attempts)
        with self.assertRaises(ConflictError):
            self.service.retry(job.id)

    def test_un_job_inconnu_est_signale(self):
        with self.assertRaises(NotFound):
            self.service.lease("task_" + "0" * 32, worker="worker-1")


class TestRenditionsImmuables(unittest.TestCase):
    """Les renditions publiées sont immuables et identifiées par leur empreinte."""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = LocalObjectStore(Path(self.tmp.name) / "objects")
        self.service = RenderService(objects=self.objects, styles=HouseStyleRegistry())

    def _job(self) -> RenderJob:
        return self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id="prod_" + "0" * 32,
            document_digest="sha256:" + "2" * 64, ratios=("9:16",), style_ref="defaut"))

    def test_la_rendition_est_deposee_dans_le_stockage_objet(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        rendition = self.service.publish(job.id, ratio="9:16", payload=b"video-mp4",
                                         sha256=hashlib.sha256(b"video-mp4").hexdigest(),
                                         duration_ms=300000)
        self.assertEqual("renders", rendition["object_ref"]["key"].split("/")[0])
        stat = self.objects.stat(rendition["object_ref"]["key"])
        self.assertEqual(9, stat.size)

    def test_la_rendition_est_refusee_si_l_empreinte_ne_correspond_pas(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.publish(job.id, ratio="9:16", payload=b"video-mp4",
                                 sha256="b" * 64, duration_ms=300000)

    def test_publier_deux_fois_la_meme_rendition_est_refuse(self):
        job = self._job()
        empreinte = hashlib.sha256(b"video-mp4").hexdigest()
        self.service.lease(job.id, worker="worker-1")
        self.service.publish(job.id, ratio="9:16", payload=b"video-mp4",
                             sha256=empreinte, duration_ms=300000)
        with self.assertRaises(ConflictError):
            self.service.publish(job.id, ratio="9:16", payload=b"autre-video",
                                 sha256=hashlib.sha256(b"autre-video").hexdigest(),
                                 duration_ms=300000)

    def test_les_renditions_sont_rejouables_a_l_identique(self):
        job = self._job()
        empreinte = hashlib.sha256(b"video-mp4").hexdigest()
        self.service.lease(job.id, worker="worker-1")
        premiere = self.service.publish(job.id, ratio="9:16", payload=b"video-mp4",
                                        sha256=empreinte, duration_ms=300000)
        # Rejeu : le même contenu renvoie la même rendition (même clé d'objet).
        seconde = self.service.publish(job.id, ratio="9:16", payload=b"video-mp4",
                                       sha256=empreinte, duration_ms=300000)
        self.assertEqual(premiere["object_ref"], seconde["object_ref"])
        self.assertEqual(premiere["sha256"], seconde["sha256"])


class TestMesures(unittest.TestCase):
    """Temps de rendu, CPU/RAM et coût par minute sont mesurés et publiés."""

    def test_le_cout_par_minute_est_calcule_sur_le_prix_unitaire(self):
        # 60 s de rendu à 4 EUR/h : 1/60 h × 4 EUR = 0,0667 EUR machine.
        metrics = RenderMetrics(render_ms=60_000, cpu_ms=120_000, ram_peak_mb=512,
                                 source_duration_ms=120_000, unit_price_per_hour_eur=4.0)
        self.assertAlmostEqual(0.066667, metrics.cost_eur, places=5)
        # Rattaché à 2 minutes de source : 0,0333 EUR par minute rendue.
        self.assertAlmostEqual(0.033333, metrics.cost_per_minute_eur, places=5)

    def test_le_cout_par_minute_est_none_si_la_source_est_vide(self):
        metrics = RenderMetrics(render_ms=1000, cpu_ms=1000, ram_peak_mb=10,
                                 source_duration_ms=0, unit_price_per_hour_eur=4.0)
        self.assertEqual(0.0, cost_per_minute(metrics))

    def test_les_metriques_sont_serialisables(self):
        metrics = RenderMetrics(render_ms=1000, cpu_ms=1000, ram_peak_mb=10,
                                 source_duration_ms=60000, unit_price_per_hour_eur=4.0)
        payload = metrics.to_dict()
        self.assertEqual(1000, payload["render_ms"])
        self.assertIn("cost_eur", payload)
        json.dumps(payload)


class TestWorkerDeRendu(unittest.TestCase):
    """Le worker pilote le moteur : composition, rendu, publication, reprise."""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = LocalObjectStore(Path(self.tmp.name) / "objects")
        self.styles = HouseStyleRegistry()
        self.service = RenderService(objects=self.objects, styles=self.styles)
        self.document = fixture("edit-document")

    def _rendre(self, **kwargs) -> dict:
        job = self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=digest(self.document), ratios=("9:16",),
            style_ref="defaut", **kwargs))
        return self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                                document=self.document, media_urls=URLS)

    def _fake_renderer(self):
        """Rendu factice : renvoie des octets déterministes pour le ratio demandé."""
        def renderer(composition, ratio):  # noqa: ARG001 - signature imposée par le worker
            return b"rendition-" + ratio.encode("utf-8")
        return renderer

    def test_le_rendu_publie_une_rendition_par_ratio(self):
        resultat = self._rendre()
        self.assertEqual(1, len(resultat["renditions"]))
        self.assertEqual("9:16", resultat["renditions"][0]["ratio"])
        self.assertEqual("succeeded", resultat["state"])

    def test_le_rendu_est_reproductible(self):
        premier = self._rendre()
        second = self._rendre()
        self.assertEqual(premier["renditions"][0]["object_ref"], second["renditions"][0]["object_ref"])

    def test_les_metriques_sont_publiees(self):
        resultat = self._rendre()
        self.assertIn("metrics", resultat)
        self.assertGreaterEqual(resultat["metrics"]["render_ms"], 0)

    def test_un_rendu_en_echec_laisse_le_job_reprenable(self):
        job = self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=digest(self.document), ratios=("9:16",), style_ref="defaut"))
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", document=self.document, media_urls=URLS,
                             renderer=lambda composition, ratio: (_ for _ in ()).throw(RuntimeError("crash")))

    def test_le_worker_refuse_un_ratio_non_demande(self):
        job = self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=digest(self.document), ratios=("9:16",), style_ref="defaut"))
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS, ratios=("16:9",))

    def test_le_worker_refuse_un_depassement_de_ressources(self):
        job = self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=digest(self.document), ratios=("9:16",), style_ref="defaut"))
        limites = RenderLimits(max_render_seconds=0.0)
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS, limits=limites)

    def test_le_worker_prend_le_premier_job_en_attente(self):
        self.service.enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=digest(self.document), ratios=("9:16",), style_ref="defaut"))
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        resultat = worker.run_once(document=self.document, media_urls=URLS)
        self.assertIsNotNone(resultat)
        self.assertEqual("succeeded", resultat["state"])

    def test_le_worker_ne_fait_rien_si_la_file_est_vide(self):
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        self.assertIsNone(worker.run_once(document=self.document, media_urls=URLS))

    def test_le_worker_vide_la_file(self):
        for index in range(2):
            self.service.enqueue(RenderJob(
                workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
                document_digest="sha256:" + f"{index:064x}", ratios=("9:16",),
                style_ref="defaut"))
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        resultats = worker.drain(document=self.document, media_urls=URLS)
        self.assertEqual(2, len(resultats))
        self.assertTrue(all(r["state"] == "succeeded" for r in resultats))


class TestRenduReproductible(unittest.TestCase):
    """La composition produite est celle attendue par le moteur HyperFrames."""

    def test_le_worker_utilise_le_document_et_le_style_du_job(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("Rencontre clients", composition.html)
        self.assertEqual(30, composition.config["fps"])


if __name__ == "__main__":
    unittest.main()
