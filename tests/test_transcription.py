"""Transcription WhisperX (PLT-999) : sortie simulée, sans dépendance, modèle ni réseau.

La transcription réelle et le benchmark sont des preuves RUNTIME (PLT-871).
"""

import contextlib
import io
import os
import sys
import tomllib
import unittest
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from content_factory import benchmark
from content_factory.errors import DependencyMissing, InvalidRequest
from content_factory.retention import RetentionService
from content_factory.transcription import (
    MODELE_DIARISATION, MODELE_PAROLE, MODELES_ALIGNEMENT, WHISPERX_VERSION, WhisperXAnalyzer,
)

from .helpers import FakeMediaToolchain, WORKSPACE_A
from .test_analyse import AnalysisCase, conforme

RACINE = Path(__file__).resolve().parents[1]
MODELES = (MODELE_PAROLE, *MODELES_ALIGNEMENT.values(), MODELE_DIARISATION)

ALIGNES = (
    {"start": 0.5, "end": 1.2504, "text": " Bonjour à 20 h.", "words": [
        {"word": "Bonjour", "start": 0.5, "end": 0.9, "score": 0.98},
        {"word": "à", "start": 0.95, "end": 1.0},
        {"word": "20"}]},
    {"start": 2.0, "end": 3.0, "text": "Au revoir.", "words": []})


class WhisperXSimule:
    """Modules ``whisperx``, ``huggingface_hub`` et ``nltk`` simulés, installés par ``with``."""

    def __init__(self, segments=ALIGNES, *, langue="fr", version=WHISPERX_VERSION, absents=(),
                 punkt=True, ffmpeg=True, erreur_audio=None, erreur_modele=None,
                 erreur_alignement=None):
        def snapshot_download(depot, *, revision, local_files_only):
            assert local_files_only, "aucun téléchargement n'est permis"
            if depot in absents:
                raise FileNotFoundError(depot)
            return f"/cache/{depot}/{revision}"

        def version_installee(_):
            if version is None:
                raise metadata.PackageNotFoundError("whisperx")
            return version

        segments = [dict(segment) for segment in segments]
        self.module = ModuleType("whisperx")
        self.module.setup_logging = mock.Mock()
        self.module.load_audio = mock.Mock(return_value="audio", side_effect=erreur_audio)
        self.parole = mock.Mock()
        self.parole.transcribe.return_value = {"segments": segments, "language": langue}
        self.module.load_model = mock.Mock(return_value=self.parole, side_effect=erreur_modele)
        self.module.load_align_model = mock.Mock(
            side_effect=erreur_alignement or (lambda langue, *_, **__: (f"modele-{langue}",
                                                                        "donnees")))
        self.module.align = mock.Mock(return_value={"segments": segments})
        self.module.assign_word_speakers = mock.Mock(side_effect=lambda tours, resultat: {
            "segments": [{**segment, "speaker": tours} for segment in resultat["segments"]]})
        self.diarize = ModuleType("whisperx.diarize")
        self.diarize.DiarizationPipeline = mock.Mock(
            return_value=mock.Mock(return_value="SPEAKER_00"))
        find = mock.Mock(side_effect=None if punkt else LookupError("punkt_tab"))
        self._patches = (
            mock.patch.dict(sys.modules, {
                "whisperx": self.module, "whisperx.diarize": self.diarize,
                "huggingface_hub": SimpleNamespace(snapshot_download=snapshot_download),
                "nltk": SimpleNamespace(data=SimpleNamespace(find=find))}),
            mock.patch.object(metadata, "version", version_installee),
            mock.patch("shutil.which", return_value="/bin/ffmpeg" if ffmpeg else None),
            mock.patch.dict(os.environ))

    def __enter__(self):
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *_):
        for patch in reversed(self._patches):
            patch.stop()


class TestPrerequis(unittest.TestCase):
    """Tout prérequis absent est une erreur explicite, avant tout job."""

    def test_un_prerequis_absent_est_explicite(self):
        for simulation, message in (
                ({"version": None}, "extra « whisperx ».*absent"),
                ({"version": "3.7.0"}, "version 3.7.0 installée"),
                ({"ffmpeg": False}, "« ffmpeg » introuvable"),
                ({"punkt": False}, "punkt_tab"),
                ({"absents": [MODELE_PAROLE.depot]}, "faster-whisper-small.*absent du cache"),
                ({"absents": [MODELES_ALIGNEMENT["fr"].depot]}, "french.*absent du cache"),
                ({"erreur_modele": ImportError("torch")}, "chargement impossible"),
                # Téléchargement partiel : le dossier existe, le modèle ne se charge pas.
                ({"erreur_alignement": ValueError("align_model")}, "chargement impossible")):
            with self.subTest(message=message), WhisperXSimule(**simulation), \
                    self.assertRaisesRegex(DependencyMissing, message):
                WhisperXAnalyzer()

    def test_l_extra_epingle_la_version_de_l_analyseur(self):
        projet = tomllib.loads((RACINE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        extra = projet["optional-dependencies"]["whisperx"]
        self.assertIn(f"whisperx=={WHISPERX_VERSION}", extra)
        self.assertTrue(all("==" in dependance for dependance in extra))

    def test_la_doc_cite_chaque_modele_a_sa_revision(self):
        doc = (RACINE / "docs" / "pipeline-analyse.md").read_text(encoding="utf-8")
        for modele in MODELES:
            self.assertIn(f"{modele.depot} --revision {modele.revision}", doc)

    def test_la_telemetrie_de_pyannote_est_coupee(self):
        with WhisperXSimule():
            os.environ["PYANNOTE_METRICS_ENABLED"] = "true"
            WhisperXAnalyzer()
            self.assertEqual("false", os.environ["PYANNOTE_METRICS_ENABLED"])


class TestSortieSimulee(AnalysisCase):
    """Conversion de la sortie de WhisperX en segments de parole."""

    def transcrire(self, simule, *, duree_ms=300_000, **options):
        self.media.info = replace(self.media.info, duration_ms=duree_ms)
        asset = self.ingest()
        with simule:
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A,
                                  analyzer=WhisperXAnalyzer(**options))
        return self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)

    def test_la_parole_devient_des_segments_horodates(self):
        simule = WhisperXSimule()
        premier, second = self.transcrire(simule)
        self.assertEqual([], conforme("Segment", premier.to_row()))
        self.assertEqual(("whisperx/v1", "speech", 500, 1_250, "Bonjour à 20 h.", None),
                         (premier.analyzer_version, premier.source, premier.start_ms,
                          premier.end_ms, premier.text, premier.speaker))
        # Un mot sans position (« 20 ») reste dans le texte seulement.
        self.assertEqual([
            {"text": "Bonjour", "start_ms": 500, "end_ms": 900, "score": 0.98},
            {"text": "à", "start_ms": 950, "end_ms": 1_000, "score": None}], list(premier.words))
        self.assertEqual((2_000, "Au revoir."), (second.start_ms, second.text))
        # L'alignement suit la langue détectée ; la diarisation reste éteinte.
        self.assertEqual("modele-fr", simule.module.align.call_args.args[1])
        self.assertEqual([
            mock.call(langue, "cpu", model_name=f"/cache/{modele.depot}/{modele.revision}",
                      model_cache_only=True) for langue, modele in MODELES_ALIGNEMENT.items()],
            simule.module.load_align_model.call_args_list)
        simule.diarize.DiarizationPipeline.assert_not_called()

    def test_les_segments_sont_bornes_par_la_duree_du_media(self):
        segments = self.transcrire(WhisperXSimule(), duree_ms=980)
        self.assertEqual([(500, 980)], [(s.start_ms, s.end_ms) for s in segments])
        self.assertEqual(980, segments[0].words[1]["end_ms"])

    def test_un_rush_sans_parole_ne_donne_aucun_segment(self):
        simule = WhisperXSimule(segments=(), langue="nn")  # langue sans modèle : sans effet
        self.assertEqual([], self.transcrire(simule))
        self.assertEqual("succeeded", self.analysis.jobs(workspace_id=WORKSPACE_A)[0].state)

    def test_un_rush_inexploitable_est_un_echec_visible(self):
        for simulation, message in (
                ({"erreur_audio": RuntimeError("/scratch/x.mov")}, "aucune piste audio"),
                ({"langue": "de"}, "langue 'de' non prise en charge")):
            with self.subTest(message=message), self.assertRaisesRegex(InvalidRequest, message):
                self.transcrire(WhisperXSimule(**simulation))
        self.assertEqual(["failed", "failed"],
                         [job.state for job in self.analysis.jobs(workspace_id=WORKSPACE_A)])

    def test_la_purge_efface_la_parole_et_garde_les_timecodes(self):
        self.transcrire(WhisperXSimule(), diarisation=True)
        (asset,) = self.store.list("assets", kind="original")
        self.ingestion.delete_asset(self.alice, asset["id"], reason="retrait")
        retention = RetentionService(store=self.store, objects=self.objects,
                                     settings=self.settings, clock=self.clock)

        def parole():
            return [(s["start_ms"], s["text"], s["speaker"], s["words"])
                    for s in sorted(self.store.list("analysis_segments"),
                                    key=lambda s: s["start_ms"])]

        retention.purge_deleted_assets()  # rétention en cours : rien n'est effacé
        self.assertEqual("Bonjour à 20 h.", parole()[0][1])
        self.clock.advance(self.settings.deleted_asset_retention_days * 86400 + 1)
        retention.purge_deleted_assets()
        self.assertEqual([(500, None, None, []), (2_000, None, None, [])], parole())
        for segment in self.store.list("analysis_segments"):
            self.assertEqual([], conforme("Segment", segment))

    def test_la_diarisation_est_une_analyse_distincte(self):
        segments = self.transcrire(WhisperXSimule(), diarisation=True)
        self.assertEqual({("whisperx/v2", "SPEAKER_00")},
                         {(s.analyzer_version, s.speaker) for s in segments})

    def test_la_diarisation_sans_modele_est_refusee_avant_tout_job(self):
        with self.assertRaisesRegex(DependencyMissing, "diarisation non activée.*jeton"):
            self.transcrire(WhisperXSimule(absents=[MODELE_DIARISATION.depot]), diarisation=True)
        self.assertEqual([], self.analysis.jobs(workspace_id=WORKSPACE_A))


class TestBenchmark(unittest.TestCase):
    """Le script calcule durée et coût par minute, et n'invente aucune mesure."""

    def mesurer(self, duree_ms=120_000, **options):
        media = FakeMediaToolchain()
        media.info = replace(media.info, duration_ms=duree_ms)
        instants = iter((0.0, 5.0, 65.0))  # 5 s de chargement, 60 s de transcription
        analyseur = SimpleNamespace(version="whisperx/v1", analyze=lambda *_: ("a", "b"))
        return benchmark.mesurer(Path("audio.wav"), media=media, construire=lambda: analyseur,
                                 chrono=lambda: next(instants), **options)

    def test_le_cout_par_minute_exclut_le_chargement(self):
        mesure = self.mesurer(cout_horaire=3.6)
        self.assertEqual((5.0, 60.0, 30.0, 0.03, 2), tuple(mesure[champ] for champ in (
            "load_seconds", "transcription_seconds", "seconds_per_media_minute",
            "cost_per_media_minute", "segment_count")))
        self.assertGreater(mesure["peak_rss_mib"], 1)

    def test_le_chargement_de_l_alignement_n_est_pas_compte(self):
        horloge = [0.0]

        def durer(secondes, resultat):
            def appel(*_, **__):
                horloge[0] += secondes
                return resultat
            return appel

        media = FakeMediaToolchain()
        media.info = replace(media.info, duration_ms=20_000)
        with WhisperXSimule() as simule:
            simule.module.load_model.side_effect = durer(5.0, simule.parole)
            simule.module.load_align_model.side_effect = durer(10.0, ("modele", "donnees"))
            simule.module.align.side_effect = durer(4.0, {"segments": []})
            mesure = benchmark.mesurer(Path("audio.wav"), media=media, chrono=lambda: horloge[0],
                                       construire=WhisperXAnalyzer)
        self.assertEqual((25.0, 4.0, 12.0), tuple(mesure[champ] for champ in (
            "load_seconds", "transcription_seconds", "seconds_per_media_minute")))

    def test_sans_tarif_ni_duree_rien_n_est_invente(self):
        self.assertIsNone(self.mesurer()["cost_per_media_minute"])
        with self.assertRaisesRegex(InvalidRequest, "durée"):
            self.mesurer(duree_ms=0)

    def test_sans_whisperx_la_mesure_est_not_tested(self):
        erreurs, sortie = io.StringIO(), io.StringIO()
        with WhisperXSimule(version=None), \
                mock.patch.object(benchmark, "FfmpegToolchain", FakeMediaToolchain), \
                contextlib.redirect_stderr(erreurs), contextlib.redirect_stdout(sortie):
            self.assertEqual(1, benchmark.main(["audio.wav"]))
        self.assertIn("NOT_TESTED", erreurs.getvalue())
        self.assertEqual("", sortie.getvalue())


if __name__ == "__main__":
    unittest.main()
