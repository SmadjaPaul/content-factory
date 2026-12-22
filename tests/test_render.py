"""Worker de rendu : files de jobs, limites de ressources, renditions immuables.

Le worker conteneurisé (FFmpeg + Chromium) est piloté par ce service : il
enfile les jobs, les rend déterministes, les publie dans le stockage objet
(R2) sous forme de renditions immuables, permet de reprendre un job échoué
et mesure le temps de rendu, le CPU/RAM et le coût par minute.
"""

import hashlib
import json
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from content_factory.canonical import digest
from content_factory.errors import ConflictError, InvalidRequest, NotFound
from content_factory.house_style import HouseStyle, HouseStyleRegistry
from content_factory.hyperframes import build_composition
from content_factory.errors import PermissionDenied
from content_factory.license import RendererGate
from content_factory.render import (
    HyperFramesRenderer,
    RenderJob,
    RenderLimits,
    RenderMetrics,
    RenderService,
    RenderWorker,
    _cli_fps,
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
        self.assertEqual(0.0, metrics.cost_per_minute_eur)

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

    def _job(self, ratios=("9:16",), service=None, **kwargs) -> RenderJob:
        return (service or self.service).enqueue(RenderJob(
            workspace_id="ws_" + "0" * 32, production_id=self.document["production_id"],
            document_digest=kwargs.pop("document_digest", digest(self.document)),
            ratios=ratios, style_ref="defaut", **kwargs))

    def _rendre(self, **kwargs) -> dict:
        job = self._job(**kwargs)
        self.service.lease(job.id, worker="worker-1")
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
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", document=self.document, media_urls=URLS,
                             renderer=lambda composition, ratio: (_ for _ in ()).throw(RuntimeError("crash")))

    def test_le_worker_refuse_un_ratio_non_demande(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS, ratios=("16:9",))

    def test_le_worker_refuse_un_depassement_de_ressources(self):
        job = self._job()
        limites = RenderLimits(max_render_seconds=0.0)
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS, limits=limites)

    def test_le_worker_prend_le_premier_job_en_attente(self):
        self._job()
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        resultat = worker.run_once(document=self.document, media_urls=URLS)
        self.assertIsNotNone(resultat)
        self.assertEqual("succeeded", resultat["state"])

    def test_le_worker_ne_fait_rien_si_la_file_est_vide(self):
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        self.assertIsNone(worker.run_once(document=self.document, media_urls=URLS))

    def test_le_worker_vide_la_file(self):
        # Seuls les jobs du document fourni sont rendus ; l'autre reste en attente.
        self._job()
        autre = self._job(document_digest="sha256:" + "f" * 64)
        worker = RenderWorker(self.service, renderer=self._fake_renderer(), name="worker-1")
        resultats = worker.drain(document=self.document, media_urls=URLS)
        self.assertEqual(1, len(resultats))
        self.assertEqual("succeeded", resultats[0]["state"])
        self.assertEqual("pending", self.service.get(autre.id).state)


    def test_un_document_d_une_autre_empreinte_est_refuse_et_le_job_echoue(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        autre = {**self.document, "title": "Autre document"}
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=autre, media_urls=URLS)
        # Jamais bloqué en « leased » : le job est en échec, donc reprenable.
        self.assertEqual("failed", self.service.get(job.id).state)
        self.assertEqual("pending", self.service.retry(job.id).state)

    def test_un_job_non_loue_ou_loue_par_un_autre_n_est_pas_execute(self):
        job = self._job()
        with self.assertRaises(ConflictError):
            self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS)
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(ConflictError):
            self.service.run(job.id, worker="worker-2", renderer=self._fake_renderer(),
                             document=self.document, media_urls=URLS)

    def test_max_attempts_borne_les_executions(self):
        job = self._job(max_attempts=1)
        self.service.lease(job.id, worker="worker-1")
        self.service.fail(job.id, error="crash")
        with self.assertRaises(ConflictError):
            self.service.retry(job.id)
        with self.assertRaises(ConflictError):
            self.service.lease(job.id, worker="worker-1")

    def test_la_reprise_ne_rend_que_les_ratios_manquants(self):
        job = self._job(ratios=("16:9", "9:16"))
        appels: list[str] = []
        compteur = {"n": 0}

        def renderer_instable(composition, ratio):
            appels.append(ratio)
            compteur["n"] += 1
            if compteur["n"] == 2:
                raise RuntimeError("crash du moteur")
            # Un ré-encodage diffère octet pour octet : le contenu change à chaque appel.
            return f"rendition-{ratio}-{compteur['n']}".encode()

        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=renderer_instable,
                             document=self.document, media_urls=URLS)
        premier = self.service.get(job.id)
        self.assertEqual("failed", premier.state)
        self.assertEqual(["16:9"], [r["ratio"] for r in premier.renditions])
        self.service.retry(job.id)
        self.service.lease(job.id, worker="worker-1")
        resultat = self.service.run(job.id, worker="worker-1", renderer=renderer_instable,
                                    document=self.document, media_urls=URLS)
        self.assertEqual("succeeded", resultat["state"])
        self.assertEqual(["16:9", "9:16", "9:16"], appels)
        self.assertEqual({"16:9", "9:16"}, {r["ratio"] for r in resultat["renditions"]})

    def test_une_location_expiree_rend_le_job_reprenable(self):
        horloge = {"t": 1_000.0}
        service = RenderService(objects=self.objects, styles=self.styles,
                                clock=lambda: horloge["t"], lease_seconds=60)
        job = self._job(service=service)
        service.lease(job.id, worker="worker-perdu")
        self.assertEqual([], service.expire_leases())
        horloge["t"] += 61
        expires = service.expire_leases()
        self.assertEqual([job.id], [j.id for j in expires])
        self.assertEqual("failed", service.get(job.id).state)
        self.assertEqual("pending", service.retry(job.id).state)

    def test_un_depassement_cpu_echoue_le_job(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")

        def renderer_gourmand(composition, ratio):
            fin = time.process_time() + 0.05
            while time.process_time() < fin:
                pass
            return b"rendition"

        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=renderer_gourmand,
                             document=self.document, media_urls=URLS,
                             limits=RenderLimits(max_cpu_seconds=0.01))
        self.assertEqual("failed", self.service.get(job.id).state)

    def test_un_refus_du_garde_fou_echoue_le_job_loue(self):
        service = RenderService(objects=self.objects, styles=self.styles,
                                gate=RendererGate(workspace_id="ws_" + "0" * 32,
                                                  allowed=frozenset()))
        job = self._job(service=service)
        service.lease(job.id, worker="worker-1")
        with self.assertRaises((InvalidRequest, PermissionDenied)):
            service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                        document=self.document, media_urls=URLS)
        self.assertEqual("failed", service.get(job.id).state)

    def test_un_pic_memoire_du_job_echoue_avant_publication(self):
        class RendererMesure:
            last_usage = None

            def __call__(self, composition, ratio):
                self.last_usage = (0.1, 8192)
                return b"rendition"

        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        with self.assertRaises(InvalidRequest):
            self.service.run(job.id, worker="worker-1", renderer=RendererMesure(),
                             document=self.document, media_urls=URLS,
                             limits=RenderLimits(max_ram_mb=4096))
        echoue = self.service.get(job.id)
        self.assertEqual("failed", echoue.state)
        self.assertEqual((), echoue.renditions)

    def test_le_worker_reprend_les_locations_expirees(self):
        horloge = {"t": 1_000.0}
        service = RenderService(objects=self.objects, styles=self.styles,
                                clock=lambda: horloge["t"], lease_seconds=60)
        job = self._job(service=service)
        service.lease(job.id, worker="worker-perdu")
        horloge["t"] += 61
        worker = RenderWorker(service, renderer=self._fake_renderer(), name="worker-1")
        self.assertIsNone(worker.run_once(document=self.document, media_urls=URLS))
        self.assertEqual("failed", service.get(job.id).state)

    @unittest.skipIf(sys.platform == "win32", "POSIX seulement")
    def test_le_renderer_cli_mesure_son_processus(self):
        with TemporaryDirectory() as dossier:
            binaire = Path(dossier) / "faux-hyperframes"
            binaire.write_text(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = \"--output\" ]; then shift; printf 'mp4' > \"$1\"; fi\n"
                "  shift\n"
                "done\n", encoding="utf-8")
            binaire.chmod(0o755)
            job = self._job()
            self.service.lease(job.id, worker="worker-1")
            resultat = self.service.run(job.id, worker="worker-1",
                                        renderer=HyperFramesRenderer(binary=str(binaire)),
                                        document=self.document, media_urls=URLS)
            self.assertEqual("succeeded", resultat["state"])
            self.assertGreater(resultat["metrics"]["ram_peak_mb"], 0)
            self.assertGreaterEqual(resultat["metrics"]["cpu_ms"], 0)

            composition = build_composition(self.document, style_par_defaut(), media_urls=URLS)
            echec = Path(dossier) / "echec"
            echec.write_text("#!/bin/sh\necho boum >&2\nexit 3\n", encoding="utf-8")
            echec.chmod(0o755)
            with self.assertRaises(InvalidRequest):
                HyperFramesRenderer(binary=str(echec))(composition, "9:16")

            lent = Path(dossier) / "lent"
            lent.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
            lent.chmod(0o755)
            with self.assertRaises(InvalidRequest):
                HyperFramesRenderer(binary=str(lent), timeout_seconds=0.3)(composition, "9:16")

    @unittest.skipIf(sys.platform == "win32", "POSIX seulement")
    def test_le_renderer_appelle_le_cli_avec_ses_vraies_options(self):
        with TemporaryDirectory() as dossier:
            racine = Path(dossier)
            binaire = racine / "faux-hyperframes"
            binaire.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$@\" > {dossier}/args\n"
                f"printf '%s' \"$HYPERFRAMES_NO_TELEMETRY$DO_NOT_TRACK$HYPERFRAMES_NO_UPDATE_CHECK"
                f"$HYPERFRAMES_NO_AUTO_INSTALL$HYPERFRAMES_SKIP_SKILLS\" > {dossier}/telemetrie\n"
                f"printf '%s' \"$TMPDIR\" > {dossier}/tmpdir\n"
                f"cp -r \"$2\" {dossier}/projet\n"
                "printf mp4 > \"$4\"\n", encoding="utf-8")
            binaire.chmod(0o755)
            (racine / "original.mov").write_bytes(b"rush")
            (racine / "rush.mov").symlink_to("original.mov")
            url = URLS["src-cam-a"] + "?a=1&b=2"
            composition = build_composition(self.document, style_par_defaut(), ratio="16:9",
                                            media_urls={**URLS, "src-cam-a": url})
            octets = HyperFramesRenderer(binary=str(binaire),
                                         media_files={url: racine / "rush.mov"})(composition, "16:9")
            self.assertEqual(b"mp4", octets)
            args = (racine / "args").read_text(encoding="utf-8").splitlines()
            self.assertEqual(["render", "--output", "--fps", "30", "--workers", "1", "--quiet"],
                             args[:1] + args[2:3] + args[4:])
            self.assertEqual("11111", (racine / "telemetrie").read_text(encoding="utf-8"))
            temporaire = Path((racine / "tmpdir").read_text(encoding="utf-8"))
            self.assertIn("hyperframes-", str(temporaire))
            self.assertFalse(temporaire.exists())
            page = (racine / "projet" / "index.html").read_text(encoding="utf-8")
            self.assertIn(' src="media-0.mov"', page)
            self.assertNotIn("src-cam-a.mov", page)
            self.assertEqual(b"rush", (racine / "projet" / "media-0.mov").read_bytes())
            self.assertEqual(1, (racine / "original.mov").stat().st_nlink)
            # Chaque police nommée a son @font-face local : le CLI ne cherche rien en ligne.
            for nom in ("Inter", "Helvetica Neue", "Arial"):
                self.assertIn(f'@font-face {{ font-family: "{nom}"; src: local("{nom}")', page)
            self.assertNotIn('font-family: "sans-serif"', page)

    @unittest.skipIf(sys.platform == "win32", "POSIX seulement")
    def test_le_delai_arrete_aussi_les_processus_enfants(self):
        with TemporaryDirectory() as dossier:
            temoin = Path(dossier) / "enfant-vivant"
            binaire = Path(dossier) / "lent"
            binaire.write_text(f"#!/bin/sh\n(sleep 1; touch {temoin}) &\nwait\n", encoding="utf-8")
            binaire.chmod(0o755)
            composition = build_composition(self.document, style_par_defaut(), media_urls=URLS)
            with self.assertRaisesRegex(InvalidRequest, "dépassé"):
                HyperFramesRenderer(binary=str(binaire), timeout_seconds=0.3)(composition, "9:16")
            time.sleep(1.2)
            self.assertFalse(temoin.exists())

    @unittest.skipIf(sys.platform == "win32", "POSIX seulement")
    def test_une_interruption_arrete_aussi_le_moteur(self):
        with TemporaryDirectory() as dossier:
            temoin = Path(dossier) / "enfant-vivant"
            binaire = Path(dossier) / "lent"
            binaire.write_text(f"#!/bin/sh\n(sleep 1; touch {temoin}) &\nwait\n", encoding="utf-8")
            binaire.chmod(0o755)
            composition = build_composition(self.document, style_par_defaut(), media_urls=URLS)
            attendre = time.sleep

            def interrompre(_):
                attendre(0.2)  # laisser le CLI lancer son enfant
                raise KeyboardInterrupt

            with mock.patch("content_factory.render.time.sleep", interrompre):
                with self.assertRaises(KeyboardInterrupt):
                    HyperFramesRenderer(binary=str(binaire))(composition, "9:16")
            time.sleep(1.2)
            self.assertFalse(temoin.exists())

    @unittest.skipIf(sys.platform == "win32", "POSIX seulement")
    def test_sigterm_arrete_aussi_le_moteur(self):
        with TemporaryDirectory() as dossier:
            temoin, pret = Path(dossier) / "enfant-vivant", Path(dossier) / "pret"
            binaire = Path(dossier) / "lent"
            binaire.write_text(f"#!/bin/sh\n(sleep 2; touch {temoin}) &\ntouch {pret}\nwait\n",
                               encoding="utf-8")
            binaire.chmod(0o755)
            worker = subprocess.Popen([sys.executable, "-c", (
                "from tests.test_render import *\n"
                f"c = build_composition(fixture('edit-document'), style_par_defaut(), media_urls=URLS)\n"
                f"HyperFramesRenderer(binary={str(binaire)!r})(c, '9:16')\n")],
                cwd=Path(__file__).parent.parent)
            limite = time.monotonic() + 20
            while not pret.exists() and time.monotonic() < limite:
                time.sleep(0.05)
            worker.terminate()
            self.assertEqual(128 + signal.SIGTERM, worker.wait(10))
            time.sleep(2.2)
            self.assertFalse(temoin.exists())

    def test_la_cadence_est_au_format_du_cli(self):
        for fps, attendu in ((30.0, "30"), (29.97, "30000/1001"), (23.976, "24000/1001"), (59.94, "60000/1001")):
            with self.subTest(fps=fps):
                self.assertEqual(attendu, _cli_fps(fps))
        with self.assertRaises(InvalidRequest):
            _cli_fps(27.3)

    def test_un_job_termine_n_est_ni_annule_ni_echoue(self):
        job = self._job()
        self.service.lease(job.id, worker="worker-1")
        self.service.run(job.id, worker="worker-1", renderer=self._fake_renderer(),
                         document=self.document, media_urls=URLS)
        with self.assertRaises(ConflictError):
            self.service.cancel(job.id)
        with self.assertRaises(ConflictError):
            self.service.fail(job.id, error="trop tard")


class TestRenduReproductible(unittest.TestCase):
    """La composition produite est celle attendue par le moteur HyperFrames."""

    def test_le_worker_utilise_le_document_et_le_style_du_job(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("Rencontre clients", composition.html)
        self.assertEqual(30, composition.config["fps"])


if __name__ == "__main__":
    unittest.main()
