"""Pipeline d'analyse (PLT-996) : contrat, rapport technique, index de segments.

Socle de l'analyse d'un rush : un asset déjà ingéré produit un **rapport
technique** (issu de ``FfmpegToolchain.probe``, jamais réécrit ici) et un
**index de segments** persistés en métadonnées (aucun média binaire en base).

Le contrat est versionné (``analysis/v1``, schéma
``schemas/v1/analysis.schema.json``) : chaque document est validé avant
persistance. Les analyseurs (PySceneDetect en tranche 2, WhisperX en tranche 3)
implémentent le port :class:`Analyzer` et ne produisent que des
:class:`SegmentDraft` ; le service attribue l'identité, rattache chaque segment
à l'asset **original** et cloisonne par workspace.

Un job est identifié par ``(workspace, asset, version d'analyseur)`` : le
rejeu d'un job réussi est un no-op, un échec est visible (état ``failed`` +
erreur) et rejouable, avec un nombre de tentatives borné.

Un seul essai détient un job à la fois. La réservation est atomique et le
numéro d'essai (``attempts``) sert de jeton : toute écriture d'un essai exige
que le job soit encore ``running`` avec ce numéro. L'essai renouvelle son délai
``lease_seconds`` pendant l'analyse. Si le délai est dépassé malgré tout
(processus mort), l'essai peut être remplacé ; il ne peut alors plus rien écrire.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Protocol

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

#: Version du format d'export des timecodes (définition ``TimecodeExport`` du schéma).
TIMECODES_VERSION = "timecodes/v1"

#: États d'un job d'analyse.
JOB_STATES = ("pending", "running", "succeeded", "failed")

#: Sources de détection connues (extensibles : identifiant snake_case).
#: ``scene`` vient de PySceneDetect (tranche 2), ``speech`` de WhisperX (tranche 3).
SEGMENT_SOURCES = ("speech", "scene", "silence", "manual")

_LOG = logging.getLogger(__name__)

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


def _identifiant_job(workspace_id: str, asset_id: str, analyzer_version: str) -> str:
    """Identifiant déterministe du job : deux premiers lancements visent la même ligne."""
    cle = json.dumps([workspace_id, asset_id, analyzer_version])
    return f"analysis_{hashlib.sha256(cle.encode('utf-8')).hexdigest()[:32]}"


def format_timecode(ms: int) -> str:
    """Position en ``HH:MM:SS.mmm`` : temps écoulé, sans numéro d'image ni cadence."""
    secondes, millisecondes = divmod(ms, 1000)
    minutes, secondes = divmod(secondes, 60)
    heures, minutes = divmod(minutes, 60)
    return f"{heures:02d}:{minutes:02d}:{secondes:02d}.{millisecondes:03d}"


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
                   produced_at: float) -> "TechnicalReport":
        """Construit le rapport depuis les métadonnées techniques de ``probe``."""
        return cls(workspace_id=workspace_id, asset_id=asset_id, original_asset_id=original_asset_id,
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
    text: Optional[str] = None
    speaker: Optional[str] = None
    words: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        for champ in ("id", "workspace_id", "original_asset_id", "asset_id", "analysis_id"):
            _exiger_texte(getattr(self, champ), champ)
        if not _IDENTIFIANT_VERSION.match(self.analyzer_version or ""):
            raise InvalidRequest(f"analyzer_version {self.analyzer_version!r} : identifiant invalide")
        if not _SOURCE_DETECTION.match(self.source or ""):
            raise InvalidRequest(f"source de détection {self.source!r} : identifiant invalide")
        _exiger_bornes(self.start_ms, self.end_ms)

    def to_row(self) -> dict[str, Any]:
        return {**asdict(self), "words": [dict(mot) for mot in self.words]}


@dataclass(frozen=True)
class SegmentDraft:
    """Segment candidat produit par un analyseur (sans identité ni asset).

    ``text``, ``speaker`` et ``words`` ne servent qu'à la parole ; un mot suit la
    définition ``Word`` du schéma.
    """

    start_ms: int
    end_ms: int
    source: str = "scene"
    text: Optional[str] = None
    speaker: Optional[str] = None
    words: tuple[Mapping[str, Any], ...] = ()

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
                 max_attempts: int = 3, lease_seconds: float = 3600.0) -> None:
        """``lease_seconds`` : silence au-delà duquel un essai est tenu pour mort."""
        if max_attempts < 1:
            raise InvalidRequest("max_attempts doit valoir au moins 1")
        if not lease_seconds > 0:
            raise InvalidRequest("lease_seconds doit être strictement positif")
        self._store = store
        self._objects = objects
        self._media = media
        self._settings = settings
        self._clock = clock
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds

    # -- Analyse ------------------------------------------------------------

    def analyze(self, asset_id: str, *, workspace_id: str,
                analyzer: Optional[Analyzer] = None) -> AnalysisJob:
        """Analyse un asset ; idempotent pour (workspace, asset, version d'analyseur).

        Un job réussi n'est jamais rejoué ; un job en échec reste visible et
        rejouable tant que ``attempts < max_attempts``. ``ConflictError`` si un
        autre essai détient le job, ou si cet essai l'a perdu avant de publier
        (délai ``lease_seconds`` dépassé, puis reprise par un autre).
        """
        analyseur = analyzer or TechnicalAnalyzer()
        version = str(getattr(analyseur, "version", "") or "")
        if not _IDENTIFIANT_VERSION.match(version):
            raise InvalidRequest(f"analyzer_version {version!r} : identifiant invalide")
        asset = self._asset(asset_id, workspace_id=workspace_id)
        original = self._original(asset)
        job, reserve = self._reserver(asset, original=original, analyzer_version=version)
        if not reserve:
            return job
        try:
            with self._bail_renouvele(job):
                rapport, segments = self._execute(asset, job=job, analyzer=analyseur)
            reussi = replace(job, state="succeeded", report_id=rapport.id,
                             segment_count=len(segments), updated_at=self._clock())
            # Rapport, segments et état du job sont publiés ensemble, ou pas du tout.
            publie = self._transition(job, reussi, inserts=[
                ("analysis_reports", rapport.to_row()),
                *(("analysis_segments", segment.to_row()) for segment in segments)])
        except Exception as exc:  # l'échec est persisté avant d'être propagé
            self._enregistrer_echec(job, exc)
            raise
        if not publie:
            raise ConflictError(f"job {job.id} : l'essai {job.attempts} ne détient plus le job, "
                                "son résultat n'est pas publié")
        return reussi

    def _reserver(self, asset: Asset, *, original: Asset,
                  analyzer_version: str) -> tuple[AnalysisJob, bool]:
        """Réserve le job pour un nouvel essai ; ``False`` s'il a déjà réussi."""
        maintenant = self._clock()
        job_id = _identifiant_job(asset.workspace_id, asset.id, analyzer_version)
        nouveau = AnalysisJob(
            id=job_id, workspace_id=asset.workspace_id, asset_id=asset.id,
            original_asset_id=original.id, analyzer_version=analyzer_version, state="running",
            attempts=1, max_attempts=self.max_attempts, created_at=maintenant,
            updated_at=maintenant)
        ligne = nouveau.to_row()
        _assert_conforme("AnalysisJob", ligne)
        if self._store.insert_if_absent("analysis_jobs", ligne):
            return nouveau, True
        existant = self.job(job_id, workspace_id=asset.workspace_id)
        if existant.state == "succeeded":
            return existant, False
        if existant.state == "running" and maintenant - existant.updated_at < self.lease_seconds:
            raise ConflictError(f"job {job_id} : essai {existant.attempts} déjà en cours")
        if existant.attempts >= existant.max_attempts:
            if existant.state == "running":  # dernier essai interrompu (processus mort)
                self._transition(existant, replace(
                    existant, state="failed", updated_at=maintenant,
                    error=f"essai {existant.attempts} interrompu : délai dépassé"),
                    inchange=True)
            raise ConflictError(f"job {job_id} : nombre maximal de tentatives atteint "
                                f"({existant.attempts}/{existant.max_attempts})")
        reserve = replace(existant, state="running", attempts=existant.attempts + 1, error=None,
                          updated_at=maintenant)
        if not self._transition(existant, reserve, inchange=True):
            raise ConflictError(f"job {job_id} : réservé par une autre exécution")
        return reserve, True

    def _transition(self, attendu: AnalysisJob, suivant: AnalysisJob, *,
                    inserts: Iterable[tuple[str, Mapping[str, Any]]] = (),
                    inchange: bool = False) -> bool:
        """Change le job s'il est encore dans l'état et à l'essai attendus (atomique).

        ``attempts`` ne fait que croître : le couple (état, essai) ne revient
        jamais à une valeur passée, une copie périmée est donc toujours refusée.
        ``inchange`` exige aussi que la réservation n'ait pas été renouvelée depuis
        la lecture : une reprise ne prend pas un job redevenu actif.
        """
        exige = {"state": attendu.state, "attempts": attendu.attempts}
        if inchange:
            exige["updated_at"] = attendu.updated_at
        ligne = suivant.to_row()
        _assert_conforme("AnalysisJob", ligne)
        return self._store.update_if(
            "analysis_jobs", attendu.id, values=ligne, inserts=tuple(inserts), expected=exige)

    @contextmanager
    def _bail_renouvele(self, job: AnalysisJob) -> Iterator[None]:
        """Renouvelle la réservation en arrière-plan, trois fois par délai."""
        fini = threading.Event()

        def battre() -> None:
            while not fini.wait(self.lease_seconds / 3):
                try:
                    if not self._renouveler(job):
                        _LOG.warning("job %s : l'essai %d ne détient plus le job",
                                     job.id, job.attempts)
                        return
                except Exception:  # base injoignable : nouvel essai au prochain battement
                    _LOG.exception("job %s : réservation non renouvelée", job.id)

        fil = threading.Thread(target=battre, name=f"bail-{job.id}", daemon=True)
        fil.start()
        try:
            yield
        finally:
            fini.set()
            fil.join()

    def _renouveler(self, job: AnalysisJob) -> bool:
        """Repousse le délai de l'essai ; ``False`` s'il ne détient plus le job."""
        return self._store.update_if(
            "analysis_jobs", job.id, values={"updated_at": self._clock()},
            expected={"state": "running", "attempts": job.attempts})

    def _enregistrer_echec(self, job: AnalysisJob, exc: Exception) -> None:
        """Persiste l'échec d'un essai qui détient encore le job, sans masquer ``exc``."""
        # PostgreSQL refuse le caractère NUL ; un message d'outil tiers peut en contenir.
        message = str(exc).replace("\x00", "")[:200]
        try:
            ecrit = self._transition(job, replace(
                job, state="failed", error=message or type(exc).__name__,
                updated_at=self._clock()))
        except Exception as erreur:  # le job reste `running` jusqu'à la fin du délai
            _LOG.exception("job %s : échec de l'essai %d non enregistré", job.id, job.attempts)
            exc.add_note(f"job {job.id} : échec non enregistré ({type(erreur).__name__})")
            return
        if not ecrit:
            _LOG.warning("job %s : l'essai %d ne détient plus le job, échec non enregistré",
                         job.id, job.attempts)

    def _execute(self, asset: Asset, *, job: AnalysisJob,
                 analyzer: Analyzer) -> tuple[TechnicalReport, tuple[Segment, ...]]:
        """Copie le média en scratch, sonde, détecte et valide ; n'écrit rien en base."""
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
                produced_at=self._clock())
            brouillons = tuple(analyzer.analyze(scratch, rapport) or ())
        finally:
            scratch.unlink(missing_ok=True)
        segments = tuple(Segment(id=f"segment_{uuid.uuid4().hex}",
                                 workspace_id=job.workspace_id,
                                 original_asset_id=job.original_asset_id,
                                 asset_id=asset.id, analysis_id=job.id,
                                 analyzer_version=job.analyzer_version,
                                 start_ms=brouillon.start_ms, end_ms=brouillon.end_ms,
                                 source=brouillon.source, text=brouillon.text,
                                 speaker=brouillon.speaker, words=tuple(brouillon.words))
                         for brouillon in brouillons)
        _assert_conforme("TechnicalReport", rapport.to_row())
        for segment in segments:
            _assert_conforme("Segment", segment.to_row())
        return rapport, segments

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
        """Index de segments de l'asset, trié par début.

        Sans ``analyzer_version``, réunit la dernière analyse réussie de chaque
        analyseur (``scenes``, ``whisperx``…) : aucun ne masque les autres.
        """
        # Triés du plus ancien au plus récent : le dernier de chaque analyseur l'emporte.
        derniers = {job.analyzer_version.partition("/")[0]: job
                    for job in self._succeeded_jobs(asset_id, workspace_id=workspace_id,
                                                    analyzer_version=analyzer_version)}
        return self._segments(*derniers.values())

    def segments_between(self, asset_id: str, *, workspace_id: str, start_ms: int,
                         end_ms: int, analyzer_version: Optional[str] = None) -> list[Segment]:
        """Segments qui recouvrent l'intervalle ``[start_ms, end_ms[``."""
        _exiger_bornes(start_ms, end_ms)
        return [segment for segment in self.segments_for(asset_id, workspace_id=workspace_id,
                                                         analyzer_version=analyzer_version)
                if segment.start_ms < end_ms and segment.end_ms > start_ms]

    def export_timecodes(self, asset_id: str, *, workspace_id: str,
                         analyzer_version: str) -> dict[str, Any]:
        """Timecodes de la dernière analyse réussie, au format ``timecodes/v1``.

        ``NotFound`` si l'asset n'a pas d'analyse réussie de cette version : une
        liste vide signifie donc toujours « analysé, aucun segment ».
        """
        job = self._latest_job(asset_id, workspace_id=workspace_id,
                               analyzer_version=analyzer_version)
        if job is None:
            raise NotFound(f"asset {asset_id} : aucune analyse {analyzer_version!r} réussie")
        document = {
            "schema_version": TIMECODES_VERSION, "workspace_id": job.workspace_id,
            "original_asset_id": job.original_asset_id, "asset_id": job.asset_id,
            "analysis_id": job.id, "analyzer_version": job.analyzer_version,
            "segments": [{"index": index, "segment_id": segment.id, "source": segment.source,
                          "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                          "start": format_timecode(segment.start_ms),
                          "end": format_timecode(segment.end_ms)}
                         for index, segment in enumerate(self._segments(job), start=1)]}
        _assert_conforme("TimecodeExport", document)
        return document

    # -- Internes -----------------------------------------------------------

    def _segments(self, *jobs: AnalysisJob) -> list[Segment]:
        """Segments publiés par ces jobs, triés par début."""
        rows = (row for job in jobs for row in self._store.list(
            "analysis_segments", analysis_id=job.id, workspace_id=job.workspace_id))
        return sorted((_row_to(Segment, row) for row in rows),
                      key=lambda segment: (segment.start_ms, segment.end_ms, segment.id))

    def _latest_job(self, asset_id: str, *, workspace_id: str,
                    analyzer_version: Optional[str] = None) -> Optional[AnalysisJob]:
        jobs = self._succeeded_jobs(asset_id, workspace_id=workspace_id,
                                    analyzer_version=analyzer_version)
        return jobs[-1] if jobs else None

    def _succeeded_jobs(self, asset_id: str, *, workspace_id: str,
                        analyzer_version: Optional[str] = None) -> list[AnalysisJob]:
        """Jobs réussis de l'asset, du plus ancien au plus récent."""
        self._asset(asset_id, workspace_id=workspace_id)
        filtres: dict[str, Any] = {"workspace_id": workspace_id, "asset_id": asset_id,
                                   "state": "succeeded"}
        if analyzer_version is not None:
            filtres["analyzer_version"] = analyzer_version
        return sorted((_row_to(AnalysisJob, row)
                       for row in self._store.list("analysis_jobs", **filtres)),
                      key=lambda job: (job.updated_at, job.created_at, job.id))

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
