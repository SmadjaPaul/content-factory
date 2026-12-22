"""Détection de scènes (PLT-998) : analyseur PySceneDetect et export des timecodes.

La conversion et les erreurs sont testées sur une sortie simulée, sans la
dépendance. La détection réelle l'est sur une vidéo synthétique générée à la
volée ; elle est sautée si l'extra ``scenes`` n'est pas installé.
"""

import importlib.util
import sys
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from content_factory.analysis import SegmentDraft, format_timecode
from content_factory.errors import DependencyMissing, InvalidRequest, NotFound, PermissionDenied
from content_factory.scenes import PYSCENEDETECT_VERSION, SceneAnalyzer

from .helpers import (
    FakeMediaToolchain, PRODUCTION_A, WORKSPACE_A, WORKSPACE_B, chunks, make_ingestion,
)
from .test_analyse import AnalysisCase, FakeSceneAnalyzer, conforme

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


class VideoOpenFailure(Exception):
    """Double de l'erreur d'ouverture de PySceneDetect."""


def faux_scenedetect(scenes=(), *, version=PYSCENEDETECT_VERSION, erreur=None):
    """Module ``scenedetect`` simulé : ``scenes`` en secondes, ou ``erreur`` à l'appel."""
    module = ModuleType("scenedetect")
    module.__version__ = version
    module.VideoOpenFailure = VideoOpenFailure
    module.ContentDetector = mock.Mock()
    module.detect = mock.Mock(side_effect=erreur, return_value=[
        (SimpleNamespace(seconds=debut), SimpleNamespace(seconds=fin)) for debut, fin in scenes])
    return mock.patch.dict(sys.modules, {"scenedetect": module})


class TestDependance(unittest.TestCase):
    """La dépendance est optionnelle, épinglée, et son absence est explicite."""

    def test_l_absence_de_pyscenedetect_est_explicite(self):
        with mock.patch.dict(sys.modules, {"scenedetect": None}), \
                self.assertRaisesRegex(DependencyMissing, "PySceneDetect .*extra « scenes »"):
            SceneAnalyzer()

    def test_une_autre_version_est_refusee(self):
        with faux_scenedetect(version="0.6.0"), \
                self.assertRaisesRegex(DependencyMissing, "version 0.6.0 installée"):
            SceneAnalyzer()

    def test_l_extra_epingle_la_version_de_l_analyseur(self):
        projet = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
        self.assertEqual([], projet["dependencies"])
        extra = projet["optional-dependencies"]["scenes"]
        self.assertIn(f"scenedetect-headless=={PYSCENEDETECT_VERSION}", extra)
        self.assertTrue(all("==" in dependance for dependance in extra))


class TestSortieSimulee(AnalysisCase):
    """Conversion de la sortie de PySceneDetect en segments (dépendance simulée)."""

    def detecter(self, duree_ms=300_000, **simulation):
        self.media.info = replace(self.media.info, duration_ms=duree_ms)
        asset = self.ingest()
        with faux_scenedetect(**simulation):
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=SceneAnalyzer())
        return asset, self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)

    def test_les_scenes_deviennent_des_segments_de_l_original(self):
        asset, segments = self.detecter(scenes=[(0.0, 1.001), (1.001, 2.0026)])
        self.assertEqual([(0, 1_001), (1_001, 2_003)], [(s.start_ms, s.end_ms) for s in segments])
        for segment in segments:
            self.assertEqual((asset.id, "scenes/v1", "scene"),
                             (segment.original_asset_id, segment.analyzer_version, segment.source))

    def test_les_scenes_sont_bornees_par_la_duree_du_media(self):
        _, segments = self.detecter(duree_ms=2_000, scenes=[(0.0, 1.0), (1.0, 2.0), (2.0, 2.04)])
        self.assertEqual([(0, 1_000), (1_000, 2_000)], [(s.start_ms, s.end_ms) for s in segments])

    def test_une_video_inexploitable_est_un_echec_visible(self):
        for simulation, message in (({"erreur": VideoOpenFailure("/scratch/x.mov")}, "illisible"),
                                    ({"scenes": []}, "aucune image")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(InvalidRequest, message):
                    self.detecter(**simulation)
        self.assertEqual(["failed", "failed"],
                         [job.state for job in self.analysis.jobs(workspace_id=WORKSPACE_A)])


class TestExportTimecodes(AnalysisCase):
    """Les timecodes s'exportent dans le format versionné ``timecodes/v1``."""

    def exporter(self, asset, *, workspace_id=WORKSPACE_A, version="scenes/v1"):
        return self.analysis.export_timecodes(asset.id, workspace_id=workspace_id,
                                              analyzer_version=version)

    def test_l_export_respecte_le_format_documente(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(1_500, 3_661_042), SegmentDraft(0, 1_500)])
        job = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        export = self.exporter(asset)
        self.assertEqual([], conforme("TimecodeExport", export))
        self.assertEqual(("timecodes/v1", asset.id, job.id, "scenes/v1"),
                         (export["schema_version"], export["original_asset_id"],
                          export["analysis_id"], export["analyzer_version"]))
        self.assertEqual([(1, 0, 1_500, "00:00:00.000", "00:00:01.500"),
                          (2, 1_500, 3_661_042, "00:00:01.500", "01:01:01.042")],
                         [(s["index"], s["start_ms"], s["end_ms"], s["start"], s["end"])
                          for s in export["segments"]])

    def test_les_heures_ne_sont_pas_tronquees(self):
        self.assertEqual("100:00:00.001", format_timecode(360_000_001))

    def test_sans_analyse_de_cette_version_l_export_est_refuse(self):
        asset = self.ingest()
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A)
        with self.assertRaisesRegex(NotFound, "scenes/v1"):
            self.exporter(asset)
        self.assertEqual([], self.exporter(asset, version="ffprobe/v1")["segments"])
        with self.assertRaises(PermissionDenied):
            self.exporter(asset, workspace_id=WORKSPACE_B)


@unittest.skipUnless(importlib.util.find_spec("scenedetect"), "extra « scenes » non installé")
class TestDetectionReelle(AnalysisCase):
    """PySceneDetect retrouve les coupes d'une vidéo synthétique générée à la volée."""

    def ingerer_video(self, gris, *, images_par_plan=25):
        """Ingère une vidéo MJPEG à 25 images/s : un plan uni par niveau de gris."""
        import cv2
        import numpy

        chemin = self.tmp_path / "synthetique.avi"
        sortie = cv2.VideoWriter(str(chemin), cv2.VideoWriter_fourcc(*"MJPG"), 25.0, (320, 240))
        self.assertTrue(sortie.isOpened())
        for niveau in gris:
            for _ in range(images_par_plan):
                sortie.write(numpy.full((240, 320, 3), niveau, dtype=numpy.uint8))
        sortie.release()
        contenu = chemin.read_bytes()
        media = FakeMediaToolchain(replace(
            self.media.info, duration_ms=len(gris) * images_par_plan * 40))
        self.analysis._media = media
        reglages = replace(self.settings, upload_part_size=1 << 20)
        ingestion = make_ingestion(self.store, self.objects, media, reglages, self.clock)
        ticket = ingestion.begin_upload(
            self.alice, workspace_id=WORKSPACE_A, filename="synthetique.avi",
            declared_size=len(contenu), production_id=PRODUCTION_A, mime_type="video/x-msvideo")
        for numero, partie in enumerate(chunks(contenu, reglages.upload_part_size), start=1):
            ingestion.upload_part(self.alice, ticket["session_id"], numero, partie)
        return ingestion.complete_upload(self.alice, ticket["session_id"])

    def bornes(self, asset):
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=SceneAnalyzer())
        export = self.analysis.export_timecodes(asset.id, workspace_id=WORKSPACE_A,
                                                analyzer_version="scenes/v1")
        return [(s["start_ms"], s["end_ms"]) for s in export["segments"]]

    def test_les_coupes_franches_sont_detectees(self):
        self.assertEqual([(0, 1_000), (1_000, 2_000), (2_000, 3_000)],
                         self.bornes(self.ingerer_video((10, 240, 60))))

    def test_une_video_sans_coupe_est_une_seule_scene(self):
        self.assertEqual([(0, 2_000)], self.bornes(self.ingerer_video((128, 128))))

    def test_un_fichier_qui_n_est_pas_une_video_est_refuse(self):
        asset = self.ingest()  # octets de test, sans flux vidéo
        with self.assertRaisesRegex(InvalidRequest, "illisible"):
            self.bornes(asset)


if __name__ == "__main__":
    unittest.main()
