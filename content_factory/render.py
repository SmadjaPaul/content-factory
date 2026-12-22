"""Worker de rendu : file de jobs, limites de ressources, renditions immuables.

Le rendu est l'étape la plus coûteuse de la chaîne : le worker
conteneurisé (FFmpeg + Chromium + HyperFrames) doit être **borné** (temps,
CPU, mémoire), **rejouable** (même document + même style + mêmes médias ⇒
même empreinte) et **immuable** (une rendition publiée n'est jamais
réécrite).

Le service ci-dessous ne dépend ni de Chromium ni de FFmpeg : il orchestre la
file, les limites et la publication. Le moteur réel est injecté comme un
``renderer`` (une fonction ``(composition, ratio) -> octets``), ce qui permet
de tester la logique sans binaire dans le pod et d'injecter le CLI HyperFrames
en production.
"""

from __future__ import annotations

import hashlib
import os
import re
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

from .canonical import digest
from .errors import ConflictError, InvalidRequest, NotFound, PermissionDenied
from .house_style import HouseStyleRegistry
from .license import RendererGate, default_gate
from .hyperframes import Composition, build_composition
from .storage import PREFIX_RENDERS, ObjectStore, object_key

#: États d'un job de rendu.
JOB_STATES = ("pending", "leased", "running", "succeeded", "failed", "cancelled")

#: Motif des identifiants de job (préfixe + 32 hexadécimaux).
_ID_RE = re.compile(r"^render_[0-9a-f]{32}$")
_WS_RE = re.compile(r"^ws_[0-9a-f]{32}$")
_PROD_RE = re.compile(r"^prod_[0-9a-f]{32}$")

#: Renderer du moteur : reçoit la composition et le ratio, rend les octets.
Renderer = Callable[[Composition, str], bytes]


@dataclass(frozen=True)
class RenderLimits:
    """Limites de ressources d'un job de rendu (worker conteneurisé)."""

    max_render_seconds: float = 900.0
    max_cpu_seconds: float = 3600.0
    max_ram_mb: int = 4096
    max_attempts: int = 3
    #: Durée de validité d'une location : au-delà, le job est repris.
    lease_seconds: float = 1800.0

    def to_dict(self) -> dict[str, Any]:
        return {"max_render_seconds": self.max_render_seconds,
                "max_cpu_seconds": self.max_cpu_seconds,
                "max_ram_mb": self.max_ram_mb, "max_attempts": self.max_attempts,
                "lease_seconds": self.lease_seconds}


def _children_usage() -> tuple[float, int]:
    """CPU (s) et pic mémoire (Mo, maximum sur la vie du worker) des enfants
    terminés : Chromium, FFmpeg et CLI HyperFrames."""
    try:
        import resource
    except ImportError:  # plate-forme sans resource : pas de mesure enfant
        return 0.0, 0
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = usage.ru_utime + usage.ru_stime
    # ru_maxrss : kilo-octets sous Linux, octets sous macOS.
    diviseur = 1024 * 1024 if sys.platform == "darwin" else 1024
    return cpu, int(usage.ru_maxrss / diviseur)


@dataclass(frozen=True)
class RenderMetrics:
    """Mesures d'un rendu : temps, CPU, mémoire, coût par minute.

    Le coût est celui de la **machine de rendu** (prix unitaire horaire) :
    il ne comprend ni le stockage, ni la licence du moteur, ni le travail
    humain. Il sert à comparer deux configurations de rendu, pas à fixer un
    prix de vente.
    """

    render_ms: int
    cpu_ms: int
    ram_peak_mb: int
    source_duration_ms: int
    unit_price_per_hour_eur: float = 0.0

    @property
    def render_hours(self) -> float:
        """Heures de rendu occupées."""
        return (self.render_ms / 1000.0) / 3600.0

    @property
    def cost_eur(self) -> float:
        """Coût machine du rendu, au prix unitaire horaire."""
        return round(self.render_hours * self.unit_price_per_hour_eur, 6)

    @property
    def source_minutes(self) -> float:
        """Durée de la source en minutes (0 si la source est vide)."""
        return self.source_duration_ms / 60000.0

    @property
    def cost_per_minute_eur(self) -> float:
        """Coût machine ramené à une minute de source rendue."""
        if self.source_minutes <= 0:
            return 0.0
        return round(self.cost_eur / self.source_minutes, 6)

    def to_dict(self) -> dict[str, Any]:
        return {"render_ms": self.render_ms, "cpu_ms": self.cpu_ms,
                "ram_peak_mb": self.ram_peak_mb, "source_duration_ms": self.source_duration_ms,
                "unit_price_per_hour_eur": self.unit_price_per_hour_eur,
                "render_hours": round(self.render_hours, 6),
                "cost_eur": self.cost_eur, "cost_per_minute_eur": self.cost_per_minute_eur}


@dataclass(frozen=True)
class RenderJob:
    """Un job de rendu : un document, un style, des ratios, des mesures."""

    workspace_id: str
    production_id: str
    document_digest: str
    ratios: tuple[str, ...]
    style_ref: str = "defaut"
    id: str = field(default_factory=lambda: f"render_{uuid.uuid4().hex}")
    state: str = "pending"
    attempts: int = 0
    max_attempts: int = 3
    error: Optional[str] = None
    renditions: tuple[Mapping[str, Any], ...] = ()
    metrics: Optional[Mapping[str, Any]] = None
    worker: Optional[str] = None
    document: Optional[Mapping[str, Any]] = None
    leased_at: Optional[float] = None

    def __post_init__(self) -> None:
        if not _WS_RE.match(self.workspace_id or ""):
            raise InvalidRequest(f"workspace_id {self.workspace_id!r} : identifiant invalide")
        if not _PROD_RE.match(self.production_id or ""):
            raise InvalidRequest(f"production_id {self.production_id!r} : identifiant invalide")
        if not str(self.document_digest or "").startswith("sha256:"):
            raise InvalidRequest(f"document_digest {self.document_digest!r} : empreinte sha256 attendue")
        if not self.ratios:
            raise InvalidRequest("un job de rendu exige au moins un ratio")
        from .hyperframes import RATIOS
        for ratio in self.ratios:
            if ratio not in RATIOS:
                raise InvalidRequest(f"ratio {ratio!r} hors contrat (attendus : {sorted(RATIOS)})")
        if self.state not in JOB_STATES:
            raise InvalidRequest(f"état de job invalide : {self.state!r}")
        if self.max_attempts < 1:
            raise InvalidRequest(f"max_attempts {self.max_attempts} : 1 minimum attendu")

    def to_dict(self) -> dict[str, Any]:
        """Forme sérialisable du job (métadonnées et références d'objets)."""
        return {"id": self.id, "workspace_id": self.workspace_id,
                "production_id": self.production_id, "document_digest": self.document_digest,
                "ratios": list(self.ratios), "style_ref": self.style_ref, "state": self.state,
                "attempts": self.attempts, "max_attempts": self.max_attempts, "error": self.error,
                "renditions": [dict(r) for r in self.renditions],
                "metrics": dict(self.metrics) if self.metrics else None,
                "worker": self.worker, "leased_at": self.leased_at}


class RenderService:
    """File de rendu : enfilement, location, publication immuable, reprise."""

    def __init__(self, *, objects: ObjectStore, styles: HouseStyleRegistry,
                 clock: Callable[[], float] = time.time,
                 unit_price_per_hour_eur: float = 0.0,
                 gate: Optional[RendererGate] = None,
                 lease_seconds: float = RenderLimits.lease_seconds) -> None:
        self.objects = objects
        self.styles = styles
        self.clock = clock
        self.unit_price_per_hour_eur = unit_price_per_hour_eur
        self.gate = gate
        self.lease_seconds = lease_seconds
        self._jobs: dict[str, RenderJob] = {}
        self._order: list[str] = []
        self._by_digest: dict[tuple[str, str], str] = {}

    def _garde_fou(self, workspace_id: str) -> RendererGate:
        """Garde-fou du workspace : les capacités cloud sont refusées avant tout appel."""
        if self.gate is not None:
            return self.gate
        return default_gate(workspace_id)

    # -- File ---------------------------------------------------------------

    def enqueue(self, job: RenderJob) -> RenderJob:
        """Enfile un job ; refuse deux jobs identiques encore en cours.

        Un rendu **déjà terminé** ne bloque pas un nouveau job : le rejeu d'un
        rendu réussi est un cas normal (reproduction d'une rendition).
        """
        cle = (job.workspace_id,
               "|".join((job.document_digest, job.style_ref, *sorted(job.ratios))))
        if cle in self._by_digest:
            existant = self._jobs[self._by_digest[cle]]
            if existant.state not in ("succeeded", "failed", "cancelled"):
                raise ConflictError(f"un job est déjà en cours pour ce document et ces ratios : {existant.id}")
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._by_digest[cle] = job.id
        return job

    def pending(self) -> list[RenderJob]:
        """Jobs en attente, dans l'ordre d'arrivée."""
        return [self._jobs[identifiant] for identifiant in self._order
                if self._jobs[identifiant].state == "pending"]

    def get(self, job_id: str) -> RenderJob:
        """Job par identifiant (erreur explicite si inconnu)."""
        job = self._jobs.get(job_id)
        if job is None:
            raise NotFound(f"job de rendu inconnu : {job_id!r}")
        return job

    def lease(self, job_id: str, *, worker: str) -> RenderJob:
        """Loue un job pour un worker (une seule location à la fois)."""
        job = self.get(job_id)
        if job.state != "pending":
            raise ConflictError(f"job {job.id} non louable depuis l'état {job.state!r}")
        if job.attempts >= job.max_attempts:
            raise ConflictError(f"job {job.id} : nombre maximal de tentatives atteint "
                                f"({job.attempts}/{job.max_attempts})")
        loue = self._replace(job, state="leased", worker=worker, attempts=job.attempts + 1,
                             leased_at=self.clock())
        return loue

    def fail(self, job_id: str, *, error: str) -> RenderJob:
        """Marque un job en échec ; il reste reprenable."""
        job = self.get(job_id)
        if job.state not in ("leased", "running"):
            raise ConflictError(f"job {job.id} : échec impossible depuis l'état {job.state!r}")
        return self._replace(job, state="failed", error=error, leased_at=None)

    def expire_leases(self) -> list[RenderJob]:
        """Passe en échec (donc reprenables) les jobs dont la location a expiré.

        Un worker qui meurt en cours de rendu laisserait sinon le job bloqué
        en ``leased`` ou ``running`` pour toujours.
        """
        maintenant = self.clock()
        expires: list[RenderJob] = []
        for identifiant in self._order:
            job = self._jobs[identifiant]
            if (job.state in ("leased", "running") and job.leased_at is not None
                    and maintenant - job.leased_at > self.lease_seconds):
                expires.append(self._replace(job, state="failed", leased_at=None,
                                             error="location expirée (worker perdu)"))
        return expires

    def retry(self, job_id: str) -> RenderJob:
        """Remet un job échoué dans la file (si des tentatives restent).

        La reprise ne consomme pas de tentative : c'est la **location** suivante
        qui compte une tentative. Le compteur borne donc le nombre d'exécutions
        réelles du moteur.
        """
        job = self.get(job_id)
        if job.state not in ("failed", "cancelled"):
            raise ConflictError(f"job {job.id} non reprenable depuis l'état {job.state!r}")
        if job.attempts >= job.max_attempts:
            raise ConflictError(f"job {job.id} : nombre maximal de tentatives atteint "
                                f"({job.attempts}/{job.max_attempts})")
        return self._replace(job, state="pending", error=None, worker=None, leased_at=None)

    def cancel(self, job_id: str) -> RenderJob:
        """Annule un job qui n'est ni en cours de rendu ni terminé."""
        job = self.get(job_id)
        if job.state not in ("pending", "leased", "failed"):
            raise ConflictError(f"job {job.id} non annulable depuis l'état {job.state!r}")
        return self._replace(job, state="cancelled", leased_at=None)

    # -- Rendu --------------------------------------------------------------

    def run(
        self,
        job_id: str,
        *,
        worker: str,
        renderer: Renderer,
        document: Optional[Mapping[str, Any]] = None,
        media_urls: Optional[Mapping[str, str]] = None,
        ratios: Optional[Iterable[str]] = None,
        limits: Optional[RenderLimits] = None,
    ) -> dict[str, Any]:
        """Rend un job loué par ``worker`` et publie une rendition immuable par
        ratio manquant. Le document doit avoir l'empreinte du job ; temps, CPU
        et RAM (enfants compris) sont comparés aux limites avant publication."""
        limites = limits or RenderLimits()
        job = self.get(job_id)
        if job.state != "leased":
            raise ConflictError(f"job {job.id} non exécutable depuis l'état {job.state!r} "
                                "(location préalable exigée)")
        if job.worker != worker:
            raise ConflictError(f"job {job.id} : location détenue par {job.worker!r}, pas {worker!r}")
        try:
            # Garde-fou de licence dans le bloc : un refus échoue le job.
            self._garde_fou(job.workspace_id).require_oss_only(["cli-render", "self-hosted-render"])
            if document is None:
                document = job.document
            if document is None:
                raise InvalidRequest(f"job {job.id} : document de montage absent "
                                     "(le digest seul ne suffit pas à rendre)")
            if digest(document) != job.document_digest:
                raise InvalidRequest(f"job {job.id} : le document fourni n'a pas l'empreinte du job")
            ratios_demandes = tuple(ratios) if ratios is not None else job.ratios
            for ratio in ratios_demandes:
                if ratio not in job.ratios:
                    raise InvalidRequest(f"ratio {ratio!r} hors du job {job.id} "
                                         f"(demandés : {list(job.ratios)})")
        except (InvalidRequest, PermissionDenied) as exc:
            # Jamais bloqué en « leased » : le job passe en échec, reprenable.
            self.fail(job.id, error=str(exc))
            raise

        deja = {r.get("ratio") for r in job.renditions}
        a_rendre = tuple(ratio for ratio in ratios_demandes if ratio not in deja)
        self._replace(job, state="running", worker=worker)
        depart = self.clock()
        debut_cpu = time.process_time()
        debut_enfants, ram_avant = _children_usage()
        ram_job = 0
        cpu_s = 0.0
        try:
            style = self.styles.resolve(job.workspace_id, job.style_ref)
            for ratio in a_rendre:
                composition = build_composition(document, style, media_urls=media_urls or {}, ratio=ratio)
                self._check_time(job.id, depart, limites)
                if hasattr(renderer, "last_usage"):
                    renderer.last_usage = None  # type: ignore[attr-defined]
                octets = renderer(composition, ratio)
                self._check_time(job.id, depart, limites)
                # Contrôles CPU et RAM **avant** publication : une rendition
                # publiée n'appartient jamais à un job en échec de limite.
                cpu_s, ram_job = self._check_resources(job.id, renderer, debut_cpu, debut_enfants,
                                                       ram_avant, ram_job, limites)
                if not isinstance(octets, (bytes, bytearray)):
                    raise InvalidRequest(f"job {job.id} : le moteur a renvoyé {type(octets).__name__}, "
                                         "des octets attendus")
                self.publish(job.id, ratio=ratio, payload=bytes(octets),
                             sha256=hashlib.sha256(bytes(octets)).hexdigest(),
                             duration_ms=int(document.get("duration_ms", 0)),
                             composition_digest=composition.digest)
            fin_enfants, ram_apres = _children_usage()
            cpu_s = (time.process_time() - debut_cpu) + (fin_enfants - debut_enfants)
            # Pic du job : mesure exacte du renderer si disponible ; sinon le
            # maximum des enfants, borne supérieure (ru_maxrss ne redescend pas).
            ram_peak_mb = ram_job or ram_apres
        except InvalidRequest as exc:
            self.fail(job.id, error=f"rendu refusé : {exc}")
            raise
        except Exception as exc:  # noqa: BLE001 - l'échec doit rester reprenable
            message = f"échec du moteur de rendu : {exc}"
            self.fail(job.id, error=message)
            raise InvalidRequest(message) from exc
        render_ms = int((self.clock() - depart) * 1000)
        metrics = RenderMetrics(render_ms=render_ms, cpu_ms=int(cpu_s * 1000), ram_peak_mb=ram_peak_mb,
                                source_duration_ms=int(document.get("duration_ms", 0)),
                                unit_price_per_hour_eur=self.unit_price_per_hour_eur)
        # Toutes les renditions publiées du job restent attachées (reprise
        # partielle ou sous-ensemble de ratios).
        courant = self.get(job.id)
        if courant.state != "running":
            raise ConflictError(f"job {job.id} : état {courant.state!r} pendant le rendu "
                                "(location expirée ?)")
        final = self._replace(courant, state="succeeded", error=None, leased_at=None,
                              metrics=metrics.to_dict())
        return final.to_dict()

    def _check_resources(self, job_id: str, renderer: Renderer, debut_cpu: float,
                         debut_enfants: float, ram_avant: int, ram_job: int,
                         limites: RenderLimits) -> tuple[float, int]:
        """Contrôle CPU (worker + enfants) et RAM propre au job : pic exact du
        renderer (``last_usage``) ou hausse de ``ru_maxrss`` pendant le job ;
        un pic d'un job précédent ne fait jamais échouer un job."""
        fin_enfants, ram_enfants = _children_usage()
        cpu_s = (time.process_time() - debut_cpu) + (fin_enfants - debut_enfants)
        usage = getattr(renderer, "last_usage", None)
        if usage:
            ram_job = max(ram_job, int(usage[1]))
        elif ram_enfants > ram_avant:
            ram_job = max(ram_job, ram_enfants)
        if cpu_s > limites.max_cpu_seconds:
            raise InvalidRequest(f"job {job_id} : CPU dépassé "
                                 f"({cpu_s:.1f}s > {limites.max_cpu_seconds:.1f}s)")
        if ram_job > limites.max_ram_mb:
            raise InvalidRequest(f"job {job_id} : mémoire dépassée "
                                 f"({ram_job} Mo > {limites.max_ram_mb} Mo)")
        return cpu_s, ram_job

    def _check_time(self, job_id: str, depart: float, limites: RenderLimits) -> None:
        charge = self.clock() - depart
        if charge > limites.max_render_seconds:
            raise InvalidRequest(f"job {job_id} : temps de rendu dépassé "
                                 f"({charge:.1f}s > {limites.max_render_seconds:.1f}s)")

    # -- Publication --------------------------------------------------------

    def publish(self, job_id: str, *, ratio: str, payload: bytes, sha256: str,
                duration_ms: int, composition_digest: Optional[str] = None) -> dict[str, Any]:
        """Publie une rendition immuable dans le stockage objet.

        La clé de l'objet est dérivée du workspace, de la production, du ratio
        et de l'empreinte du contenu : un rejeu du même rendu écrit le même
        objet (idempotent), un contenu différent écrit une autre clé (jamais
        d'écrasement).
        """
        job = self.get(job_id)
        if job.state not in ("leased", "running"):
            raise ConflictError(f"job {job.id} : publication impossible depuis l'état {job.state!r}")
        if ratio not in job.ratios:
            raise InvalidRequest(f"ratio {ratio!r} hors du job {job.id}")
        empreinte = hashlib.sha256(payload).hexdigest()
        if sha256 and sha256 != empreinte:
            raise InvalidRequest(f"job {job.id} : SHA-256 déclaré {sha256!r} différent de l'empreinte "
                                 f"calculée {empreinte!r}")
        for rendition in job.renditions:
            if rendition.get("ratio") == ratio:
                if rendition.get("sha256") == empreinte:
                    # Rejeu exact : la rendition existante est renvoyée telle quelle.
                    return dict(rendition)
                raise ConflictError(f"job {job.id} : rendition {ratio!r} déjà publiée avec un "
                                    f"contenu différent ({rendition.get('sha256')})")
        cle = object_key(PREFIX_RENDERS.rstrip("/"), job.workspace_id, job.production_id,
                         f"{ratio}-{empreinte}.mp4")
        self.objects.put(cle, payload, content_type="video/mp4")
        rendition = {
            "id": f"rend_{uuid.uuid4().hex}",
            "job_id": job.id,
            "production_id": job.production_id,
            "workspace_id": job.workspace_id,
            "ratio": ratio,
            "object_ref": {"bucket": getattr(self.objects, "bucket", "local"), "key": cle},
            "sha256": empreinte,
            "size_bytes": len(payload),
            "duration_ms": duration_ms,
            "composition_digest": composition_digest,
            "created_at": _iso(self.clock()),
        }
        self._replace(self.get(job.id), renditions=job.renditions + (rendition,))
        return rendition

    # -- Interne ------------------------------------------------------------

    def _replace(self, job: RenderJob, **champs: Any) -> RenderJob:
        """Remplace un job par une nouvelle version (les jobs ne sont pas mutés)."""
        etat = job.to_dict()
        etat["ratios"] = tuple(job.ratios)
        etat["renditions"] = tuple(dict(r) for r in job.renditions)
        etat["document"] = job.document
        nouveau = RenderJob(**{**etat, **champs})
        self._jobs[job.id] = nouveau
        return nouveau


def _iso(horodatage: float) -> str:
    """Horodatage ISO 8601 UTC à la milliseconde."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(horodatage, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RenderWorker:
    """Worker conteneurisé : il prend les jobs en attente et les rend.

    Le worker est piloté par le service : il ne connaît ni la file ni le
    stockage objet, seulement le moteur de rendu et les limites. C'est ce
    qui permet de faire tourner le même code en local (moteur factice) et
    dans le conteneur (CLI HyperFrames + Chromium + FFmpeg).
    """

    def __init__(self, service: RenderService, *, renderer: Renderer, name: str = "worker-1",
                 limits: Optional[RenderLimits] = None) -> None:
        self.service = service
        self.renderer = renderer
        self.name = name
        self.limits = limits or RenderLimits()

    def run_once(self, *, document: Mapping[str, Any], media_urls: Mapping[str, str]) -> Optional[dict[str, Any]]:
        """Rend le premier job en attente **pour ce document** ; ``None`` sinon.

        Seuls les jobs dont ``document_digest`` est l'empreinte du document
        fourni sont pris : un document n'est jamais rendu sous l'empreinte
        d'un autre.
        """
        self.service.expire_leases()
        empreinte = digest(document)
        en_attente = [job for job in self.service.pending() if job.document_digest == empreinte]
        if not en_attente:
            return None
        job = en_attente[0]
        self.service.lease(job.id, worker=self.name)
        return self.service.run(job.id, worker=self.name, renderer=self.renderer,
                                document=document, media_urls=media_urls, limits=self.limits)

    def drain(self, *, document: Mapping[str, Any], media_urls: Mapping[str, str]) -> list[dict[str, Any]]:
        """Rend chaque job en attente pour ce document, jusqu'à la fin (ou l'échec)."""
        resultats: list[dict[str, Any]] = []
        while True:
            resultat = self.run_once(document=document, media_urls=media_urls)
            if resultat is None:
                return resultats
            resultats.append(resultat)


#: Aucun appel réseau du CLI : télémétrie, recherche de version, installation
#: automatique et synchronisation des « skills » sont coupées.
CLI_ENVIRONMENT = {"HYPERFRAMES_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1",
                   "HYPERFRAMES_NO_UPDATE_CHECK": "1", "HYPERFRAMES_NO_AUTO_INSTALL": "1",
                   "HYPERFRAMES_SKIP_SKILLS": "1"}

#: Familles que ni Chromium ni le CLI ne cherchent : pas de ``@font-face``.
_POLICES_GENERIQUES = frozenset((
    "sans-serif serif monospace cursive fantasy system-ui ui-sans-serif ui-serif ui-monospace "
    "emoji math fangsong -apple-system blinkmacsystemfont inherit initial unset revert revert-layer").split())

#: Inter (OFL, ``OFL-inter.txt``) livrée dans le paquet npm du CLI.
_DOSSIER_INTER = "dist/skills/hyperframes/assets/frame-presets/code-editorial/fonts"


def _polices_locales(css: str, binaire: str, projet: Any) -> str:
    """``@font-face`` de chaque police nommée, sans source distante.

    Sans cela le CLI interroge fonts.googleapis.com à chaque rendu, avec le nom
    de la police et les caractères de la page. Inter vient des fichiers du
    paquet ; les autres familles, et Inter à défaut, des polices installées.
    """
    import shutil
    from pathlib import Path

    # Inter est toujours déclarée : le CLI l'ajoute devant une pile générique.
    familles = {"inter": "Inter"}
    for pile in re.findall(r"font-family:\s*([^;{}]+)", css):
        for nom in pile.split(","):
            nom = nom.strip().strip("'\"").strip()
            if nom and nom.lower() not in _POLICES_GENERIQUES and not nom.startswith("var("):
                familles.setdefault(nom.lower(), nom)
    paquet = Path(shutil.which(binaire) or binaire).resolve().parent.parent / _DOSSIER_INTER
    regles = []
    for cle, nom in sorted(familles.items()):
        for graisses, fichier, suffixe in (("100 500", "Inter-400.woff2", ""),
                                           ("600 900", "Inter-700.woff2", " Bold")):
            source = f'local("{nom}{suffixe}")'
            if cle == "inter" and (paquet / fichier).is_file():
                shutil.copyfile(paquet / fichier, projet / fichier)
                source = f'url("{fichier}")'
            regles.append(f'@font-face {{ font-family: "{nom}"; src: {source}; font-weight: {graisses}; }}')
    return "<style>\n" + "\n".join(regles) + "\n</style>\n"


def _cli_fps(fps: float) -> str:
    """Cadence au format du CLI : entier, ou fraction NTSC (``30000/1001``)."""
    if float(fps).is_integer():
        return str(int(fps))
    nominal = round(fps * 1.001)
    if abs(nominal * 1000 / 1001 - fps) < 0.01:
        return f"{nominal * 1000}/1001"
    raise InvalidRequest(f"cadence {fps} non prise en charge par le moteur")


class HyperFramesRenderer:
    """Renderer branché sur le CLI HyperFrames (binaire optionnel du worker).

    Version épinglée dans ``moteur/package-lock.json``. Le rendu réel est
    exercé par ``tests/test_rendu_reel.py`` quand ``HYPERFRAMES_BIN`` désigne
    le CLI ; sinon ces tests sont ignorés, faute de Chromium et de Node.
    """

    def __init__(self, *, binary: str = "hyperframes", ffmpeg: str = "ffmpeg",
                 timeout_seconds: float = 900.0, limits: Optional[RenderLimits] = None,
                 media_files: Optional[Mapping[str, str | os.PathLike[str]]] = None) -> None:
        self.binary = binary
        self.ffmpeg = ffmpeg
        self.limits = limits or RenderLimits()
        self.timeout_seconds = min(timeout_seconds, self.limits.max_render_seconds)
        #: Médias déjà présents sur le worker : URL de la composition → fichier.
        #: Le moteur ne télécharge que des URL publiques ; un stockage interne
        #: passe donc par ici.
        self.media_files = dict(media_files or {})
        #: (CPU s, pic RAM Mo) du dernier rendu, mesurés par wait4 sur le CLI.
        self.last_usage: Optional[tuple[float, int]] = None

    def _preexec(self) -> None:
        """Limite noyau du temps CPU du sous-processus (POSIX).

        La mémoire n'est pas bornée par ``RLIMIT_AS`` : Chromium réserve un
        espace d'adressage virtuel bien supérieur à sa mémoire réelle et ne
        démarrerait pas. Elle est bornée par la limite mémoire du conteneur
        (cgroup, kube-ops) et vérifiée après le rendu (``ram_peak_mb``).
        """
        import resource

        cpu = max(1, int(self.limits.max_cpu_seconds))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))

    def __call__(self, composition: Composition, ratio: str) -> bytes:
        """Rend la composition et renvoie les octets du fichier produit."""
        import shutil
        import subprocess
        import tempfile
        from html import escape
        from pathlib import Path

        from .errors import DependencyMissing

        with tempfile.TemporaryDirectory(prefix="hyperframes-") as dossier:
            racine = Path(dossier)
            # Projet HyperFrames : un dossier dont ``index.html`` est la racine.
            # Résolution et durée viennent des attributs de la composition.
            projet = racine / "projet"
            projet.mkdir()
            page = composition.html
            for rang, (url, fichier) in enumerate(sorted(self.media_files.items())):
                nom = f"media-{rang}{Path(fichier).suffix}"
                page = page.replace(f' src="{escape(url, quote=True)}"', f' src="{nom}"')
                # Copie, jamais de lien : le moteur ne doit pas pouvoir
                # toucher l'original.
                shutil.copyfile(os.path.realpath(fichier), projet / nom)
            polices = _polices_locales(composition.css, self.binary, projet)
            page = page.replace("</head>", polices + "</head>", 1)
            (projet / "index.html").write_text(page, encoding="utf-8")
            # Fichiers temporaires du CLI et de Chromium : supprimés avec le rendu.
            temporaire = racine / "tmp"
            temporaire.mkdir()
            sortie = racine / f"rendition-{ratio.replace(':', 'x')}.mp4"
            commande = [self.binary, "render", str(projet), "--output", str(sortie),
                        "--fps", _cli_fps(composition.config["fps"]), "--workers", "1", "--quiet"]
            journal = racine / "stderr.log"
            # SIGTERM tuerait le worker sans passer par le ``finally`` : le
            # groupe du CLI lui survivrait. Possible dans le fil principal
            # seulement, et sans remplacer un gestionnaire de l'application.
            sigterm = (threading.current_thread() is threading.main_thread()
                       and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
            if sigterm:
                signal.signal(signal.SIGTERM, lambda numero, _: sys.exit(128 + numero))
            try:
                try:
                    with journal.open("wb") as erreurs:
                        processus = subprocess.Popen(
                            commande, stdout=subprocess.DEVNULL, stderr=erreurs, start_new_session=True,
                            env={**os.environ, **CLI_ENVIRONMENT, "TMPDIR": str(temporaire)},
                            preexec_fn=self._preexec if sys.platform.startswith("linux") else None)
                except FileNotFoundError as exc:
                    raise DependencyMissing(f"binaire absent : {self.binary}") from exc
                try:
                    statut, usage = self._wait(processus)
                finally:
                    # Interruption (Ctrl-C, SIGTERM) : le CLI est hors du groupe
                    # du worker et ne reçoit pas le signal ; son groupe est
                    # arrêté ici.
                    if processus.returncode is None:
                        os.killpg(processus.pid, signal.SIGKILL)
                        processus.wait()
            finally:
                if sigterm:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
            diviseur = 1024 * 1024 if sys.platform == "darwin" else 1024
            self.last_usage = (usage.ru_utime + usage.ru_stime, int(usage.ru_maxrss / diviseur))
            if os.waitstatus_to_exitcode(statut) != 0:
                message = journal.read_bytes().decode("utf-8", "replace").strip()[-400:]
                raise InvalidRequest(f"échec du rendu HyperFrames : {message}")
            return sortie.read_bytes()

    def _wait(self, processus: Any) -> tuple[int, Any]:
        """Attend le CLI avec wait4 : statut et consommation propres à ce processus."""
        limite = time.monotonic() + self.timeout_seconds
        while True:
            pid, statut, usage = os.wait4(processus.pid, os.WNOHANG)
            if pid:
                processus.returncode = os.waitstatus_to_exitcode(statut)
                return statut, usage
            if time.monotonic() > limite:
                # Le CLI lance Chromium et FFmpeg : tout le groupe est arrêté,
                # sinon ils survivent au délai et gardent CPU et mémoire.
                os.killpg(processus.pid, signal.SIGKILL)
                os.wait4(processus.pid, 0)
                processus.returncode = -9
                raise InvalidRequest(f"rendu HyperFrames dépassé ({self.timeout_seconds}s)")
            time.sleep(0.2)
