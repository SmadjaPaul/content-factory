"""Pipeline d'analyse (PLT-996) : contrat, rapport technique, index de segments.

Socle de l'analyse d'un rush : un asset déjà ingéré produit un **rapport
technique** (issu de ``FfmpegToolchain.probe``, jamais réécrit ici) et un
**index de segments** persistés en métadonnées (aucun média binaire en base).

Le contrat est versionné (``analysis/v1``, schéma
``schemas/v1/analysis.schema.json``) : chaque document est validé avant
persistance. Les analyseurs (WhisperX en tranche 2, PySceneDetect en tranche 3)
implémentent le port :class:`Analyzer` et ne produisent que des
:class:`SegmentDraft` ; le service attribue l'identité, rattache chaque segment
à l'asset **original** et cloisonne par workspace.

Un job est identifié par ``(workspace, asset, version d'analyseur)`` : le
rejeu d'un job réussi est un no-op, un échec est visible (état ``failed`` +
erreur) et rejouable, avec un nombre de tentatives borné.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

from .config import Settings
from .errors import ConflictError, InvalidRequest, NotFound, PermissionDenied
from .media import MediaInfo
from .models import Asset, row_to_asset
from .schema import load_schema, validate_instance
from .storage import ObjectStore
from .store import MetadataStore

#: Version du contrat d'analyse (chemin du schéma versionné).
ANALYSIS_VERSION = "analysis/v1"

#: Nom du schéma versionné du contrat d'analyse.
ANALYSIS_SCHEMA = "analysis.schema.json"

#: États d'un job d'analyse.
JOB_STATES = ("pending", "running", "succeeded", "failed")

#: Sources de détection connues (extensibles : identifiant snake_case).
#: ``speech`` viendra de WhisperX (tranche 2), ``scene`` de PySceneDetect (tranche 3).
SEGMENT_SOURCES = ("speech", "scene", "silence", "manual")

_IDENTIFIANT_VERSION = re.compile(r"^[a-z][a-z0-9_]*/v[0-9]+$")
_SOURCE_DETECTION = re.compile(r"^[a-z][a-z0-9_]*$")


def _exiger_texte(valeur: Any, champ: str) -> None:
    if not isinstance(valeur, str) or not valeur:
        raise InvalidRequest(f"{champ} : texte non vide attendu")


def _exiger_bornes(start_ms: Any, end_ms: Any) -> None:
    if isinstance(start_ms, bool) or not isinstance(start_ms, int) or start_ms < 0:
        raise InvalidRequest(f"start_ms {start_ms!r} : entier positif attendu")
    if isinstance(end_ms, bool) or not isinstance(end_ms, int) or end_ms <= start_ms:
        raise InvalidRequest(f"end_ms {end_ms!r} : doit être strictement supérieur à start_ms")


def _identifiant(prefixe: str, graine: str) -> str:
    """Identifiant déterministe : même graine, même identifiant.

    La reprise d'un job réécrit donc les mêmes lignes au lieu d'en créer de
    nouvelles (le rapport et les segments d'un job ont toujours le même id).
    """
    return f"{prefixe}_{hashlib.sha256(graine.encode('utf-8')).hexdigest()[:32]}"


@dataclass(frozen=True)
class TechnicalReport:
    """Rapport technique d'un asset : sortie structurée de ffprobe (sans octets)."""

    workspace_id: str
    asset_id: str
    original_asset_id: str
    analyzer_version: str
    duration_ms: int
    codec: str
    width: int
    height: int
    fps: float
    container: str
    id: str = field(default_factory=lambda: f"report_{uuid.uuid4().hex}")
    schema_version: str = ANALYSIS_VERSION
    produced_at: float = 0.0

    def __post_init__(self) -> None:
        for champ in ("workspace_id", "asset_id", "original_asset_id"):
            _exiger_texte(getattr(self, champ), champ)
        if not _IDENTIFIANT_VERSION.match(self.analyzer_version or ""):
            raise InvalidRequest(f"analyzer_version {self.analyzer_version!r} : identifiant invalide")
        if self.duration_ms < 0 or self.width < 0 or self.height < 0 or self.fps < 0:
            raise InvalidRequest("rapport technique : valeurs négatives interdites")

    @classmethod
    def from_media(cls, info: MediaInfo, *, workspace_id: str, asset_id: str,
                   original_asset_id: str, analyzer_version: str,
                   produced_at: float, report_id: Optional[str] = None) -> "TechnicalReport":
        """Construit le rapport depuis les métadonnées techniques de ``probe``.

        ``report_id`` permet un identifiant déterministe : la reprise d'un job
        réécrit le même rapport au lieu d'en publier un second.
        """
        return cls(id=report_id or f"report_{uuid.uuid4().hex}", workspace_id=workspace_id,
                   asset_id=asset_id, original_asset_id=original_asset_id,
                   analyzer_version=analyzer_version, duration_ms=int(info.duration_ms),
                   codec=str(info.codec), width=int(info.width), height=int(info.height),
                   fps=float(info.fps), container=str(info.container), produced_at=produced_at)

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Segment:
    """Segment détecté dans un asset : référence l'asset **original**."""

    id: str
    workspace_id: str
    original_asset_id: str
    asset_id: str
    analysis_id: str
    analyzer_version: str
    start_ms: int
    end_ms: int
    source: str

    def __post_init__(self) -> None:
        for champ in ("id", "workspace_id", "original_asset_id", "asset_id", "analysis_id"):
            _exiger_texte(getattr(self, champ), champ)
        if not _IDENTIFIANT_VERSION.match(self.analyzer_version or ""):
            raise InvalidRequest(f"analyzer_version {self.analyzer_version!r} : identifiant invalide")
        if not _SOURCE_DETECTION.match(self.source or ""):
            raise InvalidRequest(f"source de détection {self.source!r} : identifiant invalide")
        _exiger_bornes(self.start_ms, self.end_ms)

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SegmentDraft:
    """Segment candidat produit par un analyseur (sans identité ni asset)."""

    start_ms: int
    end_ms: int
    source: str = "scene"

    def __post_init__(self) -> None:
        _exiger_bornes(self.start_ms, self.end_ms)
        if not _SOURCE_DETECTION.match(self.source or ""):
            raise InvalidRequest(f"source de détection {self.source!r} : identifiant invalide")


class Analyzer(Protocol):
    """Port d'analyseur : les tranches 2 et 3 l'implémentent.

    ``version`` entre dans la clé d'idempotence du job ; ``analyze`` reçoit le
    fichier de travail (copie temporaire du média) et le rapport technique déjà
    établi, et retourne les segments candidats.
    """

    version: str

    def analyze(self, path: Path, report: TechnicalReport) -> Iterable[SegmentDraft]: ...


class TechnicalAnalyzer:
    """Analyseur de la tranche 1 : rapport ffprobe seul, aucun segment détecté."""

    version = "ffprobe/v1"

    def analyze(self, path: Path, report: TechnicalReport) -> Iterable[SegmentDraft]:
        return ()


@dataclass(frozen=True)
class AnalysisJob:
    """Job d'analyse : état, erreur et nombre de tentatives borné."""

    workspace_id: str
    asset_id: str
    original_asset_id: str
    analyzer_version: str
    id: str = field(default_factory=lambda: f"analysis_{uuid.uuid4().hex}")
    state: str = "pending"
    attempts: int = 0
    max_attempts: int = 3
    error: Optional[str] = None
    report_id: Optional[str] = None
    segment_count: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        for champ in ("workspace_id", "asset_id", "original_asset_id"):
            _exiger_texte(getattr(self, champ), champ)
        if not _IDENTIFIANT_VERSION.match(self.analyzer_version or ""):
            raise InvalidRequest(f"analyzer_version {self.analyzer_version!r} : identifiant invalide")
        if self.state not in JOB_STATES:
            raise InvalidRequest(f"état de job inconnu : {self.state!r}")
        if self.max_attempts < 1 or self.attempts < 0:
            raise InvalidRequest("job d'analyse : tentatives invalides")

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


def _row_to(model: type, row: Mapping[str, Any]) -> Any:
    """Construit un objet du contrat depuis une ligne de métadonnées."""
    noms = set(model.__dataclass_fields__)  # type: ignore[attr-defined]
    return model(**{cle: valeur for cle, valeur in row.items() if cle in noms})


def _assert_conforme(definition: str, payload: Mapping[str, Any]) -> None:
    """Valide un document contre le schéma versionné avant toute persistance."""
    schema = load_schema(ANALYSIS_SCHEMA)
    anomalies = validate_instance(dict(payload), {"$ref": f"#/$defs/{definition}"}, root=schema)
    if anomalies:
        raise InvalidRequest(f"{definition} non conforme au contrat d'analyse : "
                             + "; ".join(anomalies[:3]))


class AnalysisService:
    """Analyse des rushes : rapport ffprobe, index de segments, jobs idempotents."""

    def __init__(self, *, store: MetadataStore, objects: ObjectStore, media: Any,
                 settings: Settings, clock: Callable[[], float] = time.time,
                 max_attempts: int = 3) -> None:
        if max_attempts < 1:
            raise InvalidRequest("max_attempts doit valoir au moins 1")
        self._store = store
        self._objects = objects
        self._media = media
        self._settings = settings
        self._clock = clock
        self.max_attempts = max_attempts

    # -- Analyse ------------------------------------------------------------

    def analyze(self, asset_id: str, *, workspace_id: str,
                analyzer: Optional[Analyzer] = None) -> AnalysisJob:
        """Analyse un asset ; idempotent pour (workspace, asset, version d'analyseur).

        Un job réussi n'est jamais rejoué ; un job en échec reste visible et
        rejouable tant que ``attempts < max_attempts``.
        """
        analyseur = analyzer or TechnicalAnalyzer()
        version = str(getattr(analyseur, "version", "") or "")
        if not _IDENTIFIANT_VERSION.match(version):
            raise InvalidRequest(f"analyzer_version {version!r} : identifiant invalide")
        asset = self._asset(asset_id, workspace_id=workspace_id)
        original = self._original(asset)
        existant = self._find_job(workspace_id, asset.id, version)
        if existant is not None:
            if existant.state == "succeeded":
                return existant
            if existant.attempts >= existant.max_attempts:
                raise ConflictError(f"job {existant.id} : nombre maximal de tentatives atteint "
                                    f"({existant.attempts}/{existant.max_attempts})")
        maintenant = self._clock()
        job = existant or AnalysisJob(
            workspace_id=workspace_id, asset_id=asset.id, original_asset_id=original.id,
            analyzer_version=version, max_attempts=self.max_attempts, created_at=maintenant,
            updated_at=maintenant)
        en_cours = replace(job, state="running", attempts=job.attempts + 1, error=None,
                           updated_at=maintenant)
        self._save_job(en_cours, creation=existant is None)
        try:
            rapport, segments = self._execute(asset, job=en_cours, analyzer=analyseur)
        except Exception as exc:  # l'échec est persisté avant d'être propagé
            self._save_job(replace(en_cours, state="failed", error=str(exc)[:200] or
                                   type(exc).__name__, updated_at=self._clock()))
            raise
        return self._save_job(replace(en_cours, state="succeeded", error=None,
                                      report_id=rapport.id, segment_count=len(segments),
                                      updated_at=self._clock()))

    def _execute(self, asset: Asset, *, job: AnalysisJob,
                 analyzer: Analyzer) -> tuple[TechnicalReport, tuple[Segment, ...]]:
        """Copie le média en scratch, sonde, détecte, puis persiste après validation."""
        suffixe = Path(asset.storage_key).suffix or ".bin"
        scratch = Path(self._settings.scratch_dir) / f"{uuid.uuid4().hex}{suffixe}"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._objects.open(asset.storage_key) as source, scratch.open("wb") as cible:
                shutil.copyfileobj(source, cible)
            info = self._media.probe(scratch)
            rapport = TechnicalReport.from_media(
                info, workspace_id=job.workspace_id, asset_id=asset.id,
                original_asset_id=job.original_asset_id, analyzer_version=job.analyzer_version,
                produced_at=self._clock(), report_id=_identifiant("report", job.id))
            brouillons = tuple(analyzer.analyze(scratch, rapport) or ())
        finally:
            scratch.unlink(missing_ok=True)
        segments = tuple(Segment(id=_identifiant("segment", f"{job.id}:{index}"),
                                 workspace_id=job.workspace_id,
                                 original_asset_id=job.original_asset_id,
                                 asset_id=asset.id, analysis_id=job.id,
                                 analyzer_version=job.analyzer_version,
                                 start_ms=brouillon.start_ms, end_ms=brouillon.end_ms,
                                 source=brouillon.source)
                         for index, brouillon in enumerate(brouillons))
        _assert_conforme("TechnicalReport", rapport.to_row())
        for segment in segments:
            _assert_conforme("Segment", segment.to_row())
        self._persist(rapport, segments, job=job)
        return rapport, segments

    def _persist(self, rapport: TechnicalReport, segments: tuple[Segment, ...], *,
                 job: AnalysisJob) -> None:
        """Persiste le rapport et les segments de l'essai.

        L'écriture est idempotente (identifiants déterministes : insertion ou
        mise à jour) et un essai en échec ne laisse aucune ligne derrière lui.
        La reprise réécrit donc le même rapport et les mêmes segments au lieu
        d'en dupliquer, et l'index ne contient que les segments de l'essai
        réussi.
        """
        ecrits: list[tuple[str, str]] = []
        try:
            self._upsert("analysis_reports", rapport.to_row())
            ecrits.append(("analysis_reports", rapport.id))
            for segment in segments:
                self._upsert("analysis_segments", segment.to_row())
                ecrits.append(("analysis_segments", segment.id))
        except Exception:
            for table, row_id in reversed(ecrits):
                try:
                    self._store.delete(table, row_id)
                except Exception:  # le nettoyage ne doit pas masquer l'échec d'origine
                    pass
            raise
        indexes = {segment.id for segment in segments}
        for ligne in self._store.list("analysis_segments", analysis_id=job.id,
                                      workspace_id=job.workspace_id):
            if str(ligne.get("id")) not in indexes:
                self._store.delete("analysis_segments", str(ligne.get("id")))

    def _upsert(self, table: str, row: Mapping[str, Any]) -> None:
        """Écriture idempotente : insère la ligne ou met à jour l'existant."""
        row_id = str(row["id"])
        if self._store.get(table, row_id) is None:
            self._store.insert(table, row)
        else:
            self._store.update(table, row_id, row)

    def _save_job(self, job: AnalysisJob, *, creation: bool = False) -> AnalysisJob:
        ligne = job.to_row()
        _assert_conforme("AnalysisJob", ligne)
        if creation:
            self._store.insert("analysis_jobs", ligne)
        else:
            self._store.update("analysis_jobs", job.id, ligne)
        return job

    # -- Lecture (cloisonnée par workspace) ---------------------------------

    def job(self, job_id: str, *, workspace_id: str) -> AnalysisJob:
        """Job d'analyse d'un workspace (refus explicite hors workspace)."""
        row = self._store.get("analysis_jobs", job_id)
        if row is None:
            raise NotFound(f"job d'analyse inconnu : {job_id!r}")
        job = _row_to(AnalysisJob, row)
        if job.workspace_id != workspace_id:
            raise PermissionDenied(f"job {job_id} hors du workspace {workspace_id}")
        return job

    def jobs(self, *, workspace_id: str, asset_id: Optional[str] = None) -> list[AnalysisJob]:
        """Jobs d'un workspace (jamais ceux d'un autre), dans l'ordre de création."""
        filtres: dict[str, Any] = {"workspace_id": workspace_id}
        if asset_id is not None:
            filtres["asset_id"] = asset_id
        jobs = (_row_to(AnalysisJob, row) for row in self._store.list("analysis_jobs", **filtres))
        return sorted(jobs, key=lambda job: (job.created_at, job.id))

    def report_for(self, asset_id: str, *, workspace_id: str,
                   analyzer_version: Optional[str] = None) -> Optional[TechnicalReport]:
        """Rapport technique de la dernière analyse réussie de l'asset."""
        job = self._latest_job(asset_id, workspace_id=workspace_id,
                               analyzer_version=analyzer_version)
        if job is None or job.report_id is None:
            return None
        row = self._store.get("analysis_reports", job.report_id)
        return _row_to(TechnicalReport, row) if row is not None else None

    def segments_for(self, asset_id: str, *, workspace_id: str,
                     analyzer_version: Optional[str] = None) -> list[Segment]:
        """Index de segments de l'asset (dernière analyse réussie), trié par début."""
        job = self._latest_job(asset_id, workspace_id=workspace_id,
                               analyzer_version=analyzer_version)
        if job is None:
            return []
        rows = self._store.list("analysis_segments", analysis_id=job.id,
                                workspace_id=workspace_id)
        return sorted((_row_to(Segment, row) for row in rows),
                      key=lambda segment: (segment.start_ms, segment.end_ms, segment.id))

    def segments_between(self, asset_id: str, *, workspace_id: str, start_ms: int,
                         end_ms: int, analyzer_version: Optional[str] = None) -> list[Segment]:
        """Segments qui recouvrent l'intervalle ``[start_ms, end_ms[``."""
        _exiger_bornes(start_ms, end_ms)
        return [segment for segment in self.segments_for(asset_id, workspace_id=workspace_id,
                                                         analyzer_version=analyzer_version)
                if segment.start_ms < end_ms and segment.end_ms > start_ms]

    # -- Internes -----------------------------------------------------------

    def _latest_job(self, asset_id: str, *, workspace_id: str,
                    analyzer_version: Optional[str] = None) -> Optional[AnalysisJob]:
        self._asset(asset_id, workspace_id=workspace_id)
        filtres: dict[str, Any] = {"workspace_id": workspace_id, "asset_id": asset_id,
                                   "state": "succeeded"}
        if analyzer_version is not None:
            filtres["analyzer_version"] = analyzer_version
        jobs = sorted((_row_to(AnalysisJob, row)
                       for row in self._store.list("analysis_jobs", **filtres)),
                      key=lambda job: (job.updated_at, job.created_at, job.id))
        return jobs[-1] if jobs else None

    def _find_job(self, workspace_id: str, asset_id: str,
                  analyzer_version: str) -> Optional[AnalysisJob]:
        rows = self._store.list("analysis_jobs", workspace_id=workspace_id, asset_id=asset_id,
                                analyzer_version=analyzer_version)
        jobs = sorted((_row_to(AnalysisJob, row) for row in rows),
                      key=lambda job: (job.created_at, job.id))
        return jobs[-1] if jobs else None

    def _asset(self, asset_id: str, *, workspace_id: str) -> Asset:
        """Asset du workspace courant ; tout autre workspace est refusé."""
        row = self._store.get("assets", asset_id)
        if row is None:
            raise NotFound(f"asset inconnu : {asset_id}")
        asset = row_to_asset(row)
        if asset.workspace_id != workspace_id:
            raise PermissionDenied(f"asset {asset_id} hors du workspace {workspace_id}")
        if asset.status in ("deleted", "purged"):
            raise NotFound(f"asset inconnu : {asset_id}")
        return asset

    def _original(self, asset: Asset) -> Asset:
        """Remonte la chaîne des dérivés jusqu'à l'asset original."""
        courant, vus = asset, set()
        while courant.parent_asset_id and courant.parent_asset_id not in vus:
            vus.add(courant.id)
            row = self._store.get("assets", courant.parent_asset_id)
            if row is None:
                raise NotFound(f"asset parent inconnu : {courant.parent_asset_id}")
            parent = row_to_asset(row)
            if parent.workspace_id != asset.workspace_id:
                raise PermissionDenied(f"asset parent {parent.id} hors du workspace "
                                       f"{asset.workspace_id}")
            courant = parent
        return courant
