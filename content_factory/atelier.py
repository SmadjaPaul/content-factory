"""Atelier local : le service d'application commun au serveur MCP et au serveur web.

Une instance porte **un principal** et **un workspace**. Toute écriture du
domaine passe par :meth:`CommandBus.execute` avec ce principal ; les fichiers
vivent sous ``<racine>/<workspace>/<production>/``. Voir ``docs/atelier-local.md``.
"""

from __future__ import annotations

import errno
import fcntl
import functools
import hashlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import unicodedata
import uuid
import wave
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from . import parole, voix as synthese
from . import sous_titres_voix
from .canonical import canonical_json, digest
from .commands import COMMAND_SPECS
from .correction import GAIN_MIN_DB
from .edit import assert_valid_edit_document
from .entities import make_entity, new_id, utcnow_iso
from .errors import (
    ConflictError,
    ContentFactoryError,
    IntegrityError,
    InvalidRequest,
    PermissionDenied,
)
from .hyperframes import RATIOS
from .identity import AgentPrincipal, HumanPrincipal, Principal
from .media import FfmpegToolchain, mesurer
from .moteurs.base import ErreurMoteur
from .persistance import BusPersistant, creer_prive
from .publication import (MODES, Livreur, approbation_obligatoire, client_depuis_env, empreinte_publication,
                          verifier_texte)

BASE = "atelier.sqlite3"
MESSAGE_MAX = 2000
DISQUE_PLEIN = "espace disque insuffisant : libérer de la place puis réessayer"
EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm"})
#: Commandes qu'un humain peut déléguer à l'agent de l'atelier (aucune décision humaine).
PERMISSIONS_AGENT = tuple(sorted(
    ("production.create", "production.transition", "media.register", "rendition.register",
     "task.enqueue", "task.complete", "edit.version.commit", "review.comment.add",
     # ``publication.publish`` reste refusée si le workspace exige l'approbation.
     "publication.enqueue", "publication.publish")))
#: Étape suivante sur le chemin vers ``edit``.
_VERS_MONTAGE = {"draft": "ingest", "ingest": "analysis", "analysis": "edit",
                 "review": "edit", "approved": "edit", "failed": "ingest"}
_PRODUCTION = re.compile(r"prod_[0-9a-f]{32}")
_ORIGINAL = re.compile(r"[0-9a-f]{64}\.[a-z0-9]{3,4}")
_RENDU = re.compile(r"v[0-9]+-[0-9]+x[0-9]+\.mp4")
_PUBLICATION = re.compile(r"pub_[0-9a-f]{32}")
_VOIX = re.compile(r"(?:(ws_[0-9a-f]{32})/voix/)?([0-9a-f]{64}\.wav)")
#: Son du montage sous la voix off, si l'appelant ne précise rien.
VOLUME_SOUS_LA_VOIX_DB = -12.0


#: Longueur maximale du texte d'une publication, par type Postiz. Valeurs usuelles d'un compte sans
#: option payante, non vérifiées auprès des réseaux.
LIMITES_TEXTE = {"x": 280, "bluesky": 300, "mastodon": 500, "threads": 500, "instagram": 2200,
                 "instagram-standalone": 2200, "tiktok": 2200, "linkedin": 3000, "linkedin-page": 3000,
                 "youtube": 5000, "facebook": 63206}
SORTIE_SANS_PAROLE = ("pour avoir les mots, créer une nouvelle production (creer_production), y importer les "
                      "mêmes fichiers originaux, puis monter sans « sans_parole »")


#: Espace gardé libre par les imports (``CF_IMPORT_MARGE_MO``) : un rendu écrit environ 1,9 Gio
#: d'intermédiaires pour 5 minutes en 1080p.
MARGE_IMPORT_MO = 2048
#: Attente d'un import derrière un autre avant de refuser : le temps d'une copie locale, pas d'un téléchargement.
ATTENTE_IMPORT_S = 10.0


class CommandeRefusee(ContentFactoryError):
    """Commande rejetée par le bus (droit ou règle métier) ; le refus est audité."""

    def __init__(self, message: str, evenement: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.evenement = evenement


def _erreurs_claires(fonction: Callable) -> Callable:
    """Entrée illisible, base occupée, disque plein : une erreur métier, pas une trace."""

    @functools.wraps(fonction)
    def appel(*args: Any, **kwargs: Any) -> Any:
        for valeur in (*args, *kwargs.values()):
            if isinstance(valeur, Path):
                valeur = str(valeur)
            if isinstance(valeur, (str, int, float, list, tuple, dict)):
                try:
                    texte = canonical_json(valeur)
                    texte.encode("utf-8")
                except (TypeError, ValueError, RecursionError):
                    raise InvalidRequest("entrée illisible : caractère ou nombre invalide") from None
                if re.search(r"(?<!\\)(?:\\\\)*\\u0000", texte):
                    raise InvalidRequest("entrée illisible : octet nul interdit")
        try:
            return fonction(*args, **kwargs)
        except OSError as erreur:
            if erreur.errno in (errno.ENOSPC, errno.EDQUOT):
                raise ContentFactoryError(DISQUE_PLEIN) from None
            raise
        except ErreurMoteur as erreur:
            # L'outil de montage ne rend que le texte de ffmpeg ou de whisper.
            if "No space left on device" in str(erreur):
                raise ContentFactoryError(DISQUE_PLEIN) from None
            raise
        except sqlite3.OperationalError as erreur:
            if "disk is full" in str(erreur):
                raise ContentFactoryError(DISQUE_PLEIN) from None
            if "locked" in str(erreur) or "busy" in str(erreur):
                raise ConflictError("base occupée par une autre opération : réessayer") from None
            raise ContentFactoryError("base de données inaccessible") from None
        except sqlite3.DatabaseError:
            raise ContentFactoryError("base de données illisible") from None

    return appel


def _entier(valeur: Any, nom: str) -> int:
    if type(valeur) is not int:
        raise InvalidRequest(f"{nom} : nombre entier attendu")
    return valeur


def _message(valeur: Any) -> str:
    if not isinstance(valeur, str) or not valeur.strip():
        raise InvalidRequest("le message d'origine est obligatoire")
    if len(valeur) > MESSAGE_MAX:
        raise InvalidRequest(f"message trop long : {MESSAGE_MAX} caractères au plus")
    return valeur


def _reseau(nom: Any) -> Optional[str]:
    """Type Postiz du réseau ; « X » et « twitter » désignent ``x``."""
    if not isinstance(nom, str):
        return None
    nom = nom.strip().lower()
    return "x" if nom == "twitter" else nom


#: Lien que X compte sûrement 23 : domaine ASCII, extension courante, chemin sans ponctuation finale.
_LIEN_SUR = re.compile(r"(?<![\w@.-])(?:https?://)?(?:[a-z0-9-]+\.)+"
                       r"(?:com|org|net|fr|io|be|ch|ca|eu|de|uk|co|me|tv|app|dev|info)(?![\w-])"
                       r"(?:[/?#](?:[a-z0-9\-._~/?#=&%+:,;@]*[a-z0-9/_#=-])?)?", re.IGNORECASE)
#: Ce qui pourrait être un lien : compté au plus haut, sa longueur ou 23.
_LIEN_DOUTEUX = re.compile(r"\S*(?:https?://|[^\W\d_]\.[^\W\d_]{2})\S*", re.IGNORECASE)


def _poids_x(texte: str) -> int:
    """Latin et ponctuation comptent 1, le reste 2."""
    return sum(1 if c <= "\u10ff" or "\u2000" <= c <= "\u200d" or "\u2010" <= c <= "\u201f"
               or "\u2032" <= c <= "\u2037" else 2 for c in texte)


def _longueur(texte: str, reseau: Optional[str]) -> int:
    """Longueur de ``texte`` comme ``reseau`` la compte ; en cas de doute, au plus haut."""
    texte = unicodedata.normalize("NFC", texte)
    if reseau == "bluesky":  # graphèmes : au plus autant que de points de code ; un lien compte en entier
        return len(texte)
    if reseau == "x":
        total, fin = 0, 0
        for lien in [*_LIEN_SUR.finditer(texte), None]:
            reste = texte[fin:lien.start() if lien else len(texte)]
            douteux = _LIEN_DOUTEUX.findall(reste)
            total += _poids_x(reste) + sum(max(0, 23 - _poids_x(d)) for d in douteux)
            if lien:
                total, fin = total + 23, lien.end()
        return total
    return len(texte.encode("utf-16-le")) // 2  # un emoji en vaut deux


def _avec_attribution(texte: str, reseau: Optional[str]) -> tuple[str, str]:
    """``texte`` suivi de l'attribution de la voix, une seule fois ; rend aussi la forme présente.

    La longue, sinon la courte si la longue ne tient pas dans la limite ; refus plutôt que coupure.
    """
    limite = LIMITES_TEXTE.get(reseau)
    formes = (synthese.ATTRIBUTION, synthese.ATTRIBUTION_COURTE)
    presente = next((f for f in formes if " ".join(f.split()) in " ".join(texte.split())), None)
    for forme in (presente,) if presente else formes:
        legende = texte if presente else f"{texte.rstrip()}\n\n{forme}".lstrip()
        if not limite or _longueur(legende, reseau) <= limite:
            return legende, forme
    conseil = (f" ou remplacer l'attribution longue par la courte : « {synthese.ATTRIBUTION_COURTE} »"
               if presente == synthese.ATTRIBUTION else "")
    raise InvalidRequest(f"texte trop long pour « {reseau} » (limite {limite}) avec l'attribution obligatoire "
                         f"de la voix off : retirer {_longueur(legende, reseau) - limite} caractères du texte"
                         f"{conseil}. Rien n'est coupé.")


def _verifier_place(dossier: Path, demande: int = 0) -> None:
    """Refuse si écrire ``demande`` octets entame la marge gardée libre sur le volume de ``dossier``.

    Rien n'est effacé pour faire de la place.
    """
    reglage = os.environ.get("CF_IMPORT_MARGE_MO") or str(MARGE_IMPORT_MO)
    if not reglage.isascii() or not reglage.isdigit():
        raise InvalidRequest("CF_IMPORT_MARGE_MO : nombre entier de Mio attendu")
    marge, libre = int(reglage), shutil.disk_usage(dossier).free
    if libre - demande < marge << 20:
        demandes = -(-demande // (1 << 20))  # arrondi au-dessus
        raise ContentFactoryError(f"place insuffisante sur le volume : {libre >> 20} Mio libres, "
                                  f"{demandes + marge} Mio demandés ({demandes} Mio à écrire et une marge de "
                                  f"{marge} Mio). Aucune vidéo existante n'est supprimée.")


def _dossier_prive(chemin: Path) -> Path:
    """Crée ``chemin`` et ses parents manquants sans accès pour les autres comptes."""
    if not chemin.is_dir():
        _dossier_prive(chemin.parent)
        chemin.mkdir(mode=0o700, exist_ok=True)
    return chemin


def _racine_privee(racine: Path) -> Path:
    racine = Path(racine).resolve()
    _dossier_prive(racine)
    os.chmod(racine, 0o700)
    return racine


def _contient(dossier: Path, chemin: Path) -> bool:
    """``chemin`` est ``dossier`` ou l'un de ses descendants (casse du disque comprise)."""
    return dossier.exists() and any(p.exists() and p.samefile(dossier) for p in (chemin, *chemin.parents))


def _ouvrir_sous(depot: Path, parties: Sequence[str]) -> int:
    """Descripteur d'un fichier régulier du dépôt, sans suivre aucun lien à l'ouverture."""
    descripteur = os.open(depot, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for partie in parties:
            suivant = os.open(partie, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descripteur)
            os.close(descripteur)
            descripteur = suivant
        if not stat.S_ISREG(os.fstat(descripteur).st_mode):
            raise InvalidRequest("fichier absent du dossier de dépôt autorisé")
    except BaseException:
        os.close(descripteur)
        raise
    return descripteur


@_erreurs_claires
def creer_espace(racine: Path, nom: str, sujet: str, *, role: str = "owner") -> str:
    """Amorçage local : un workspace et son membre (aucune commande ne les crée)."""
    bus = BusPersistant(_racine_privee(racine) / BASE)
    workspace = make_entity("Workspace", id=new_id("Workspace"), name=nom,
                            slug=f"{re.sub(r'[^a-z0-9]+', '-', nom.lower()).strip('-') or 'espace'}",
                            created_at=utcnow_iso())
    membre = make_entity("Membership", id=new_id("Membership"), workspace_id=workspace["id"],
                         subject=sujet, role=role, created_at=utcnow_iso())
    with bus.base.transaction():
        bus.state.put("Workspace", workspace)
        bus.state.put("Membership", membre)
    bus.base.fermer()
    return workspace["id"]


def _sha256(chemin: Path) -> str:
    with chemin.open("rb") as flux:
        return hashlib.file_digest(flux, "sha256").hexdigest()


def _duree_son_ms(chemin: Path) -> int:
    with wave.open(str(chemin)) as son:
        return son.getnframes() * 1000 // son.getframerate()


def _alerte_voix(document: Mapping[str, Any]) -> list[str]:
    """Dit quand la voix off, placée à un instant fixe, ne tient plus dans le montage."""
    voix_off = document.get("voix_off")
    if not voix_off:
        return []
    duree = document["duration_ms"]
    if voix_off["debut_ms"] >= duree:
        return [f"La voix off débute à {voix_off['debut_ms']} ms, après la fin du montage ({duree} ms) : "
                "elle n'est plus entendue."]
    if (depasse := voix_off["debut_ms"] + voix_off["duree_ms"] - duree) > 0:
        return [f"La voix off est coupée à la fin du montage : {depasse} ms ne sont pas entendues."]
    return []


class Atelier:
    """Opérations de montage d'un principal dans son workspace."""

    @_erreurs_claires
    def __init__(self, racine: Path, moteur: Any, principal: Principal, *,
                 depot: Optional[Path] = None, workspace_id: Optional[str] = None,
                 correction: Any = None, sonde: Optional[Callable[[Path], Any]] = None,
                 mesure: Optional[Callable[[Path], Mapping[str, Any]]] = None) -> None:
        """``depot`` : seul dossier d'où importer. ``correction`` : module de montage
        (``content_factory.correction``). ``sonde`` : métadonnées d'un média (ffprobe).
        ``mesure`` : ce que l'aperçu et l'export disent du fichier rendu."""
        self.racine = _racine_privee(racine)
        self.moteur, self.principal = moteur, principal
        self.depot = Path(depot).resolve() if depot is not None else None
        if self.depot and (_contient(self.depot, self.racine) or _contient(self.racine, self.depot)):
            raise InvalidRequest("le dossier de dépôt et la racine ne doivent pas être imbriqués")
        self.correction = correction or importlib.import_module(".correction", __package__)
        self.sonde = sonde or FfmpegToolchain().probe
        self.mesure = mesure or mesurer
        self.bus = BusPersistant(self.racine / BASE)
        self.workspace_id = workspace_id or self._workspace_du_principal()
        self._acces()
        with self._verrou_lourd(attendre=False) as libre:
            if libre:
                self._effacer_restes()

    def fermer(self) -> None:
        self.bus.base.fermer()

    # -- Droits ---------------------------------------------------------------

    def _workspace_du_principal(self) -> str:
        if isinstance(self.principal, HumanPrincipal):
            espaces = {m["workspace_id"] for m in self.bus.state.find("Membership", subject=self.principal.subject)}
        else:
            delegation = self.bus.state.get("Delegation", self.principal.delegation_id)
            espaces = ({delegation["workspace_id"]}
                       if delegation and delegation["agent"] == self.principal.subject else set())
        if len(espaces) != 1:
            raise PermissionDenied("aucun workspace unique pour ce principal : préciser workspace_id")
        return espaces.pop()

    def _acces(self) -> None:
        """Droit de lecture : membre du workspace, ou agent sous délégation valide."""
        if isinstance(self.principal, AgentPrincipal):
            self.bus._authorize(self._enveloppe("edit.version.commit", {}), self.principal)
        elif self.bus.state.role_for(self.workspace_id, self.principal.subject) is None:
            raise PermissionDenied("aucun rôle dans ce workspace")

    def _exiger(self, kind: str, /, **payload: Any) -> None:
        """Avant un travail long : la commande sera-t-elle autorisée ?

        Sinon elle est émise telle quelle, pour que le bus la refuse et l'audite.
        """
        try:
            self.bus._authorize(self._enveloppe(kind, payload), self.principal)
        except PermissionDenied:
            self._commande(kind, **payload)

    # -- Bus ------------------------------------------------------------------

    def _enveloppe(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"id": new_id("Command"), "kind": kind, "idempotency_key": uuid.uuid4().hex,
                "actor": self.principal.subject, "workspace_id": self.workspace_id,
                "payload": dict(payload), "created_at": utcnow_iso()}

    def _commande(self, kind: str, /, expected_version: Optional[int] = None, **payload: Any) -> Mapping[str, Any]:
        enveloppe = self._enveloppe(kind, payload)
        if expected_version is not None:
            enveloppe["expected_version"] = expected_version
        resultat = self.bus.execute(enveloppe, principal=self.principal)
        if resultat.status != "ok":
            evenement = self.bus.audit.trouver(resultat.audit_id)
            raise CommandeRefusee(resultat.error, evenement)
        return resultat.result

    @contextmanager
    def _groupe(self) -> Iterator[None]:
        """Plusieurs commandes d'un seul tenant : tout ou rien, refus conservé."""
        try:
            with self.bus.base.transaction():
                yield
        except CommandeRefusee as refus:
            if refus.evenement and not self.bus.audit.trouver(refus.evenement["id"]):
                self.bus.audit.restaurer(refus.evenement)
            raise

    # -- Rejeu ----------------------------------------------------------------

    def _empreinte(self, demande: Sequence[Any]) -> str:
        return digest([self.principal.subject, *demande])

    def _deja_fait(self, cle: Optional[str], demande: Sequence[Any]) -> Optional[dict[str, Any]]:
        if cle is None:
            return None
        self._acces()
        lignes = self.bus.base.lire("select empreinte, resultat from demandes where workspace_id = ? and cle = ?",
                                    self.workspace_id, cle)
        if not lignes:
            return None
        if lignes[0][0] != self._empreinte(demande):
            raise ConflictError(f"clé {cle!r} déjà utilisée pour une autre demande")
        return json.loads(lignes[0][1])

    def _une_fois(self, cle: Optional[str], demande: Sequence[Any],
                  action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Exécute ``action`` d'un seul tenant ; même ``cle`` = même résultat, sans nouvel effet."""
        with self._groupe():
            fait = self._deja_fait(cle, demande)
            if fait is not None:
                return fait
            resultat = action()
            if cle is not None:
                self.bus.base.ecrire("insert into demandes values (?, ?, ?, ?)", self.workspace_id, cle,
                                     self._empreinte(demande), json.dumps(resultat, ensure_ascii=False))
            return resultat

    # -- Lecture interne ------------------------------------------------------

    def _production(self, production_id: str) -> dict[str, Any]:
        self._acces()
        production = None
        if isinstance(production_id, str) and _PRODUCTION.fullmatch(production_id):
            production = self.bus.state.get("Production", production_id)
        # Même message pour une production absente et pour celle d'un autre workspace.
        if production is None or production["workspace_id"] != self.workspace_id:
            raise InvalidRequest("production inconnue")
        return production

    def _dossier(self, production_id: str) -> Path:
        return self.racine / self.workspace_id / production_id

    def _cle_objet(self, prefixe: str, production_id: str, nom: str) -> dict[str, str]:
        return {"bucket": "local", "key": f"{prefixe}/{self.workspace_id}/{production_id}/{nom}"}

    def _assets(self, production_id: str) -> list[dict[str, Any]]:
        prefixe = self._cle_objet("originals", production_id, "")["key"]
        return [a for a in self.bus.state.find("MediaAsset", workspace_id=self.workspace_id)
                if a["object_ref"]["key"].startswith(prefixe)]

    def _original(self, production_id: str, asset: Mapping[str, Any]) -> Path:
        """Fichier original, après contrôle de son empreinte."""
        nom = asset["object_ref"]["key"].rsplit("/", 1)[-1]
        if not _ORIGINAL.fullmatch(nom):
            raise IntegrityError("référence d'original invalide")
        chemin = self._dossier(production_id) / "originaux" / nom
        if not chemin.is_file() or _sha256(chemin) != asset["provenance"]["sha256"]:
            raise IntegrityError(f"original absent ou modifié : {asset['id']}")
        return chemin

    def _versions(self, production_id: str) -> list[dict[str, Any]]:
        return sorted(self.bus.state.find("EditVersion", production_id=production_id), key=lambda v: v["version"])

    def _version(self, production_id: str, version: Optional[int] = None) -> dict[str, Any]:
        """La version demandée, ou la courante."""
        versions = self._versions(production_id)
        if not versions:
            raise InvalidRequest("aucun montage : utiliser monter")
        if version is None:
            return versions[-1]
        for candidate in versions:
            if type(version) is int and candidate["version"] == version:
                return candidate
        raise InvalidRequest(f"version {version!r} inconnue")

    def _mots(self, production_id: str, document: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Transcription du montage : les sources dans l'ordre, les mots renumérotés."""
        mots: list[dict[str, Any]] = []
        for source in document["sources"]:
            fichier = self._dossier(production_id) / "transcriptions" / f"{source['sha256']}.json"
            attendus = {r["sha256"] for r in self.bus.state.find("Rendition", media_asset_id=source["media_asset_id"])
                        if r["kind"] == "transcript"}
            if not fichier.is_file() or _sha256(fichier) not in attendus:
                raise IntegrityError("transcription absente ou modifiée")
            for mot in json.loads(fichier.read_text("utf-8"))["mots"]:
                mots.append({**mot, "id": len(mots), "source_id": source["id"]})
        return mots

    def _datation(self, production_id: str, document: Mapping[str, Any]) -> list[dict[str, str]]:
        """Origine des dates des mots, par source : `raison` dit pourquoi elles sont restées Whisper."""
        rendu = []
        for source in document["sources"]:
            fichier = self._dossier(production_id) / "transcriptions" / f"{source['sha256']}.json"
            if datage := json.loads(fichier.read_text("utf-8")).get("datage"):
                rendu.append({"source_id": source["id"], **datage})
        return rendu

    def _avertissements(self, production_id: str, document: Mapping[str, Any]) -> list[str]:
        """Ce que la personne doit savoir de la transcription, pour chaque version du montage."""
        if document.get("sans_parole"):
            return []
        dossier = self._dossier(production_id) / "transcriptions"
        sources, inconnues = [], []
        for source in document["sources"]:
            try:  # un avertissement ne bloque jamais une action
                if json.loads((dossier / f"{source['sha256']}.json").read_text("utf-8")).get("voix_non_controlee"):
                    sources.append(source["id"])
            except (OSError, ValueError, AttributeError):
                inconnues.append(source["id"])
        avertissements = []
        if sources:
            avertissements.append("Attention : sous-titres non contrôlés, la détection de voix n'a pas fonctionné "
                                  f"({', '.join(sources)}). Un texte peut avoir été inventé sur de la musique "
                                  "ou du bruit : vérifier à l'écoute.")
        if inconnues:
            avertissements.append(f"Attention : contrôle de la voix inconnu pour cette version "
                                  f"({', '.join(inconnues)}) : vérifier à l'écoute.")
        return avertissements

    # -- Écriture interne -----------------------------------------------------

    def _amener_au_montage(self, production_id: str) -> None:
        etape = self.bus.state.get("Production", production_id)["stage"]
        while etape != "edit":
            if etape not in _VERS_MONTAGE:
                raise InvalidRequest(f"production {etape!r} : le montage n'est plus modifiable")
            etape = self._commande("production.transition", production_id=production_id,
                                   to_stage=_VERS_MONTAGE[etape])["stage"]

    def _relire(self, production_id: str, document: Mapping[str, Any],
                mots: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Montage relu et zones de son sans mot de ses sources (empreintes déjà vérifiées par ``_mots``)."""
        montage = self.correction.lire_montage(document, mots)
        montage["dates"] = {m["id"]: (m["debut_ms"], m["fin_ms"]) for m in mots}
        pauses = []
        for source in document["sources"]:
            fichier = self._dossier(production_id) / "transcriptions" / f"{source['sha256']}.json"
            pauses.extend({**p, "source_id": source["id"]}
                          for p in json.loads(fichier.read_text("utf-8"))["pauses"])
        return montage, parole.zones_sans_mot(mots, pauses, document["sources"])

    def _appliquer(self, production_id: str, courante: Mapping[str, Any],
                   operations: Sequence[Mapping[str, Any]]) -> tuple[dict, list[str], dict, dict, list]:
        """Nouveau document et son résumé, sans rien écrire.

        Sans paroles, il n'y a rien à relire : les trois derniers éléments sont vides.
        """
        if courante["document"].get("sans_parole"):
            document, resume = self.correction.appliquer(courante["document"], [], operations)
            return document, resume, {}, {}, []
        mots = self._mots(production_id, courante["document"])
        document, resume = self.correction.appliquer(courante["document"], mots, operations)
        avant, zones = self._relire(production_id, courante["document"], mots)
        apres, _ = self._relire(production_id, document, mots)
        if document["duration_ms"] != courante["document"]["duration_ms"]:
            resume = [*resume, *_alerte_voix(document)]
        return document, [*resume, *parole.alertes(zones, avant, apres)], avant, apres, zones

    def _deposer(self, production_id: str, document: Mapping[str, Any], message: str,
                 resume: Sequence[str]) -> dict[str, Any]:
        """Nouvelle version et sa note (message d'origine, résumé des changements)."""
        self._amener_au_montage(production_id)
        versions = self._versions(production_id)
        resume = [*resume, *(a for a in self._avertissements(production_id, document) if a not in resume)]
        depot = self._commande("edit.version.commit", production_id=production_id, document=document,
                               expected_version=(versions[-1]["version"] if versions else 0) + 1)
        self._commande("review.comment.add", production_id=production_id,
                       edit_version_id=depot["edit_version_id"], body=message,
                       anchor={"type": "version", "message": message, "resume": list(resume)})
        return {"production_id": production_id, "version": depot["version"],
                "edit_version_id": depot["edit_version_id"], "resume": list(resume)}

    def _attendre(self, production_id: str, version_attendue: int) -> dict[str, Any]:
        courante = self._version(production_id)
        if courante["version"] != version_attendue:
            raise ConflictError(f"version attendue {version_attendue}, version courante {courante['version']}")
        return courante

    @contextmanager
    def _verrou_lourd_borne(self) -> Iterator[None]:
        """Le verrou lourd, attendu au plus ``ATTENTE_IMPORT_S`` : au-delà, refus sans avoir rien écrit."""
        fin = time.monotonic() + ATTENTE_IMPORT_S
        while True:
            with self._verrou_lourd(attendre=False) as libre:
                if libre:
                    yield
                    return
            if time.monotonic() >= fin:
                raise ConflictError("occupé par un rendu, une transcription ou un autre import : "
                                    "réessaie dans quelques minutes")
            time.sleep(0.2)

    @contextmanager
    def _verrou_lourd(self, *, attendre: bool = True) -> Iterator[bool]:
        """Un seul rendu ou une seule transcription à la fois pour toute la racine.

        ``attendre=False`` : ne bloque pas et donne ``False`` si le verrou est pris.
        """
        creer_prive(self.racine / "verrou-lourd")
        with open(self.racine / "verrou-lourd", "a") as verrou:
            try:
                fcntl.flock(verrou, fcntl.LOCK_EX | (0 if attendre else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    @contextmanager
    def _verrou_imports(self) -> Iterator[None]:
        """Une seule copie d'import à la fois : la suivante voit la place déjà prise et est refusée avant
        de copier. Elle attend au plus ``ATTENTE_IMPORT_S``, puis refuse sans avoir rien écrit. À prendre
        après le verrou lourd, jamais avant."""
        creer_prive(self.racine / "verrou-imports")
        with open(self.racine / "verrou-imports", "a") as verrou:
            fin = time.monotonic() + ATTENTE_IMPORT_S
            while True:
                try:
                    fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= fin:
                        raise ContentFactoryError(
                            "un autre import est en cours, réessaie dans quelques minutes") from None
                    time.sleep(0.2)
            yield

    @contextmanager
    def _provisoire(self, dossier: Path, suffixe: str) -> Iterator[Path]:
        """Chemin provisoire dans ``dossier`` (pour ``os.replace``), effacé s'il reste."""
        _dossier_prive(dossier)
        chemin = dossier / f".tmp-{uuid.uuid4().hex}{suffixe}"
        try:
            yield chemin
        finally:
            chemin.unlink(missing_ok=True)

    # -- Opérations -----------------------------------------------------------

    @_erreurs_claires
    def creer_production(self, titre: str, *, ratio: str = "16:9", duree_cible_ms: int = 60_000,
                         cle: Optional[str] = None) -> dict[str, Any]:
        if ratio not in RATIOS:
            raise InvalidRequest(f"ratio {ratio!r} inconnu (attendus : {', '.join(RATIOS)})")

        def creer() -> dict[str, Any]:
            resultat = self._commande("production.create", title=titre, target_ratio=ratio,
                                      target_duration_ms=duree_cible_ms)
            return {"production_id": resultat["production_id"]}

        return self._une_fois(cle, ["creer_production", titre, ratio, duree_cible_ms], creer)

    @_erreurs_claires
    def lister_productions(self) -> list[dict[str, Any]]:
        self._acces()
        return [{"production_id": p["id"], "titre": p["title"], "etape": p["stage"], "ratio": p["target_ratio"]}
                for p in self.bus.state.find("Production", workspace_id=self.workspace_id)]

    @_erreurs_claires
    def importer(self, production_id: str, chemin: Path | str, *, cle: Optional[str] = None) -> dict[str, Any]:
        """Copie un fichier du dossier de dépôt, nommé par son SHA-256, en lecture seule."""
        self._production(production_id)
        self._exiger("media.register")
        if self.depot is None:
            raise PermissionDenied("aucun dossier de dépôt autorisé pour l'import")
        source = (self.depot / chemin).resolve()  # liens symboliques résolus avant le contrôle
        if not source.is_relative_to(self.depot):
            raise InvalidRequest("fichier absent du dossier de dépôt autorisé")
        try:
            descripteur = _ouvrir_sous(self.depot, source.relative_to(self.depot).parts)
        except OSError:
            raise InvalidRequest("fichier absent du dossier de dépôt autorisé")
        extension = source.suffix.lower()
        if extension not in EXTENSIONS:
            os.close(descripteur)
            raise InvalidRequest(f"extension non prise en charge (attendues : {', '.join(sorted(EXTENSIONS))})")
        dossier = self._dossier(production_id) / "originaux"
        with os.fdopen(descripteur, "rb") as flux, self._verrou_imports():
            taille = os.fstat(flux.fileno()).st_size
            try:
                _verifier_place(self.racine, taille)
            except ContentFactoryError:
                empreinte = hashlib.file_digest(flux, "sha256").hexdigest()
                deja = self._deja_importe(production_id, empreinte)
                if deja is None:
                    raise
                return self._une_fois(cle, ["importer", production_id, empreinte], lambda: deja)  # rien à copier
            with self._provisoire(dossier, ".depot" + extension) as copie:
                creer_prive(copie)
                with copie.open("wb") as destination:
                    # Verrou du fichier, tenu jusqu'à l'enregistrement : le démarrage n'efface que les
                    # copies d'un processus arrêté. Un import n'attend pas la fin d'un rendu.
                    fcntl.flock(destination, fcntl.LOCK_EX)

                    def ecrire(bloc: bytes) -> None:
                        _verifier_place(dossier, max(taille - destination.tell(), len(bloc)))
                        destination.write(bloc)

                    shutil.copyfileobj(flux, SimpleNamespace(write=ecrire))
                    destination.flush()
                    return self._enregistrer_original(production_id, copie, extension, cle)

    def _enregistrer_original(self, production_id: str, copie: Path, extension: str,
                              cle: Optional[str]) -> dict[str, Any]:
        """Contrôle la copie provisoire et l'enregistre sous son SHA-256, en lecture seule."""
        empreinte = _sha256(copie)
        info = self.sonde(copie)
        if min(info.duration_ms, info.width, info.height, info.fps) < 1:
            raise InvalidRequest("ce fichier n'est pas une vidéo exploitable")
        nom = empreinte + extension

        def enregistrer() -> dict[str, Any]:
            deja = self._deja_importe(production_id, empreinte)
            if deja is not None:
                return deja
            if self._versions(production_id):
                raise InvalidRequest("le montage existe déjà : importer avant de monter")
            if self.bus.state.get("Production", production_id)["stage"] == "draft":
                self._commande("production.transition", production_id=production_id, to_stage="ingest")
            identifiant = self._commande(
                "media.register", provenance={"source": "upload", "sha256": empreinte, "immutable": True},
                media={"duration_ms": info.duration_ms, "fps": info.fps, "width": info.width,
                       "height": info.height, "container": info.container},
                object_ref={**self._cle_objet("originals", production_id, nom),
                            "size_bytes": copie.stat().st_size})["media_asset_id"]
            os.chmod(copie, 0o400)
            os.replace(copie, self._dossier(production_id) / "originaux" / nom)
            return {"media_asset_id": identifiant, "sha256": empreinte, "duree_ms": info.duration_ms}

        return self._une_fois(cle, ["importer", production_id, empreinte], enregistrer)

    def _deja_importe(self, production_id: str, empreinte: str) -> Optional[dict[str, Any]]:
        """Résultat de l'import d'une vidéo déjà enregistrée dans la production, après contrôle."""
        existant = next((a for a in self._assets(production_id) if a["provenance"]["sha256"] == empreinte), None)
        if existant is None:
            return None
        self._original(production_id, existant)
        return {"media_asset_id": existant["id"], "sha256": empreinte, "duree_ms": existant["media"]["duration_ms"]}

    @_erreurs_claires
    def lister_medias_postmill(self, postmill: Any, page: int = 1) -> dict[str, Any]:
        """Vidéos de la médiathèque de la personne ; même droit que l'import."""
        self._acces()
        self._exiger("media.register")
        return postmill.lister_videos(page)

    @_erreurs_claires
    def importer_depuis_postmill(self, production_id: str, media_id: str, postmill: Any, *,
                                 cle: Optional[str] = None) -> dict[str, Any]:
        """Comme :meth:`importer`, depuis la médiathèque Postmill. L'adresse ne vient jamais de l'appelant."""
        self._production(production_id)
        self._exiger("media.register")
        if self._versions(production_id):  # avant de télécharger jusqu'à 1 Gio pour rien
            raise InvalidRequest("le montage existe déjà : importer avant de monter")
        _verifier_place(self.racine)
        # Occupé : refus avant tout appel à Postmill. Le verrou est rendu tout de suite, pour que ces
        # appels ne retardent ni rendu ni transcription.
        with self._verrou_lourd_borne():
            pass
        chemin = postmill.localiser(media_id)
        extension = Path(chemin).suffix.lower()
        if extension not in EXTENSIONS:
            raise InvalidRequest(f"extension non prise en charge (attendues : {', '.join(sorted(EXTENSIONS))})")
        dossier = self._dossier(production_id) / "originaux"
        # « .postmill » : ces copies n'existent que sous le verrou lourd, le démarrage peut les effacer.
        with self._verrou_lourd_borne(), self._verrou_imports(), \
                self._provisoire(dossier, ".postmill" + extension) as copie:
            creer_prive(copie)
            postmill.telecharger(chemin, copie, place=lambda reste: _verifier_place(dossier, reste))
            # Délégation révoquée ou réduite pendant le téléchargement : rien n'est gardé.
            self._acces()
            self._exiger("media.register")
            return self._enregistrer_original(production_id, copie, extension, cle)

    @_erreurs_claires
    def monter(self, production_id: str, *, message: str = "Premier montage", sans_parole: bool = False,
               cle: Optional[str] = None) -> dict[str, Any]:
        """Transcrit les originaux puis dépose la version 1.

        ``sans_parole`` : choix explicite de l'appelant. Rien n'est transcrit, chaque vidéo est gardée
        entière, sans sous-titre. Une transcription en échec ne mène jamais à ce montage.
        """
        message = _message(message)
        if type(sans_parole) is not bool:
            raise InvalidRequest("sans_parole : true ou false")
        demande = ["monter", production_id, message, *(["sans_parole"] if sans_parole else [])]
        production = self._production(production_id)
        fait = self._deja_fait(cle, demande)
        if fait is not None:
            return fait
        self._exiger("edit.version.commit", production_id=production_id)
        assets = self._assets(production_id)
        if not assets:
            raise InvalidRequest("aucun média : utiliser importer")
        if existantes := self._versions(production_id):
            raise ConflictError("le montage existe déjà : " + (SORTIE_SANS_PAROLE
                                if existantes[-1]["document"].get("sans_parole") else "utiliser corriger"))
        sources, transcriptions, pauses, ecartes = [], [], [], []
        with self._verrou_lourd():
            for rang, asset in enumerate(assets, 1):
                original = self._original(production_id, asset)
                sha, identifiant = asset["provenance"]["sha256"], f"src-{rang}"
                sources.append({"id": identifiant, "media_asset_id": asset["id"], "sha256": sha,
                                "object_ref": asset["object_ref"], "duration_ms": asset["media"]["duration_ms"],
                                "width": asset["media"]["width"], "height": asset["media"]["height"],
                                "fps": asset["media"]["fps"]})
                if sans_parole:
                    continue
                dossier = self._dossier(production_id) / "transcriptions"
                fichier = dossier / f"{sha}.json"
                # Un repli sur les dates Whisper n'est pas gardé : on réessaie à chaque nouveau montage.
                if not fichier.is_file() or json.loads(fichier.read_text("utf-8")).get("datage", {}).get("raison"):
                    with tempfile.TemporaryDirectory(dir=self.racine, prefix="travail-") as travail:
                        contenu = {"mots": self.moteur.transcrire(original, Path(travail), source_id=identifiant,
                                                                   premier_id=len(transcriptions)),
                                   "pauses": self.moteur.pauses(original)}
                        if datage := getattr(self.moteur, "datage", None):
                            contenu["datage"] = dict(datage)
                        if retires := getattr(self.moteur, "ecartes", None):
                            contenu["ecartes"] = list(retires)
                        if getattr(self.moteur, "voix_non_controlee", False):
                            contenu["voix_non_controlee"] = True
                    with self._provisoire(dossier, ".json") as copie:
                        creer_prive(copie)
                        copie.write_text(json.dumps(contenu, ensure_ascii=False), "utf-8")
                        os.replace(copie, fichier)
                contenu = json.loads(fichier.read_text("utf-8"))
                for mot in contenu["mots"]:
                    transcriptions.append({**mot, "id": len(transcriptions), "source_id": identifiant})
                pauses.extend({**p, "source_id": identifiant} for p in contenu["pauses"])
                ecartes.extend(f"Texte écarté, aucune voix détectée (probablement inventé par la transcription) : "
                               f"« {e['texte']} », {e['debut_ms'] / 1000:.2f} à {e['fin_ms'] / 1000:.2f} s "
                               f"de {identifiant}." for e in contenu.get("ecartes", []))

        reglages = {"production_id": production_id, "ratio": production["target_ratio"],
                    "fps": 50 if assets[0]["media"]["fps"] >= 49 else 25, "titre": production["title"]}
        if sans_parole:
            document = self.correction.document_sans_parole(sources, **reglages)
        elif not transcriptions:
            raise InvalidRequest(" ".join(["aucune parole reconnue : pour garder la vidéo entière sans "
                                           "sous-titres, relancer monter avec sans_parole à true.", *ecartes]))
        else:
            document = self.correction.document_initial(transcriptions, sources, pauses, **reglages)

        def deposer() -> dict[str, Any]:
            if self._versions(production_id):
                raise ConflictError("le montage existe déjà : utiliser corriger")
            if [a["id"] for a in self._assets(production_id)] != [s["media_asset_id"] for s in sources]:
                raise ConflictError("un média a été importé pendant le montage : relancer monter")
            for source in [] if sans_parole else sources:
                sha = source["sha256"]
                self._commande(
                    "rendition.register", media_asset_id=source["media_asset_id"], kind="transcript",
                    object_ref=self._cle_objet("transcripts", production_id, f"{sha}.json"),
                    sha256=_sha256(self._dossier(production_id) / "transcriptions" / f"{sha}.json"))
            resume = ("Montage sans paroles : vidéos entières, sans sous-titres." if sans_parole
                      else "Premier montage à partir des médias importés.")
            rendu = self._deposer(production_id, document, message, [resume, *ecartes])
            return {**rendu, "datation": [] if sans_parole else self._datation(production_id, document)}

        return self._une_fois(cle, demande, deposer)

    @_erreurs_claires
    def corriger(self, production_id: str, operations: Sequence[Mapping[str, Any]], message: str,
                 version_attendue: int, *, cle: Optional[str] = None, simuler: bool = False) -> dict[str, Any]:
        """Applique les opérations à la version courante ; tout ou rien.

        ``simuler`` : mêmes validations et même résumé, avec la partie touchée relue,
        mais aucune version, aucun événement et aucun rendu.
        """
        self._production(production_id)
        message = _message(message)
        _entier(version_attendue, "version_attendue")
        if not isinstance(operations, (list, tuple)):
            raise InvalidRequest("operations : liste attendue")
        sans_parole = self._version(production_id)["document"].get("sans_parole")
        if sans_parole and not (operations and all(
                isinstance(o, Mapping) and o.get("op") in self.correction.SANS_PAROLE for o in operations)):
            raise InvalidRequest("ce montage est sans paroles : il n'y a aucun mot à corriger (seules les "
                                 f"opérations {', '.join(self.correction.SANS_PAROLE)} sont possibles, avec "
                                 "poser_voix_off, revenir_a et exporter). " + SORTIE_SANS_PAROLE)

        if simuler:
            courante = self._attendre(production_id, version_attendue)
            etape = self.bus.state.get("Production", production_id)["stage"]
            if etape != "edit" and etape not in _VERS_MONTAGE:
                raise InvalidRequest(f"production {etape!r} : le montage n'est plus modifiable")
            # Mêmes droits que l'enregistrement.
            if etape != "edit":
                self._exiger("production.transition", production_id=production_id, to_stage=_VERS_MONTAGE[etape])
            self._exiger("edit.version.commit", production_id=production_id)
            self._exiger("review.comment.add", production_id=production_id)
            document, resume, avant, apres, zones = self._appliquer(production_id, courante, operations)
            simulation = {"production_id": production_id, "version": courante["version"], "simulation": True,
                          "resume": resume}
            if sans_parole:
                video = next(p for p in document["tracks"] if p["kind"] == "video")["clips"]
                return {**simulation, "duree_ms": document["duration_ms"],
                        "plans": [{k: c[k] for k in ("id", "source_id", "start_ms", "in_ms", "out_ms")}
                                  for c in video]}
            return {**simulation, **parole.touche(avant, apres),
                    "parole_non_transcrite": parole.entendues(zones, apres["plans"])}

        def corriger() -> dict[str, Any]:
            courante = self._attendre(production_id, version_attendue)
            document, resume = self._appliquer(production_id, courante, operations)[:2]
            return self._deposer(production_id, document, message, resume)

        return self._une_fois(cle, ["corriger", production_id, list(operations), message, version_attendue], corriger)

    @_erreurs_claires
    def revenir_a(self, production_id: str, version: int, *, version_attendue: Optional[int] = None,
                  message: Optional[str] = None, cle: Optional[str] = None) -> dict[str, Any]:
        """Nouvelle version identique à une version antérieure (« annuler »)."""
        self._production(production_id)
        _entier(version, "version")
        if version_attendue is not None:
            _entier(version_attendue, "version_attendue")
        if message is not None:
            message = _message(message)

        def revenir() -> dict[str, Any]:
            courante = (self._version(production_id) if version_attendue is None
                        else self._attendre(production_id, version_attendue))
            cible = self._version(production_id, version)
            if cible["digest"] == courante["digest"]:
                raise InvalidRequest(f"le montage est déjà identique à la version {version}")
            return self._deposer(production_id, cible["document"], message or f"Revenir à la version {version}",
                                 [f"Retour à la version {version}."])

        return self._une_fois(cle, ["revenir_a", production_id, version, version_attendue, message], revenir)

    @_erreurs_claires
    def lister_versions(self, production_id: str) -> list[dict[str, Any]]:
        self._production(production_id)
        notes = {c["edit_version_id"]: c["anchor"]
                 for c in self.bus.state.find("ReviewComment", production_id=production_id)
                 if (c.get("anchor") or {}).get("type") == "version"}
        approuvees: dict[str, bool] = {}
        for decision in self.bus.state.find("Approval", production_id=production_id):
            approuvees[decision["edit_version_id"]] = decision["decision"] == "approved"
        return [{"version": v["version"], "edit_version_id": v["id"],
                 "message": notes.get(v["id"], {}).get("message"), "resume": notes.get(v["id"], {}).get("resume", []),
                 "cree_par": v["created_by"], "cree_le": v["created_at"],
                 "duree_ms": v["document"]["duration_ms"], "approuvee": approuvees.get(v["id"], False)}
                for v in self._versions(production_id)]

    @_erreurs_claires
    def lire_montage(self, production_id: str, version: Optional[int] = None) -> dict[str, Any]:
        """Plans, mots et sous-titres avec leurs identifiants."""
        production = self._production(production_id)
        entite = self._version(production_id, version)
        if entite["document"].get("sans_parole"):
            video = next(p for p in entite["document"]["tracks"] if p["kind"] == "video")["clips"]
            montage, zones = {
                "sans_parole": True, "parole": "non transcrite, choix de l'appelant",
                "pour_les_mots": SORTIE_SANS_PAROLE,
                "duree_ms": entite["document"]["duration_ms"], "phrases": [], "mots": [],
                "plans": [{k: c[k] for k in ("id", "source_id", "start_ms", "in_ms", "out_ms")} for c in video],
                "sous_titres": []}, []
            datation = []
        else:
            montage, zones = self._relire(production_id, entite["document"],
                                          self._mots(production_id, entite["document"]))
            del montage["dates"]
            datation = self._datation(production_id, entite["document"])
        voix_off = entite["document"].get("voix_off")
        if voix_off:
            montage["voix_off"] = {**{k: voix_off[k] for k in ("debut_ms", "duree_ms", "volume_origine_db")},
                                   "fichier": f"{self.workspace_id}/voix/{voix_off['fichier']}",
                                   "attribution": synthese.ATTRIBUTION}
            if "sous_titres" in voix_off:
                montage["voix_off"]["sous_titres"] = [
                    {"in_ms": voix_off["debut_ms"] + c["in_ms"], "out_ms": voix_off["debut_ms"] + c["out_ms"],
                     "texte": c["text"]} for c in voix_off["sous_titres"]]
        return {"production_id": production_id, "version": entite["version"], "etape": production["stage"],
                "datation": datation, **montage,
                "avertissements": self._avertissements(production_id, entite["document"]),
                "parole_non_transcrite": parole.entendues(zones, montage["plans"])}

    @_erreurs_claires
    def previsualiser(self, production_id: str, version: Optional[int] = None) -> dict[str, Any]:
        """Rendu au format de la production (le moteur n'a pas de qualité réduite)."""
        production = self._production(production_id)
        return self._mesure(self._rendre(production_id, version, production["target_ratio"]))

    @_erreurs_claires
    def exporter(self, production_id: str, ratio: str, *, version: Optional[int] = None,
                 mesures: bool = True) -> dict[str, Any]:
        """``mesures`` : faux si l'appelant ne lit pas les mesures du fichier."""
        self._production(production_id)
        rendu = self._rendre(production_id, version, ratio)
        return self._mesure(rendu) if mesures else rendu

    def _mesure(self, rendu: dict[str, Any]) -> dict[str, Any]:
        """``rendu`` avec les mesures de son fichier, refaites à chaque fois (rien n'est gardé)."""
        return {**rendu, "mesures": self.mesure(Path(rendu["chemin"]))}

    @_erreurs_claires
    def export_termine(self, production_id: str, ratio: str, *, version: Optional[int] = None) -> dict[str, Any]:
        """Un export déjà rendu, prêt à sortir de l'atelier (dépôt Postmill). Ne rend rien.

        Même preuve que pour le réutiliser : une tâche ``render`` réussie porte son empreinte.
        Une version refusée ne sort pas, ni un export dont une publication est refusée. Si
        l'espace exige l'approbation, elle doit porter sur cet export (comme ``verifier_publication``).
        """
        production = self._production(production_id)
        self._exiger("publication.enqueue", production_id=production_id)
        if ratio not in RATIOS:
            raise InvalidRequest(f"ratio {ratio!r} inconnu (attendus : {', '.join(RATIOS)})")
        entite = self._version(production_id, version)
        decisions = self.bus.state.find("Approval", edit_version_id=entite["id"])
        if decisions and decisions[-1]["decision"] != "approved":
            raise InvalidRequest(f"version {entite['version']} refusée ou à corriger : rien n'est déposé")
        fichier = self._dossier(production_id) / "rendus" / f"v{entite['version']}-{ratio.replace(':', 'x')}.mp4"
        if fichier.is_file():
            empreinte = _sha256(fichier)
            if any((r["sha256"], r.get("edit_version_id"), r.get("ratio")) == (empreinte, entite["id"], ratio)
                   for r in self._rendus(production_id)):
                self._verifier_accord(decisions, empreinte)
                resultat = {"chemin": str(fichier), "version": entite["version"], "ratio": ratio,
                            "sha256": empreinte, "titre": production["title"]}
                if entite["document"].get("voix_off"):
                    resultat["attribution"] = synthese.ATTRIBUTION
                return resultat
        raise InvalidRequest(f"aucun export terminé pour la version {entite['version']} en {ratio} : "
                             "utiliser exporter")

    def _verifier_accord(self, decisions: Sequence[Mapping[str, Any]], sha256: str) -> None:
        """Décisions des publications qui portent cet export ; un refus n'est levé que sur le même contenu."""
        refus, accord = set(), False
        for decision in decisions:
            visee = decision.get("publication_id")
            publication = self.bus.state.get("Publication", visee) if visee else None
            if publication is None or publication.get("export_sha256") != sha256:
                continue
            contenu = empreinte_publication(publication)
            if decision["decision"] != "approved":
                refus.add(contenu)
            elif decision.get("content_digest") == contenu:
                refus.discard(contenu)
                accord = True
        if refus:
            raise InvalidRequest("publication de cet export refusée ou à corriger : rien n'est déposé")
        if not accord and approbation_obligatoire(self.bus.state, self.workspace_id):
            raise InvalidRequest("approbation obligatoire : une publication de cet export doit être approuvée "
                                 "avant le dépôt")

    def _rendus(self, production_id: str) -> Iterator[Mapping[str, Any]]:
        """Fichiers produits par les tâches ``render`` réussies de la production."""
        for tache in self.bus.state.find("Task", production_id=production_id, state="succeeded"):
            if tache["kind"] == "render":
                yield from tache.get("output_refs") or []

    def _effacer_restes(self) -> None:
        """Sous le verrou lourd : ces fichiers viennent d'un processus arrêté."""
        for reste in self.racine.glob("travail-*"):
            shutil.rmtree(reste, ignore_errors=True)
        for motif in ("ws_*/prod_*/rendus/.tmp-*", "ws_*/prod_*/transcriptions/.tmp-*",
                      "ws_*/prod_*/originaux/.tmp-*.postmill.*", "ws_*/voix/.tmp-*"):
            for reste in self.racine.glob(motif):
                reste.unlink(missing_ok=True)
        for reste in self.racine.glob("ws_*/prod_*/originaux/.tmp-*.depot.*"):  # hors du verrou lourd
            try:
                with reste.open("rb") as flux:
                    fcntl.flock(flux, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # Vide : peut-être une copie ouverte qui n'a pas encore son verrou. Elle ne pèse rien.
                    if os.fstat(flux.fileno()).st_size:
                        reste.unlink(missing_ok=True)
            except OSError:  # copie en cours, ou déjà enregistrée
                pass

    def _solder_interrompus(self) -> None:
        """Sous le verrou lourd, aucun rendu n'est en cours : ce qui reste vient d'un processus tué."""
        self._effacer_restes()
        for production in self.bus.state.find("Production", workspace_id=self.workspace_id):
            for tache in self.bus.state.find("Task", production_id=production["id"], state="pending"):
                if tache["kind"] == "render":
                    self._commande("task.complete", task_id=tache["id"], state="failed",
                                   error="rendu interrompu (processus arrêté)")

    def _rendre(self, production_id: str, version: Optional[int], ratio: str) -> dict[str, Any]:
        """Un seul rendu par (version, format), écrit d'un coup, puis réutilisé.

        Il n'est réutilisé que si une tâche ``render`` réussie porte son empreinte :
        c'est la preuve qu'exige la publication.
        """
        if ratio not in RATIOS:
            raise InvalidRequest(f"ratio {ratio!r} inconnu (attendus : {', '.join(RATIOS)})")
        entite = self._version(production_id, version)
        nom = f"v{entite['version']}-{ratio.replace(':', 'x')}.mp4"
        sortie = self._dossier(production_id) / "rendus" / nom
        resultat = {"chemin": str(sortie), "version": entite["version"], "ratio": ratio}
        if entite["document"].get("voix_off"):
            resultat["attribution"] = synthese.ATTRIBUTION
        with self._verrou_lourd():
            if sortie.is_file():
                empreinte = _sha256(sortie)
                if any((r["sha256"], r.get("edit_version_id"), r.get("ratio")) == (empreinte, entite["id"], ratio)
                       for r in self._rendus(production_id)):
                    return {**resultat, "sha256": empreinte, "reutilise": True}
            self._exiger("task.enqueue", production_id=production_id, kind="render")
            self._solder_interrompus()
            document = entite["document"]
            assets = {a["id"]: a for a in self._assets(production_id)}
            medias = {s["id"]: self._original(production_id, assets[s["media_asset_id"]])
                      for s in document["sources"]}
            if voix_off := document.get("voix_off"):
                medias["voix_off"] = self._fichier_voix(voix_off)
            tache = self._commande("task.enqueue", production_id=production_id, kind="render")["task_id"]
            try:
                with self._provisoire(sortie.parent, ".mp4") as copie, \
                        tempfile.TemporaryDirectory(dir=self.racine, prefix="travail-") as travail:
                    self.moteur.rendre(document, medias, ratio, copie, Path(travail))
                    if not copie.is_file() or not copie.stat().st_size:
                        raise InvalidRequest("le moteur n'a produit aucun fichier")
                    # Le moteur a lu les originaux : rien ne doit les avoir changés entre-temps.
                    for source in document["sources"]:
                        self._original(production_id, assets[source["media_asset_id"]])
                    if voix_off:
                        self._fichier_voix(voix_off)
                    self._acces()  # délégation révoquée pendant le rendu : rien n'est gardé
                    os.chmod(copie, 0o600)
                    empreinte = _sha256(copie)
                    os.replace(copie, sortie)
            except BaseException as erreur:
                self._commande("task.complete", task_id=tache, state="failed", error=str(erreur)[:500])
                raise
            self._commande("task.complete", task_id=tache, output_refs=[{
                **self._cle_objet("exports", production_id, nom), "sha256": empreinte,
                "edit_version_id": entite["id"], "ratio": ratio}])
        return {**resultat, "sha256": empreinte, "reutilise": False}

    @_erreurs_claires
    def creer_voix_off(self, texte: str, *, voix: str = synthese.VOIX[0], vitesse: float = 1.0) -> dict[str, Any]:
        """Un fichier WAV sous ``<workspace>/voix/``, réutilisé pour la même demande."""
        self._acces()
        self._exiger("media.register")  # même droit qu'ajouter un son à l'espace
        if not isinstance(texte, str) or not texte.strip():
            raise InvalidRequest("texte : obligatoire")
        if len(texte) > synthese.TEXTE_MAX:
            raise InvalidRequest(f"texte trop long : {synthese.TEXTE_MAX} caractères au plus")
        if voix not in synthese.VOIX:
            raise InvalidRequest(f"voix inconnue (attendues : {', '.join(synthese.VOIX)})")
        if type(vitesse) not in (int, float) or not synthese.VITESSE_MIN <= vitesse <= synthese.VITESSE_MAX:
            raise InvalidRequest(f"vitesse : de {synthese.VITESSE_MIN} à {synthese.VITESSE_MAX}")
        try:
            fichiers = synthese.modeles()
        except synthese.VoixIndisponible as erreur:
            raise ContentFactoryError(str(erreur)) from None
        nom = digest([texte, voix, float(vitesse), synthese.FICHIERS]).split(":")[-1] + ".wav"
        sortie = self.racine / self.workspace_id / "voix" / nom
        with self._verrou_lourd():
            # L'attente du verrou peut être longue : droits relus, même si le fichier existe.
            self._acces()
            self._exiger("media.register")
            if not sortie.is_file():
                with self._provisoire(sortie.parent, ".wav") as copie:
                    creer_prive(copie)
                    if echec := synthese.synthetiser(texte, voix, float(vitesse), copie, fichiers):
                        raise ErreurMoteur(echec)
                    # Délégation révoquée ou droit retiré pendant la synthèse : rien n'est gardé.
                    self._acces()
                    self._exiger("media.register")
                    os.replace(copie, sortie)
            # Le texte écrit : celui des sous-titres de la voix.
            ecrit = sortie.with_suffix(".txt")
            if not ecrit.is_file():
                with self._provisoire(sortie.parent, ".txt") as copie:
                    creer_prive(copie)
                    copie.write_text(texte, "utf-8")
                    os.replace(copie, ecrit)
        return {"chemin": str(sortie), "duree_ms": _duree_son_ms(sortie), "sha256": _sha256(sortie),
                "attribution": synthese.ATTRIBUTION}

    def _fichier_voix(self, voix_off: Mapping[str, Any]) -> Path:
        """Fichier de la voix posée, après contrôle de son empreinte."""
        chemin = self.racine / self.workspace_id / "voix" / voix_off["fichier"]
        if not chemin.is_file() or _sha256(chemin) != voix_off["sha256"]:
            raise IntegrityError("voix off absente ou modifiée")
        return chemin

    def _sous_titres_voix(self, wav: Path, duree_ms: int) -> tuple[list[dict[str, Any]], int]:
        """Texte écrit de la voix ``wav``, daté par transcription ; et le nombre de mots répartis.

        La transcription est gardée à côté de la voix : un rejeu donne les mêmes dates.
        """
        ecrit, dates_gardees = wav.with_suffix(".txt"), wav.with_suffix(".mots.json")
        if not ecrit.is_file():
            raise InvalidRequest("texte de cette voix absent : rappeler creer_voix_off avec le même texte, "
                                 "puis reposer la voix")
        ecrits = sous_titres_voix.mots_ecrits(ecrit.read_text("utf-8"))
        if any(map(sous_titres_voix.caractere_refuse, ecrits)):
            raise InvalidRequest("le texte de la voix contient un caractère invisible (marque de direction ou "
                                 "de contrôle) : le retirer, rappeler creer_voix_off, puis reposer la voix")
        with self._verrou_lourd():
            self._acces()
            if not dates_gardees.is_file():
                with tempfile.TemporaryDirectory(dir=self.racine, prefix="travail-") as travail:
                    mots = self.moteur.transcrire(wav, Path(travail), source_id="voix")
                if not mots or not ecrits:
                    raise ContentFactoryError("aucune parole reconnue dans la voix off : sous-titres impossibles")
                sous_titres_voix.dater(ecrits, mots, duree_ms)  # une reconnaissance trop faible n'est pas gardée
                with self._provisoire(wav.parent, ".json") as copie:
                    creer_prive(copie)
                    copie.write_text(json.dumps([{k: m[k] for k in ("texte", "debut_ms", "fin_ms")}
                                                 for m in mots], ensure_ascii=False), "utf-8")
                    os.replace(copie, dates_gardees)
        dates, repartis = sous_titres_voix.dater(ecrits, json.loads(dates_gardees.read_text("utf-8")), duree_ms)
        return sous_titres_voix.sous_titres(ecrits, dates, duree_ms), repartis

    @_erreurs_claires
    def poser_voix_off(self, production_id: str, fichier: str, version_attendue: int, *, debut_ms: int = 0,
                       volume_origine_db: float = VOLUME_SOUS_LA_VOIX_DB, message: Optional[str] = None,
                       sous_titres: bool = False, cle: Optional[str] = None) -> dict[str, Any]:
        """Nouvelle version : la voix off ``fichier`` commence à ``debut_ms`` du montage.

        Le montage porte une seule voix off : la poser à nouveau la remplace. ``volume_origine_db`` :
        gain du son du montage pendant la voix. ``sous_titres`` : graver le texte écrit de la voix.
        """
        self._production(production_id)
        self._exiger("edit.version.commit", production_id=production_id)
        _entier(version_attendue, "version_attendue")
        if _entier(debut_ms, "debut_ms") < 0:
            raise InvalidRequest("debut_ms : 0 ou plus")
        if type(volume_origine_db) not in (int, float) or not GAIN_MIN_DB <= volume_origine_db <= 0:
            raise InvalidRequest(f"volume_origine_db : de {GAIN_MIN_DB} à 0")
        if type(sous_titres) is not bool:
            raise InvalidRequest("sous_titres : true ou false")
        trouve = _VOIX.fullmatch(fichier) if isinstance(fichier, str) else None
        # Même message pour une voix absente et pour celle d'un autre espace.
        if not trouve or trouve[1] not in (None, self.workspace_id):
            raise InvalidRequest("voix off inconnue : utiliser creer_voix_off")
        chemin = self.racine / self.workspace_id / "voix" / trouve[2]
        if not chemin.is_file():
            raise InvalidRequest("voix off inconnue : utiliser creer_voix_off")
        voix_off = {"fichier": trouve[2], "sha256": _sha256(chemin), "debut_ms": debut_ms,
                    "duree_ms": _duree_son_ms(chemin), "volume_origine_db": float(volume_origine_db)}
        message = _message(f"Voix off posée à {debut_ms} ms" if message is None else message)
        repartis = 0
        if sous_titres:
            voix_off["sous_titres"], repartis = self._sous_titres_voix(chemin, voix_off["duree_ms"])

        def poser() -> dict[str, Any]:
            courante = self._attendre(production_id, version_attendue)
            document = {**courante["document"], "voix_off": voix_off}
            if debut_ms >= document["duration_ms"]:
                raise InvalidRequest(f"debut_ms après la fin du montage ({document['duration_ms']} ms)")
            assert_valid_edit_document(document)
            resume = [f"Voix off posée à {debut_ms} ms ({voix_off['duree_ms']} ms), son du montage à "
                      f"{volume_origine_db:g} dB pendant la voix.", *_alerte_voix(document)]
            rendu = {**self._deposer(production_id, document, message, resume),
                     "attribution": synthese.ATTRIBUTION}
            if sous_titres:
                rendu["sous_titres_voix"] = {"nombre": len(voix_off["sous_titres"]), "mots_repartis": repartis}
            return rendu

        if cle is not None:
            return self._une_fois(cle, ["poser_voix_off", production_id, voix_off, message, version_attendue], poser)
        # Relance après une réponse perdue : la même pose rend le même résultat, tant que sa version est
        # la courante. Le message n'en fait pas partie.
        demande = ["poser_voix_off", production_id, voix_off, version_attendue]
        cle = "voix_off:" + self._empreinte(demande)
        with self._groupe():
            fait = self._deja_fait(cle, demande)
            if fait is not None and fait["version"] != self._version(production_id)["version"]:
                self._attendre(production_id, version_attendue)  # conflit : le montage a changé depuis
            return self._une_fois(cle, demande, poser)

    @_erreurs_claires
    def demander_approbation(self, production_id: str, *, cle: Optional[str] = None) -> dict[str, Any]:
        """Passe la version courante en revue humaine."""
        self._production(production_id)

        def demander() -> dict[str, Any]:
            courante = self._version(production_id)
            self._commande("production.transition", production_id=production_id, to_stage="review")
            return {"production_id": production_id, "version": courante["version"], "etape": "review"}

        demande = ["demander_approbation", production_id]
        return self._une_fois(cle, demande, demander)

    @_erreurs_claires
    def approuver(self, production_id: str, version: int, *, publication_id: Optional[str] = None,
                  motif: Optional[str] = None, cle: Optional[str] = None) -> dict[str, Any]:
        """Décision humaine sur la version que la personne a vue (la courante).

        Avec ``publication_id``, elle couvre aussi le contenu exact de cette publication
        (exigé quand le workspace impose l'approbation).
        """
        self._production(production_id)
        if publication_id is not None and self._publication(publication_id)["production_id"] != production_id:
            raise InvalidRequest("publication inconnue")
        self._exiger("approval.decide", production_id=production_id)
        _entier(version, "version")

        def approuver() -> dict[str, Any]:
            courante = self._attendre(production_id, version)
            etape = self.bus.state.get("Production", production_id)["stage"]
            # Déjà approuvée : un nouvel accord ne sert qu'à une publication, ou après un refus.
            decisions = self.bus.state.find("Approval", edit_version_id=courante["id"])
            refusee = bool(decisions) and decisions[-1]["decision"] != "approved"
            if etape != "review" and not (etape == "approved" and (publication_id or refusee)):
                raise InvalidRequest(f"production {etape!r} : l'approbation suit une demande d'approbation")
            decision = {"production_id": production_id, "edit_version_id": courante["id"], "decision": "approved"}
            if motif:
                decision["reason"] = motif
            if publication_id:
                decision["publication_id"] = publication_id
            approbation = self._commande("approval.decide", **decision)["approval_id"]
            if etape == "review":
                self._commande("production.transition", production_id=production_id, to_stage="approved")
            return {"production_id": production_id, "version": version, "approval_id": approbation,
                    "etape": "approved"}

        return self._une_fois(cle, ["approuver", production_id, version, publication_id, motif], approuver)

    @_erreurs_claires
    def publications_en_attente(self, production_id: str) -> list[dict[str, Any]]:
        """Publications de la version courante sans accord sur leur contenu exact, refusées comprises.

        ``refus`` : la dernière décision sur ce contenu si elle n'est pas un accord, sinon ``None``.
        """
        self._production(production_id)
        versions = self._versions(production_id)
        if not versions:
            return []
        courante = versions[-1]
        dernieres = {(d.get("publication_id"), d.get("content_digest")): d
                     for d in self.bus.state.find("Approval", edit_version_id=courante["id"])}
        ratios = {r["sha256"]: r["ratio"] for r in self._rendus(production_id)
                  if r.get("edit_version_id") == courante["id"]}
        attente = []
        for publication in self.bus.state.find("Publication", production_id=production_id):
            empreinte = empreinte_publication(publication)
            decision = dernieres.get((publication["id"], empreinte))
            if (publication["edit_version_id"] == courante["id"] and publication["state"] in ("draft", "failed")
                    and (decision is None or decision["decision"] != "approved")):
                attente.append({"publication_id": publication["id"], "version": courante["version"],
                                "ratio": ratios.get(publication.get("export_sha256")),
                                "integration": publication["target"], "texte": publication.get("caption"),
                                "date": publication.get("date"), "mode": publication.get("mode") or "draft",
                                "sha256": publication.get("export_sha256"), "empreinte": empreinte,
                                "refus": decision and {"id": decision["id"], "motif": decision.get("reason")}})
        return attente

    @_erreurs_claires
    def video_publication(self, production_id: str, publication_id: str) -> Path:
        """Le fichier dont le SHA-256 est lié à la publication, ou un refus."""
        self._production(production_id)
        publication = self._publication(publication_id)
        if publication["production_id"] != production_id:
            raise InvalidRequest("publication inconnue")
        try:
            chemin = self._export_de(publication)
        except IntegrityError:
            chemin = None
        if chemin is None or not chemin.is_file() or _sha256(chemin) != publication["export_sha256"]:
            raise ConflictError("la vidéo liée à cette publication a changé ou a disparu : "
                                "préparer à nouveau la publication")
        return chemin

    @_erreurs_claires
    def decider_publication(self, production_id: str, publication_id: str, empreinte: str, *, accord: bool,
                            motif: Optional[str] = None, refus_vu: Optional[str] = None) -> None:
        """Accord ou refus humain sur le contenu affiché (``empreinte``), jamais sur un autre.

        ``refus_vu`` : le refus affiché. Un accord ne lève pas un refus que la personne n'a pas vu.
        """
        self._production(production_id)
        if self._publication(publication_id)["production_id"] != production_id:
            raise InvalidRequest("publication inconnue")
        self._exiger("approval.decide", production_id=production_id)
        with self._groupe():
            affichee = next((p for p in self.publications_en_attente(production_id)
                             if p["publication_id"] == publication_id), None)
            refus = affichee and affichee["refus"]
            if (affichee is None or affichee["empreinte"] != empreinte or (refus and refus["id"]) != refus_vu
                    or (refus and not accord)):
                raise ConflictError("cette publication a changé ou n'attend plus d'accord : recharger la page")
            if not accord:
                self._commande("approval.decide", production_id=production_id, publication_id=publication_id,
                               edit_version_id=self._version(production_id)["id"], decision="rejected",
                               reason=motif)
                return
            self.video_publication(production_id, publication_id)
            if self.bus.state.get("Production", production_id)["stage"] == "edit":
                self._commande("production.transition", production_id=production_id, to_stage="review")
            self.approuver(production_id, affichee["version"], publication_id=publication_id)

    # -- Publication -----------------------------------------------------------

    def _publication(self, publication_id: str) -> dict[str, Any]:
        publication = None
        if isinstance(publication_id, str) and _PUBLICATION.fullmatch(publication_id):
            publication = self.bus.state.get("Publication", publication_id)
        try:
            self._production(publication["production_id"] if publication else "")
        except InvalidRequest:
            raise InvalidRequest("publication inconnue") from None
        return publication

    def _alerte_attribution(self, publication: Mapping[str, Any]) -> dict[str, str]:
        """Brouillon sans l'attribution exigée par sa voix off (préparé avant). Son texte n'est pas modifié."""
        document = self.bus.state.get("EditVersion", publication["edit_version_id"])["document"]
        texte = " ".join((publication.get("caption") or "").split())
        if not document.get("voix_off") or any(" ".join(f.split()) in texte
                                               for f in (synthese.ATTRIBUTION, synthese.ATTRIBUTION_COURTE)):
            return {}
        return {"avertissement": "ce texte ne porte pas l'attribution obligatoire de la voix off : préparer une "
                                 "nouvelle publication avant de l'envoyer"}

    @_erreurs_claires
    def preparer_publication(self, production_id: str, version: int, integration: str | Mapping[str, Any],
                             texte: str, date: Optional[str] = None, mode: str = "draft", *,
                             ratio: Optional[str] = None, cle: Optional[str] = None) -> dict[str, Any]:
        """Exporte la version courante et prépare sa publication (rien n'est envoyé).

        ``integration`` : identifiant Postiz, ou ``{"integration_id", "network", "settings"}``.
        """
        production = self._production(production_id)
        cible = {"integration_id": integration} if isinstance(integration, str) else dict(integration)
        if not isinstance(cible.get("integration_id"), str) or not cible["integration_id"]:
            raise InvalidRequest("integration_id obligatoire")
        ratio = ratio or production["target_ratio"]
        demande = ["preparer_publication", production_id, version, cible, texte, date, mode, ratio]
        fait = self._deja_fait(cle, demande)
        if fait is not None:
            alerte = self._alerte_attribution(self._publication(fait["publication_id"]))
            return {**fait, **alerte}
        self._exiger("publication.enqueue", production_id=production_id)
        _entier(version, "version")
        if not isinstance(texte, str):
            raise InvalidRequest("texte attendu")
        if mode not in MODES or (mode == "schedule" and not date):
            raise InvalidRequest(f"mode attendu : {', '.join(MODES)} (schedule exige une date)")
        document = self._version(production_id, version)["document"]
        legende, attribution = texte, None
        if document.get("voix_off"):
            legende, attribution = _avec_attribution(texte, _reseau(cible.get("network")))
        verifier_texte(legende)
        export = self._rendre(production_id, self._attendre(production_id, version)["version"], ratio)

        def preparer() -> dict[str, Any]:
            champs = {"production_id": production_id, "target": cible, "caption": legende, "mode": mode,
                      "edit_version_id": self._attendre(production_id, version)["id"],
                      "export_sha256": export["sha256"]}
            if date:
                champs["date"] = date
            identifiant = self._commande("publication.enqueue", **champs)["publication_id"]
            resultat = {"publication_id": identifiant, "version": version, "export_sha256": export["sha256"],
                        "etat": "draft"}
            if attribution:
                resultat.update(attribution=attribution, texte=legende)
                if _reseau(cible.get("network")) not in LIMITES_TEXTE:
                    resultat["limite_non_verifiee"] = "réseau sans limite connue : longueur du texte non contrôlée"
            return resultat

        return self._une_fois(cle, demande, preparer)

    @_erreurs_claires
    def publier(self, publication_id: str, *, cle: Optional[str] = None) -> dict[str, Any]:
        """Met en file ; l'envoi est fait par :meth:`livrer_publications`."""
        production_id = self._publication(publication_id)["production_id"]

        def publier() -> dict[str, Any]:
            resultat = self._commande("publication.publish", production_id=production_id,
                                      publication_id=publication_id)
            return {"publication_id": publication_id, "etat": resultat["state"],
                    "sans_approbation": resultat["sans_approbation"]}

        return self._une_fois(cle, ["publier", publication_id], publier)

    @_erreurs_claires
    def etat_publication(self, publication_id: str) -> dict[str, Any]:
        publication = self._publication(publication_id)
        version = self.bus.state.get("EditVersion", publication["edit_version_id"])["version"]
        return {"publication_id": publication_id, "production_id": publication["production_id"],
                "version": version, "etat": publication["state"], "mode": publication.get("mode") or "draft",
                "date": publication.get("date"), "texte": publication.get("caption"),
                "integration": publication["target"], "erreur": publication.get("error"),
                "sans_approbation": publication.get("sans_approbation"),
                "external_post_id": publication.get("external_post_id"), **self._alerte_attribution(publication)}

    def _export_de(self, publication: Mapping[str, Any]) -> Path:
        production_id = publication["production_id"]
        for rendu in self._rendus(production_id):
            nom = rendu["key"].rsplit("/", 1)[-1]
            if (rendu["sha256"] == publication.get("export_sha256") and _RENDU.fullmatch(nom)
                    and rendu.get("edit_version_id") == publication["edit_version_id"]):
                return self._dossier(production_id) / "rendus" / nom
        raise IntegrityError("export introuvable pour cette publication")

    @_erreurs_claires
    def livrer_publications(self, client_pour: Callable[[str], Any] = client_depuis_env) -> list[dict[str, Any]]:
        """Envoie à Postiz les publications en file du workspace. Jamais un outil d'agent.

        Sans ``POSTIZ_URL`` et ``POSTIZ_API_KEY_<workspace>``, elles restent ``queued`` avec
        l'erreur « en attente de configuration Postiz ».
        """
        if isinstance(self.principal, AgentPrincipal):
            raise PermissionDenied("la livraison n'est pas ouverte à un agent")
        self._acces()
        livreur = Livreur(self.bus, self._export_de, client_pour)
        miennes = {p["id"] for p in self.bus.state.find("Production", workspace_id=self.workspace_id)}
        resultats = []
        for publication in self.bus.state.all("Publication"):
            if publication["production_id"] in miennes and publication["state"] in ("queued", "sending", "uncertain"):
                try:
                    livreur.livrer(publication["id"])
                except Exception as erreur:  # une publication fautive n'arrête pas la file
                    resultats.append({**self.etat_publication(publication["id"]),
                                      "erreur": f"livraison impossible ({type(erreur).__name__})"})
                    continue
                resultats.append(self.etat_publication(publication["id"]))
        return resultats

    # -- Délégation ------------------------------------------------------------

    @_erreurs_claires
    def deleguer(self, agent: str, *, expire_le: str,
                 permissions: Sequence[str] = PERMISSIONS_AGENT) -> str:
        """Un humain délègue à ``agent`` une partie de ses droits jusqu'à ``expire_le`` (ISO 8601)."""
        role = self.bus.state.role_for(self.workspace_id, self.principal.subject)
        return self._commande("delegation.grant", agent=agent, expires_at=expire_le,
                              permissions=[p for p in permissions if role in COMMAND_SPECS[p].roles])["delegation_id"]

    @_erreurs_claires
    def revoquer(self, delegation_id: str) -> None:
        self._commande("delegation.revoke", delegation_id=delegation_id)
