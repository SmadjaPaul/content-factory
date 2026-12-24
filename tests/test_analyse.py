"""Pipeline d'analyse (PLT-996) : contrat versionné, rapport ffprobe, index de segments.

La tranche 1 pose le socle : un rush déjà ingéré produit un rapport technique
(``FfmpegToolchain.probe``) et un index de segments persistés, avec des jobs
idempotents, rejouables après échec (reprises bornées), rattachés à l'asset
original et cloisonnés par workspace. Aucun moteur de transcription ni PySceneDetect ici.
"""

import json
import re
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, Mapping

from content_factory.analysis import (
    ANALYSIS_VERSION,
    AnalysisJob,
    AnalysisService,
    Segment,
    SegmentDraft,
    TechnicalReport,
)
from content_factory.errors import ConflictError, InvalidRequest, NotFound, PermissionDenied
from content_factory.media import MediaInfo
from content_factory.models import Asset, row_to_asset
from content_factory.retention import RetentionService
from content_factory.schema import load_schema, validate_instance

from .helpers import (
    EPOCH, FakeMediaToolchain, PRODUCTION_A, StorageCase, WORKSPACE_A, WORKSPACE_B, chunks,
    make_ingestion, seed_workspace,
)

PAYLOAD = b"rush-video-bytes" * 32

SCHEMA = Path(__file__).resolve().parents[1] / "content_factory" / "schema.sql"
CREATE_TABLE = re.compile(r"CREATE TABLE (\w+) \((.*?)\);", re.S)
CONTRAINTES = ("UNIQUE", "PRIMARY", "FOREIGN", "CHECK", "CONSTRAINT")


def conforme(definition: str, payload: dict) -> list[str]:
    """Valide un document contre une définition du schéma d'analyse versionné."""
    schema = load_schema("analysis.schema.json")
    return validate_instance(payload, {"$ref": f"#/$defs/{definition}"}, root=schema)


def tables_sql() -> dict[str, dict[str, str]]:
    """Tables du schéma SQL : nom de colonne et type déclaré."""
    tables: dict[str, dict[str, str]] = {}
    for nom, corps in CREATE_TABLE.findall(SCHEMA.read_text(encoding="utf-8")):
        colonnes: dict[str, str] = {}
        for partie in _parties(corps):
            mots = partie.split()
            if mots[0].upper() in CONTRAINTES:
                continue
            colonnes[mots[0]] = mots[1]
        tables[nom] = colonnes
    return tables


def _parties(corps: str) -> list[str]:
    """Découpe le corps d'une table sur les virgules de premier niveau."""
    parties, niveau, courant = [], 0, ""
    for caractere in corps:
        if caractere == "(":
            niveau += 1
        elif caractere == ")":
            niveau -= 1
        if caractere == "," and niveau == 0:
            parties.append(courant)
            courant = ""
        else:
            courant += caractere
    parties.append(courant)
    return [partie.strip() for partie in parties if partie.strip()]


def lignes_analyse() -> dict[str, dict[str, Any]]:
    """Lignes écrites par le pipeline d'analyse, telles qu'elles sont persistées."""
    rapport = TechnicalReport.from_media(
        MediaInfo(duration_ms=300_000, codec="h264", width=1920, height=1080,
                  fps=25.0, container="mov,mp4,m4a"),
        workspace_id=WORKSPACE_A, asset_id="asset-a", original_asset_id="asset-a",
        analyzer_version="ffprobe/v1", produced_at=EPOCH)
    job = AnalysisJob(workspace_id=WORKSPACE_A, asset_id="asset-a",
                      original_asset_id="asset-a", analyzer_version="ffprobe/v1")
    segment = Segment(id="segment_" + "0" * 32, workspace_id=WORKSPACE_A,
                      original_asset_id="asset-a", asset_id="asset-a",
                      analysis_id="analysis_" + "0" * 32, analyzer_version="ffprobe/v1",
                      start_ms=0, end_ms=1_000, source="scene")
    return {"analysis_jobs": job.to_row(), "analysis_reports": rapport.to_row(),
            "analysis_segments": segment.to_row()}


class FakeSceneAnalyzer:
    """Analyseur factice (tranche 3) : segments de scènes déterministes."""

    def __init__(self, segments=(), *, version: str = "scenes/v1", fail_times: int = 0,
                 error: str = "détection impossible") -> None:
        self.version = version
        self.segments = tuple(segments)
        self.fail_times = fail_times
        self.error = error
        self.calls = 0

    def analyze(self, path, report):
        """Produit les segments candidats ; échoue les ``fail_times`` premiers appels."""
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise InvalidRequest(self.error)
        return self.segments


class MagasinRelais:
    """Relaie tout au magasin réel ; base des magasins qui injectent un aléa."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def __getattr__(self, nom: str) -> Any:
        return getattr(self.store, nom)


class MagasinEcriturePartielle(MagasinRelais):
    """Fait échouer une fois l'insertion du second segment, au milieu de la publication."""

    injecte = False

    def update_if(self, table: str, row_id: str, *, expected: Mapping[str, Any],
                  values: Mapping[str, Any], inserts: Any = ()) -> bool:
        lignes = [(cible, dict(row)) for cible, row in inserts]
        segments = [row for cible, row in lignes if cible == "analysis_segments"]
        if len(segments) > 1 and not self.injecte:
            self.injecte = True
            segments[1]["id"] = segments[0]["id"]  # viole la clé primaire
        return self.store.update_if(table, row_id, expected=expected, values=values,
                                    inserts=lignes)


class MagasinIntercale(MagasinRelais):
    """Exécute une action une seule fois, juste avant une opération du magasin."""

    def __init__(self, store: Any, operation: str, action: Callable[[], Any]) -> None:
        super().__init__(store)
        self.operation, self.action = operation, action

    def __getattr__(self, nom: str) -> Any:
        if nom == self.operation and self.action is not None:
            action, self.action = self.action, None
            action()
        return super().__getattr__(nom)


class AnalyseurIntercale(FakeSceneAnalyzer):
    """Exécute une action pendant la détection : entrelacement déterministe, sans fil."""

    def __init__(self, segments=(), *, pendant: Callable[[], Any], **options: Any) -> None:
        super().__init__(segments, **options)
        self.pendant = pendant

    def analyze(self, path, report):
        self.pendant()
        return super().analyze(path, report)


class TestContratAnalyse(unittest.TestCase):
    """Le contrat d'analyse est versionné et refuse toute entité hors cadre."""

    def test_le_rapport_technique_respecte_le_schema_versionne(self):
        info = MediaInfo(duration_ms=300_000, codec="h264", width=1920, height=1080,
                         fps=25.0, container="mov,mp4,m4a")
        rapport = TechnicalReport.from_media(
            info, workspace_id=WORKSPACE_A, asset_id="asset-a", original_asset_id="asset-a",
            analyzer_version="ffprobe/v1", produced_at=EPOCH)
        self.assertEqual(ANALYSIS_VERSION, rapport.schema_version)
        self.assertEqual([], conforme("TechnicalReport", rapport.to_row()))

    def test_un_segment_valide_respecte_le_schema(self):
        segment = Segment(id="segment_" + "0" * 32, workspace_id=WORKSPACE_A,
                          original_asset_id="asset-original", asset_id="asset-original",
                          analysis_id="analysis_" + "0" * 32, analyzer_version="scenes/v1",
                          start_ms=0, end_ms=1_500, source="scene")
        self.assertEqual([], conforme("Segment", segment.to_row()))

    def test_un_segment_hors_contrat_est_refuse(self):
        defauts = {"id": "segment_" + "0" * 32, "workspace_id": WORKSPACE_A,
                   "original_asset_id": "asset-original", "asset_id": "asset-original",
                   "analysis_id": "analysis_" + "0" * 32, "analyzer_version": "scenes/v1",
                   "start_ms": 0, "end_ms": 1_000, "source": "scene"}
        for champ, valeur in (("end_ms", 0), ("start_ms", -1), ("source", "Scene!"),
                              ("source", ""), ("original_asset_id", "")):
            with self.subTest(champ=champ, valeur=valeur):
                with self.assertRaises(InvalidRequest):
                    Segment(**{**defauts, champ: valeur})

    def test_un_job_hors_contrat_est_refuse(self):
        defauts = {"workspace_id": WORKSPACE_A, "asset_id": "asset-original",
                   "original_asset_id": "asset-original", "analyzer_version": "scenes/v1"}
        job = AnalysisJob(**defauts)
        self.assertEqual("pending", job.state)
        self.assertEqual([], conforme("AnalysisJob", job.to_row()))
        for champ, valeur in (("analyzer_version", "pas-une-version"), ("state", "inconnu"),
                              ("asset_id", "")):
            with self.subTest(champ=champ, valeur=valeur):
                with self.assertRaises(InvalidRequest):
                    AnalysisJob(**{**defauts, champ: valeur})


class TestSchemaSql(unittest.TestCase):
    """Le schéma SQL décrit les tables et les colonnes écrites par le pipeline."""

    def test_les_tables_d_analyse_sont_definies_dans_le_schema_sql(self):
        tables = tables_sql()
        for nom in ("analysis_jobs", "analysis_reports", "analysis_segments"):
            with self.subTest(table=nom):
                self.assertIn(nom, tables)

    def test_les_colonnes_ecrites_sont_declenchees_dans_le_schema_sql(self):
        tables = tables_sql()
        for table, row in lignes_analyse().items():
            with self.subTest(table=table):
                self.assertEqual(set(row), set(tables[table]))

    def test_les_identifiants_d_analyse_sont_de_type_text(self):
        tables = tables_sql()
        for nom in ("analysis_jobs", "analysis_reports", "analysis_segments"):
            with self.subTest(table=nom):
                self.assertEqual("text", tables[nom]["id"])
        # Les identifiants produits par l'analyse ne sont pas des uuid.
        self.assertEqual("text", tables["analysis_jobs"]["report_id"])
        self.assertEqual("text", tables["analysis_segments"]["analysis_id"])

    def test_le_job_d_analyse_est_unique_par_asset_et_par_version(self):
        tables = CREATE_TABLE.findall(SCHEMA.read_text(encoding="utf-8"))
        jobs = next(corps for nom, corps in tables if nom == "analysis_jobs")
        self.assertIn("UNIQUE (workspace_id, asset_id, analyzer_version)", jobs)

    def test_la_migration_garde_le_defaut_de_words_jusqu_au_deploiement(self):
        doc = (SCHEMA.parents[1] / "docs" / "pipeline-analyse.md").read_text(encoding="utf-8")
        etapes = re.findall(r"\*\*(Avant|Après)\*\* le déploiement.*?```sql\n(.*?)```", doc, re.S)
        self.assertEqual(["Avant", "Après"], [moment for moment, _ in etapes])
        self.assertEqual(2, doc.count("```sql"))
        (_, avant), (_, apres) = etapes
        # L'ancien code insère sans `words` : le défaut doit exister tant qu'il tourne.
        self.assertRegex(avant, r"ADD COLUMN words jsonb NOT NULL DEFAULT '\[\]'")
        self.assertNotIn("DROP", avant)
        self.assertRegex(apres, r"ALTER COLUMN words DROP DEFAULT;")
        # Colonnes et types ajoutés : ceux que `schema.sql` déclare pour la parole.
        ajoutees = dict(re.findall(r"ADD COLUMN (\w+) (\w+)", avant))
        self.assertEqual({"text": "text", "speaker": "text", "words": "jsonb"}, ajoutees)
        self.assertLessEqual(ajoutees.items(), tables_sql()["analysis_segments"].items())


class AnalysisCase(StorageCase):
    """Base des tests d'analyse : ingestion réelle sur magasin mémoire."""

    def setUp(self) -> None:
        super().setUp()
        self.media = FakeMediaToolchain()
        self.ingestion = make_ingestion(self.store, self.objects, self.media, self.settings,
                                        self.clock)
        self.alice = seed_workspace(self.store, workspace_id=WORKSPACE_A,
                                    subject="alice@example.org", role="editor",
                                    production_id=PRODUCTION_A)
        seed_workspace(self.store, workspace_id=WORKSPACE_B, subject="bob@example.org",
                       role="admin")
        self.analysis = AnalysisService(store=self.store, objects=self.objects, media=self.media,
                                        settings=self.settings, clock=self.clock)

    def ingest(self) -> Asset:
        """Déroule un upload complet du rush de référence."""
        ticket = self.ingestion.begin_upload(
            self.alice, workspace_id=WORKSPACE_A, filename="rush-01.mov",
            declared_size=len(PAYLOAD), production_id=PRODUCTION_A,
            mime_type="video/quicktime")
        for number, part in enumerate(chunks(PAYLOAD, self.settings.upload_part_size), start=1):
            self.ingestion.upload_part(self.alice, ticket["session_id"], number, part)
        return self.ingestion.complete_upload(self.alice, ticket["session_id"])

    def proxy(self, original: Asset) -> Asset:
        """Asset dérivé (proxy) rattaché à l'original ingéré."""
        enfants = [row_to_asset(row) for row in self.store.list("assets",
                                                                parent_asset_id=original.id)]
        return next(enfant for enfant in enfants if enfant.kind == "proxy")


class TestRapportTechnique(AnalysisCase):
    """Un rush ingéré produit un rapport technique et un index de segments."""

    def test_un_rush_ingere_produit_un_rapport_et_un_index(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_200, "scene"),
                                       SegmentDraft(1_200, 3_000, "scene")])
        job = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual(("succeeded", 1, None), (job.state, job.attempts, job.error))

        rapport = self.analysis.report_for(asset.id, workspace_id=WORKSPACE_A)
        self.assertEqual((300_000, "h264", 1920, 1080, 25.0, "mov,mp4,m4a"),
                         (rapport.duration_ms, rapport.codec, rapport.width, rapport.height,
                          rapport.fps, rapport.container))
        self.assertEqual((asset.id, asset.id),
                         (rapport.asset_id, rapport.original_asset_id))
        self.assertEqual([], conforme("TechnicalReport", rapport.to_row()))

        segments = self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)
        self.assertEqual([(0, 1_200, "scene"), (1_200, 3_000, "scene")],
                         [(s.start_ms, s.end_ms, s.source) for s in segments])
        self.assertEqual(2, job.segment_count)

    def test_le_rapport_vient_de_ffprobe_etreste_en_metadonnees(self):
        asset = self.ingest()
        avant = self.media.calls.count("probe")
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A)
        self.assertEqual(avant + 1, self.media.calls.count("probe"))
        lignes = self.store.list("analysis_reports", asset_id=asset.id)
        self.assertEqual(1, len(lignes))
        self.assertEqual([], conforme("TechnicalReport", lignes[0]))
        json.dumps(lignes[0])  # aucune valeur binaire en base

    def test_sans_analyseur_le_rapport_technique_suffit(self):
        asset = self.ingest()
        job = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A)
        self.assertEqual("succeeded", job.state)
        self.assertEqual(0, job.segment_count)
        self.assertIsNotNone(self.analysis.report_for(asset.id, workspace_id=WORKSPACE_A))
        self.assertEqual([], self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A))


class TestIdempotence(AnalysisCase):
    """Rejouer le même asset avec la même version d'analyseur ne duplique rien."""

    def test_rejouer_le_meme_asset_ne_cree_pas_de_doublon(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene"),
                                       SegmentDraft(1_000, 2_000, "scene")])
        avant = self.media.calls.count("probe")
        premier = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        second = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual(premier.id, second.id)
        self.assertEqual("succeeded", second.state)
        self.assertEqual(1, analyseur.calls)
        # Le rejeu n'a ni relancé ffprobe ni créé de nouvelle ligne.
        self.assertEqual(avant + 1, self.media.calls.count("probe"))
        self.assertEqual(1, len(self.store.list("analysis_jobs", asset_id=asset.id)))
        self.assertEqual(1, len(self.store.list("analysis_reports", asset_id=asset.id)))
        self.assertEqual(2, len(self.store.list("analysis_segments", asset_id=asset.id)))

    def test_une_version_d_analyseur_differente_produit_une_nouvelle_analyse(self):
        asset = self.ingest()
        scenes = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene")], version="scenes/v1")
        parole = FakeSceneAnalyzer([SegmentDraft(0, 500, "speech")], version="parole/v1")
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=scenes)
        self.clock.advance(1.0)
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=parole)
        self.assertEqual(2, len(self.store.list("analysis_jobs", asset_id=asset.id)))
        self.assertEqual(2, len(self.store.list("analysis_reports", asset_id=asset.id)))
        # L'index par défaut réunit les analyseurs, et reste filtrable par version.
        self.assertEqual(["speech", "scene"], [s.source for s in
                                      self.analysis.segments_for(asset.id,
                                                                 workspace_id=WORKSPACE_A)])
        self.assertEqual(["scene"], [s.source for s in self.analysis.segments_for(
            asset.id, workspace_id=WORKSPACE_A, analyzer_version="scenes/v1")])

    def test_l_index_garde_la_derniere_analyse_de_chaque_analyseur(self):
        asset = self.ingest()
        for analyseur in (FakeSceneAnalyzer([SegmentDraft(0, 500, "speech")], version="parole/v1"),
                          FakeSceneAnalyzer([SegmentDraft(0, 1_000)], version="scenes/v1"),
                          FakeSceneAnalyzer([SegmentDraft(0, 2_000)], version="scenes/v2"),
                          None):  # rapport technique seul, sans segment
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
            self.clock.advance(1.0)
        # scenes/v2 remplace scenes/v1 ; ni lui ni le rapport ne masquent la parole.
        self.assertEqual([("parole/v1", 500), ("scenes/v2", 2_000)], [
            (s.analyzer_version, s.end_ms)
            for s in self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)])


class TestRepriseApresEchec(AnalysisCase):
    """Un échec est visible, ne laisse rien de publié et reste rejouable (borné)."""

    def test_un_echec_est_visible_et_rejouable(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene")], fail_times=1)
        with self.assertRaises(InvalidRequest):
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)

        jobs = self.analysis.jobs(workspace_id=WORKSPACE_A, asset_id=asset.id)
        self.assertEqual(1, len(jobs))
        echec = jobs[0]
        self.assertEqual(("failed", 1), (echec.state, echec.attempts))
        self.assertIn("détection impossible", echec.error)
        self.assertEqual("failed", self.analysis.job(echec.id, workspace_id=WORKSPACE_A).state)
        self.assertIsNone(self.analysis.report_for(asset.id, workspace_id=WORKSPACE_A))
        self.assertEqual([], self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A))

        repris = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual((echec.id, "succeeded", 2, None),
                         (repris.id, repris.state, repris.attempts, repris.error))
        self.assertIsNotNone(self.analysis.report_for(asset.id, workspace_id=WORKSPACE_A))
        self.assertEqual(1, len(self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)))

    def test_un_caractere_nul_n_atteint_pas_la_base(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer(fail_times=1, error="flux\x00 illisible")
        with self.assertRaises(InvalidRequest):
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual("flux illisible", self.analysis.jobs(workspace_id=WORKSPACE_A)[0].error)

    def test_une_ecriture_partielle_ne_duplique_rien_a_la_reprise(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene"),
                                       SegmentDraft(1_000, 2_000, "scene")])
        magasin = MagasinEcriturePartielle(self.store)
        service = AnalysisService(store=magasin, objects=self.objects, media=self.media,
                                  settings=self.settings, clock=self.clock)
        # L'insertion du second segment échoue : l'essai en échec ne publie rien.
        with self.assertRaises(ConflictError):
            service.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual([], magasin.list("analysis_reports", asset_id=asset.id))
        self.assertEqual([], magasin.list("analysis_segments", asset_id=asset.id))
        self.assertEqual([], service.segments_for(asset.id, workspace_id=WORKSPACE_A))

        repris = service.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual(("succeeded", 2), (repris.state, repris.attempts))
        # La reprise renvoie exactement deux segments et un seul rapport.
        self.assertEqual(2, len(service.segments_for(asset.id, workspace_id=WORKSPACE_A)))
        self.assertEqual(1, len(magasin.list("analysis_reports", asset_id=asset.id)))
        self.assertEqual(2, len(magasin.list("analysis_segments", asset_id=asset.id)))
        self.assertEqual([(0, 1_000), (1_000, 2_000)],
                         [(s.start_ms, s.end_ms) for s in
                          service.segments_for(asset.id, workspace_id=WORKSPACE_A)])

    def test_le_nombre_de_reprises_est_borne(self):
        asset = self.ingest()
        service = AnalysisService(store=self.store, objects=self.objects, media=self.media,
                                  settings=self.settings, clock=self.clock, max_attempts=2)
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene")], fail_times=99)
        for _ in range(2):
            with self.assertRaises(InvalidRequest):
                service.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        job = service.jobs(workspace_id=WORKSPACE_A, asset_id=asset.id)[0]
        self.assertEqual(("failed", 2, 2), (job.state, job.attempts, job.max_attempts))
        with self.assertRaises(ConflictError):
            service.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual(2, analyseur.calls)
        self.assertEqual(2, service.job(job.id, workspace_id=WORKSPACE_A).attempts)


class TestConcurrence(AnalysisCase):
    """Un seul essai détient un job ; un essai dépossédé n'écrit et n'efface rien."""

    PLANS = (SegmentDraft(0, 1_000, "scene"), SegmentDraft(1_000, 2_000, "scene"))

    def service(self, store: Any = None, **options: Any) -> AnalysisService:
        return AnalysisService(store=store or self.store, objects=self.objects, media=self.media,
                               settings=self.settings, clock=self.clock, lease_seconds=60.0,
                               **options)

    def lancer(self, analyseur: Any, service: AnalysisService | None = None) -> AnalysisJob:
        return (service or self.service()).analyze(self.asset.id, workspace_id=WORKSPACE_A,
                                                   analyzer=analyseur)

    def setUp(self) -> None:
        super().setUp()
        self.asset = self.ingest()

    def lignes(self) -> tuple[Any, ...]:
        """Contenu complet des tables d'analyse."""
        return tuple(self.store.list(table) for table in
                     ("analysis_jobs", "analysis_reports", "analysis_segments"))

    def exiger_publie(self, essais: int) -> None:
        """Le job a réussi à l'essai donné, avec un rapport et les deux plans."""
        (job,), rapports, segments = self.lignes()
        self.assertEqual(("succeeded", essais, 2),
                         (job["state"], job["attempts"], job["segment_count"]))
        self.assertEqual([job["report_id"]], [rapport["id"] for rapport in rapports])
        self.assertEqual(2, len(segments))
        self.assertEqual([(0, 1_000), (1_000, 2_000)], [
            (s.start_ms, s.end_ms)
            for s in self.service().segments_for(self.asset.id, workspace_id=WORKSPACE_A)])

    def reprise(self) -> None:
        """Un autre essai reprend le job après expiration du délai, et réussit."""
        self.clock.advance(60.0)
        self.lancer(FakeSceneAnalyzer(self.PLANS))
        self.apres_reprise = self.lignes()

    def test_un_job_en_cours_est_refuse(self):
        second = FakeSceneAnalyzer(self.PLANS)

        def concurrent():
            self.clock.advance(59.0)
            with self.assertRaisesRegex(ConflictError, "déjà en cours"):
                self.lancer(second)

        job = self.lancer(AnalyseurIntercale(self.PLANS, pendant=concurrent))
        self.assertEqual(0, second.calls)
        self.assertEqual(("succeeded", 1), (job.state, job.attempts))
        self.exiger_publie(essais=1)

    def test_un_essai_depossede_ne_publie_rien(self):
        with self.assertRaisesRegex(ConflictError, "ne détient plus"):
            self.lancer(AnalyseurIntercale([SegmentDraft(5, 6, "scene")], pendant=self.reprise))
        self.assertEqual(self.apres_reprise, self.lignes())
        self.exiger_publie(essais=2)

    def test_l_echec_d_un_essai_depossede_n_ecrase_pas_le_succes(self):
        with self.assertLogs("content_factory.analysis", "WARNING"), \
                self.assertRaisesRegex(InvalidRequest, "détection impossible"):
            self.lancer(AnalyseurIntercale(self.PLANS, pendant=self.reprise, fail_times=1))
        self.assertEqual(self.apres_reprise, self.lignes())
        self.exiger_publie(essais=2)

    def test_un_essai_depossede_n_interrompt_pas_l_essai_en_cours(self):
        def ancien_essai_pendant_le_nouveau():
            # L'essai 1 reprend la main et échoue pendant que l'essai 2 travaille.
            with self.assertLogs("content_factory.analysis", "WARNING"):
                self.service()._enregistrer_echec(self.essai_1, RuntimeError("tardif"))
            (job,), _, _ = self.lignes()
            self.assertEqual(("running", 2), (job["state"], job["attempts"]))

        def nouvel_essai():
            self.essai_1 = self.service().jobs(workspace_id=WORKSPACE_A)[0]
            self.clock.advance(60.0)
            self.lancer(AnalyseurIntercale(self.PLANS, pendant=ancien_essai_pendant_le_nouveau))

        with self.assertRaises(ConflictError):
            self.lancer(AnalyseurIntercale(self.PLANS, pendant=nouvel_essai))
        self.exiger_publie(essais=2)

    def test_deux_premiers_lancements_ne_creent_qu_un_job(self):
        magasin = MagasinIntercale(self.store, "insert_if_absent",
                                   lambda: self.lancer(FakeSceneAnalyzer(self.PLANS)))
        perdant = FakeSceneAnalyzer(self.PLANS)
        job = self.lancer(perdant, self.service(magasin))
        self.assertEqual(("succeeded", 1, 0), (job.state, job.attempts, perdant.calls))
        self.exiger_publie(essais=1)

    def test_deux_reprises_simultanees_n_en_reservent_qu_une(self):
        with self.assertRaises(InvalidRequest):
            self.lancer(FakeSceneAnalyzer(fail_times=1))
        # La copie lue par le perdant (`failed`, essai 1) est périmée quand il réserve.
        magasin = MagasinIntercale(self.store, "update_if",
                                   lambda: self.lancer(FakeSceneAnalyzer(self.PLANS)))
        perdant = FakeSceneAnalyzer(self.PLANS)
        with self.assertRaisesRegex(ConflictError, "autre exécution"):
            self.lancer(perdant, self.service(magasin))
        self.assertEqual(0, perdant.calls)
        self.exiger_publie(essais=2)

    def test_une_reprise_ne_prend_pas_un_job_renouvele_depuis_sa_lecture(self):
        def verifier(version: str, max_attempts: int) -> None:
            options = {"max_attempts": max_attempts}

            def tenter_de_reprendre():
                (job,) = self.store.list("analysis_jobs", analyzer_version=version)
                self.clock.advance(60.0)
                # Le détenteur renouvelle entre la lecture de la reprise et son écriture.
                magasin = MagasinIntercale(self.store, "update_if", lambda: self.store.update(
                    "analysis_jobs", job["id"], {"updated_at": self.clock()}))
                concurrent = FakeSceneAnalyzer(self.PLANS, version=version)
                with self.assertRaises(ConflictError):
                    self.lancer(concurrent, self.service(magasin, **options))
                self.assertEqual(0, concurrent.calls)

            job = self.lancer(AnalyseurIntercale(self.PLANS, pendant=tenter_de_reprendre,
                                                 version=version), self.service(**options))
            self.assertEqual(("succeeded", 1), (job.state, job.attempts))

        verifier("scenes/v1", 3)  # reprise
        verifier("scenes/v2", 1)  # constat d'interruption du dernier essai

    def test_un_dernier_essai_interrompu_devient_un_echec_visible(self):
        class Arret(BaseException):
            """Mort du processus : aucun état d'échec n'est écrit."""

        def mourir():
            raise Arret

        service = self.service(max_attempts=1)
        with self.assertRaises(Arret):
            self.lancer(AnalyseurIntercale(pendant=mourir), service)
        self.assertEqual("running", self.lignes()[0][0]["state"])
        self.clock.advance(60.0)
        for _ in range(2):  # le refus est stable
            with self.assertRaisesRegex(ConflictError, "nombre maximal"):
                self.lancer(FakeSceneAnalyzer(self.PLANS), service)
        job = service.jobs(workspace_id=WORKSPACE_A)[0]
        self.assertEqual(("failed", 1), (job.state, job.attempts))
        self.assertIn("interrompu", job.error)

    def test_un_echec_non_enregistre_laisse_une_trace(self):
        def panne():
            raise OSError("base injoignable")

        magasin = MagasinIntercale(self.store, "update_if", panne)
        with self.assertLogs("content_factory.analysis", "ERROR"), \
                self.assertRaisesRegex(InvalidRequest, "détection impossible") as capture:
            self.lancer(FakeSceneAnalyzer(fail_times=1), self.service(magasin))
        self.assertIn("échec non enregistré", capture.exception.__notes__[0])

    def attendre_battement(self) -> None:
        """Attend que le fil de renouvellement écrive l'heure courante sur le job."""
        for _ in range(500):
            if self.lignes()[0][0]["updated_at"] == self.clock():
                return
            threading.Event().wait(0.01)
        self.fail("réservation non renouvelée")

    def test_une_analyse_plus_longue_que_le_delai_garde_le_job(self):
        service = AnalysisService(store=self.store, objects=self.objects, media=self.media,
                                  settings=self.settings, clock=self.clock, lease_seconds=0.03)
        concurrent = FakeSceneAnalyzer(self.PLANS)

        def longue_analyse():
            for _ in range(3):  # trois fois le délai, à l'horloge du service
                self.clock.advance(0.03)
                self.attendre_battement()
                with self.assertRaisesRegex(ConflictError, "déjà en cours"):
                    self.lancer(concurrent, service)

        job = self.lancer(AnalyseurIntercale(self.PLANS, pendant=longue_analyse), service)
        self.assertEqual((1, 0), (job.attempts, concurrent.calls))
        self.exiger_publie(essais=1)
        self.assertFalse([fil for fil in threading.enumerate() if fil.name.startswith("bail-")])

    def test_une_panne_passagere_n_arrete_pas_le_renouvellement(self):
        def panne():
            raise OSError("base injoignable")

        magasin = MagasinIntercale(self.store, "update_if", panne)
        service = AnalysisService(store=magasin, objects=self.objects, media=self.media,
                                  settings=self.settings, clock=self.clock, lease_seconds=0.03)

        def pendant():
            self.clock.advance(0.01)
            self.attendre_battement()

        with self.assertLogs("content_factory.analysis", "ERROR") as journal:
            self.lancer(AnalyseurIntercale(self.PLANS, pendant=pendant), service)
        self.assertIn("non renouvelée", journal.output[0])
        self.exiger_publie(essais=1)

    def test_un_essai_depossede_ne_renouvelle_plus(self):
        def reprise_puis_renouvellement():
            essai_1 = self.service().jobs(workspace_id=WORKSPACE_A)[0]
            self.reprise()
            self.assertFalse(self.service()._renouveler(essai_1))

        with self.assertRaisesRegex(ConflictError, "ne détient plus"):
            self.lancer(AnalyseurIntercale(self.PLANS, pendant=reprise_puis_renouvellement))
        self.assertEqual(self.apres_reprise, self.lignes())

    def test_un_delai_nul_est_refuse(self):
        with self.assertRaises(InvalidRequest):
            AnalysisService(store=self.store, objects=self.objects, media=self.media,
                            settings=self.settings, lease_seconds=0)


class TestReferenceAssetOriginal(AnalysisCase):
    """Les segments référencent toujours l'asset original, même analysé via un proxy."""

    def test_les_segments_referencent_l_asset_original(self):
        original = self.ingest()
        proxy = self.proxy(original)
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 500, "scene"),
                                       SegmentDraft(500, 900, "scene")])
        job = self.analysis.analyze(proxy.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        self.assertEqual(original.id, job.original_asset_id)

        rapport = self.analysis.report_for(proxy.id, workspace_id=WORKSPACE_A)
        self.assertEqual((proxy.id, original.id), (rapport.asset_id, rapport.original_asset_id))
        segments = self.analysis.segments_for(proxy.id, workspace_id=WORKSPACE_A)
        self.assertEqual(2, len(segments))
        for segment in segments:
            self.assertEqual(original.id, segment.original_asset_id)
            self.assertEqual(proxy.id, segment.asset_id)
            self.assertTrue(segment.id.startswith("segment_"))
            self.assertEqual([], conforme("Segment", segment.to_row()))

    def test_un_asset_inconnu_est_signale(self):
        with self.assertRaises(NotFound):
            self.analysis.analyze("asset-inconnu", workspace_id=WORKSPACE_A)
        with self.assertRaises(NotFound):
            self.analysis.report_for("asset-inconnu", workspace_id=WORKSPACE_A)
        with self.assertRaises(NotFound):
            self.analysis.segments_for("asset-inconnu", workspace_id=WORKSPACE_A)


class TestPurgeDeLaParole(AnalysisCase):
    def test_la_purge_efface_la_parole_et_garde_les_timecodes(self):
        mots = ({"text": "Bonjour", "start_ms": 500, "end_ms": 900, "score": 0.98},)
        asset = self.ingest()
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=FakeSceneAnalyzer([
            SegmentDraft(500, 1_250, "speech", text="Bonjour.", speaker="SPEAKER_00", words=mots),
            SegmentDraft(2_000, 3_000, "speech", text="Au revoir.")], version="parole/v1"))
        self.ingestion.delete_asset(self.alice, asset.id, reason="retrait")
        retention = RetentionService(store=self.store, objects=self.objects,
                                     settings=self.settings, clock=self.clock)

        def parole():
            return [(s["start_ms"], s["text"], s["speaker"], s["words"])
                    for s in sorted(self.store.list("analysis_segments"),
                                    key=lambda s: s["start_ms"])]

        retention.purge_deleted_assets()  # rétention en cours : rien n'est effacé
        self.assertEqual("Bonjour.", parole()[0][1])
        self.clock.advance(self.settings.deleted_asset_retention_days * 86400 + 1)
        retention.purge_deleted_assets()
        self.assertEqual([(500, None, None, []), (2_000, None, None, [])], parole())
        for segment in self.store.list("analysis_segments"):
            self.assertEqual([], conforme("Segment", segment))


class TestIsolationWorkspaces(AnalysisCase):
    """Rapports, jobs et segments ne franchissent jamais la frontière du workspace."""

    def test_un_autre_workspace_ne_peut_pas_analyser_l_asset(self):
        asset = self.ingest()
        with self.assertRaises(PermissionDenied):
            self.analysis.analyze(asset.id, workspace_id=WORKSPACE_B)
        self.assertEqual([], self.store.list("analysis_jobs"))

    def test_les_rapports_et_segments_sont_cloisonnes(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene")])
        job = self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        actions = (
            lambda: self.analysis.report_for(asset.id, workspace_id=WORKSPACE_B),
            lambda: self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_B),
            lambda: self.analysis.segments_between(asset.id, workspace_id=WORKSPACE_B,
                                                   start_ms=0, end_ms=1_000),
            lambda: self.analysis.job(job.id, workspace_id=WORKSPACE_B),
            lambda: self.analysis.analyze(asset.id, workspace_id=WORKSPACE_B),
        )
        for action in actions:
            with self.assertRaises(PermissionDenied):
                action()
        self.assertEqual([], self.analysis.jobs(workspace_id=WORKSPACE_B))
        self.assertEqual(1, len(self.analysis.segments_for(asset.id, workspace_id=WORKSPACE_A)))

    def test_l_index_est_interrogeable_par_intervalle(self):
        asset = self.ingest()
        analyseur = FakeSceneAnalyzer([SegmentDraft(0, 1_000, "scene"),
                                       SegmentDraft(1_000, 2_500, "scene"),
                                       SegmentDraft(4_000, 5_000, "scene")])
        self.analysis.analyze(asset.id, workspace_id=WORKSPACE_A, analyzer=analyseur)
        debut_fin = lambda debut, fin: [(s.start_ms, s.end_ms) for s in self.analysis.segments_between(
            asset.id, workspace_id=WORKSPACE_A, start_ms=debut, end_ms=fin)]
        self.assertEqual([(0, 1_000), (1_000, 2_500)], debut_fin(900, 1_500))
        self.assertEqual([(4_000, 5_000)], debut_fin(3_000, 4_500))
        self.assertEqual([], debut_fin(2_500, 4_000))
        with self.assertRaises(InvalidRequest):
            debut_fin(1_000, 1_000)
        with self.assertRaises(InvalidRequest):
            debut_fin(-1, 1_000)
