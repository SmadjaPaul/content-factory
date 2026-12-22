"""Publication par l'API publique de Postiz (PLT-873) : règles, client et livreur.

``publication.publish`` (``commands.py``) ne fait que mettre une publication en
file. Le :class:`Livreur` l'envoie ensuite, hors de l'agent. Les règles sont
revues à l'envoi. Détails et sources : ``docs/publication-postiz.md``.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from .canonical import digest
from .entities import Store, utcnow_iso
from .errors import ContentFactoryError, InvalidEntity

MODES = ("draft", "schedule", "now")
#: Types de fichier envoyés (liste blanche de la documentation « Upload File »).
TYPES_MIME = {".mp4": "video/mp4", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
#: État après un envoi confirmé, selon le mode. Pour ``now``, Postiz publie ensuite
#: de son côté : « published » ne prouve pas que le réseau a accepté.
ETAT_ENVOYE = {"draft": "sent_draft", "schedule": "scheduled", "now": "published"}
TENTATIVES_MAX = 5


# --- Règles ----------------------------------------------------------------


def approbation_obligatoire(state: Store, workspace_id: str) -> bool:
    """Réglage ``approbation_publication`` du workspace (``facultative`` par défaut)."""
    workspace = state.get("Workspace", workspace_id) or {}
    return workspace.get("approbation_publication") == "obligatoire"


def empreinte_publication(publication: Mapping[str, Any]) -> str:
    """Contenu exact couvert par une approbation."""
    champs = ("edit_version_id", "export_sha256", "target", "caption", "date", "mode")
    return digest({champ: publication.get(champ) for champ in champs})


def verifier_publication(state: Store, workspace_id: str, publication: Mapping[str, Any]) -> bool:
    """Refuse une publication interdite ; renvoie ``True`` si elle part sans approbation."""
    version_id = publication["edit_version_id"]
    sequences = state.find("EditSequence", production_id=publication["production_id"])
    if version_id not in {s.get("current_version_id") for s in sequences}:
        raise InvalidEntity(f"aucune approbation utilisable : la version {version_id} n'est plus la version courante")
    decisions = state.find("Approval", edit_version_id=version_id)
    if decisions and decisions[-1]["decision"] != "approved":
        raise InvalidEntity(f"aucune approbation « approved » en vigueur : version {version_id} rejetée "
                            f"ou à corriger ({decisions[-1]['decision']})")
    # Approbations du contenu exact, depuis le dernier refus de la version.
    empreinte, approuve = empreinte_publication(publication), False
    for decision in decisions:
        if decision["decision"] != "approved":
            approuve = False
        elif decision.get("publication_id") == publication["id"] and decision.get("content_digest") == empreinte:
            approuve = True
    if not approuve and approbation_obligatoire(state, workspace_id):
        raise InvalidEntity(f"aucune approbation « approved » en vigueur pour le contenu exact de la publication "
                            f"{publication['id']} (version, export, cible, texte, date, mode)")
    return not approuve


def verifier_texte(texte: str) -> None:
    """Postiz nettoie le HTML : un texte à balises serait modifié après approbation."""
    if re.search(r"<[A-Za-z/!]", texte):
        raise InvalidEntity("caption : une balise (« < » suivi d'une lettre) serait retirée par Postiz")


# --- Client Postiz -----------------------------------------------------------


class PostizError(ContentFactoryError):
    """Échec d'un appel. ``envoyee`` : la demande a-t-elle pu atteindre Postiz ?"""

    def __init__(self, message: str, *, statut: Optional[int] = None, envoyee: bool = True) -> None:
        super().__init__(message)
        self.statut, self.envoyee = statut, envoyee


#: ``(méthode, url, en-têtes, corps, délai) -> (statut HTTP, corps)``.
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes], float], tuple[int, bytes]]


class _SansRedirection(urllib.request.HTTPRedirectHandler):
    """La clé ne suit jamais une redirection."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _transport_urllib(methode: str, url: str, entetes: Mapping[str, str],
                      corps: Optional[bytes], delai: float) -> tuple[int, bytes]:
    # Ni proxy d'environnement, ni redirection.
    ouvreur = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SansRedirection)
    requete = urllib.request.Request(url, data=corps, headers=dict(entetes), method=methode)
    try:
        with ouvreur.open(requete, timeout=delai) as reponse:
            return reponse.status, reponse.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


class PostizClient:
    """Appels documentés de l'API publique. ``base`` finit par ``/public/v1``.

    ``hote_http`` : un seul hôte interne nommé accepté en http, en plus de 127.0.0.1.
    """

    def __init__(self, base: str, cle: str, *, hote_http: str = "",
                 transport: Transport = _transport_urllib, delai: float = 60.0) -> None:
        url = urllib.parse.urlsplit(base)
        if url.username or url.password or url.query or url.fragment or not url.hostname:
            raise InvalidEntity("URL Postiz refusée : ni identifiants, ni paramètres, hôte obligatoire")
        internes = {"127.0.0.1", hote_http.lower()} - {""}
        if not (url.scheme == "https" or (url.scheme == "http" and url.hostname in internes)):
            raise InvalidEntity("URL Postiz refusée : https obligatoire (http sur 127.0.0.1 ou POSTIZ_HTTP_HOST)")
        # http.client recopie une valeur d'en-tête invalide dans son erreur.
        if not cle or not cle.isascii() or not cle.isprintable():
            raise InvalidEntity("clé Postiz absente ou mal formée")
        self.base, self._cle, self._transport, self._delai = base.rstrip("/"), cle, transport, delai

    def _appel(self, methode: str, chemin: str, corps: Optional[bytes] = None, type_contenu: str = "") -> Any:
        entetes = {"Authorization": self._cle}
        if type_contenu:
            entetes["Content-Type"] = type_contenu
        try:
            statut, reponse = self._transport(methode, self.base + chemin, entetes, corps, self._delai)
        except Exception as exc:  # le message d'origine peut contenir la requête : il n'est pas repris
            raison = getattr(exc, "reason", exc)
            jamais_parti = (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)
            raise PostizError(f"Postiz injoignable ({type(raison).__name__})",
                              envoyee=not isinstance(raison, jamais_parti)) from None
        if not 200 <= statut < 300:
            raise PostizError(f"Postiz a répondu {statut}", statut=statut)
        try:
            return json.loads(reponse)
        except ValueError:
            raise PostizError("réponse Postiz illisible", statut=statut) from None

    def integrations(self) -> list[dict[str, Any]]:
        return self._appel("GET", "/integrations")

    def televerser(self, nom: str, contenu: bytes, type_mime: str) -> dict[str, str]:
        borne = uuid.uuid4().hex
        entete = (f'--{borne}\r\nContent-Disposition: form-data; name="file"; filename="{nom}"\r\n'
                  f"Content-Type: {type_mime}\r\n\r\n")
        media = self._appel("POST", "/upload", entete.encode() + contenu + f"\r\n--{borne}--\r\n".encode(),
                            f"multipart/form-data; boundary={borne}")
        if not isinstance(media, dict) or not media.get("id") or not media.get("path"):
            raise PostizError("réponse d'envoi de média inattendue")
        return {"id": media["id"], "path": media["path"]}

    def creer_post(self, *, mode: str, date: str, integration_id: str, texte: str,
                   media: Mapping[str, str], settings: Mapping[str, Any]) -> str:
        charge = {"type": mode, "date": date, "shortLink": False, "tags": [], "posts": [{
            "integration": {"id": integration_id},
            "value": [{"content": texte, "image": [dict(media)]}],
            "settings": dict(settings)}]}
        reponse = self._appel("POST", "/posts", json.dumps(charge).encode(), "application/json")
        try:
            return str(reponse[0]["postId"])
        except (KeyError, IndexError, TypeError):
            raise PostizError("réponse de création inattendue") from None

    def lister_posts(self, debut: str, fin: str) -> list[dict[str, Any]]:
        requete = urllib.parse.urlencode({"startDate": debut, "endDate": fin})
        reponse = self._appel("GET", f"/posts?{requete}")
        if not isinstance(reponse, dict) or not isinstance(reponse.get("posts"), list):
            raise PostizError("liste de posts inattendue")
        return reponse["posts"]

    def supprimer_post(self, post_id: str) -> None:
        """Supprime le post et tout son groupe (documentation « Delete Post »)."""
        self._appel("DELETE", f"/posts/{urllib.parse.quote(post_id, safe='')}")


def client_depuis_env(workspace_id: str, env: Mapping[str, str] = os.environ) -> Optional[PostizClient]:
    """``POSTIZ_URL`` et ``POSTIZ_API_KEY_<workspace_id>`` ; ``None`` si l'un manque.

    Pas de clé commune : une clé Postiz ouvre tous les comptes de son
    organisation, un workspace n'emprunte donc jamais celle d'un autre.
    """
    base, cle = env.get("POSTIZ_URL", ""), env.get(f"POSTIZ_API_KEY_{workspace_id}", "")
    return PostizClient(base, cle, hote_http=env.get("POSTIZ_HTTP_HOST", "")) if base and cle else None


def texte_compare(texte: str) -> str:
    """Texte brut d'un contenu renvoyé par Postiz (HTML nettoyé)."""
    sans_balises = re.sub(r"<[^>]*>", " ", texte or "")
    return " ".join(html.unescape(sans_balises).split())


def _instant(texte: str) -> datetime:
    instant = datetime.fromisoformat(texte.replace("Z", "+00:00"))
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def iso_utc(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- Livreur -----------------------------------------------------------------


_VERROU = threading.RLock()


def _exclusif(state: Store) -> Any:
    """Transaction SQLite (entre processus) si le magasin en a une, sinon verrou local."""
    base = getattr(state, "base", None)
    return base.transaction() if base is not None else _VERROU


class Livreur:
    """Envoie les publications en file. Ce n'est pas un outil d'agent.

    ``client_pour(workspace_id)`` renvoie un client ou ``None`` ;
    ``export_pour(publication)`` renvoie le fichier exporté.
    """

    def __init__(self, bus: Any, export_pour: Callable[[Mapping[str, Any]], Path],
                 client_pour: Callable[[str], Optional[PostizClient]] = client_depuis_env) -> None:
        self.state, self.audit = bus.state, bus.audit
        self.export_pour, self.client_pour = export_pour, client_pour

    def livrer(self, publication_id: str) -> dict[str, Any]:
        """Envoie une publication en file, ou rapproche un envoi interrompu.

        Ne renvoie jamais une demande de création dont le sort est inconnu.
        """
        publication = self.state.get("Publication", publication_id)
        if publication is None:
            raise InvalidEntity(f"publication inconnue: {publication_id!r}")
        workspace_id = self.state.get("Production", publication["production_id"])["workspace_id"]
        client = self.client_pour(workspace_id)
        if publication["state"] in ("sending", "uncertain"):
            return self._rapprocher(client, workspace_id, publication) if client else publication
        with _exclusif(self.state):
            publication = self.state.get("Publication", publication_id)
            if publication["state"] != "queued":
                return publication
            if client is None:
                return self._noter(workspace_id, publication, "queued", error="en attente de configuration Postiz")
            publication = self._noter(workspace_id, publication, "sending", error=None, sent_at=utcnow_iso())
        try:
            mode, date, texte, contenu, suffixe = self._controler(workspace_id, publication)
            media = client.televerser(f"export{suffixe}", contenu, TYPES_MIME[suffixe])
            # Dernière lecture avant la création : un refus tombé pendant le téléversement compte.
            verifier_publication(self.state, workspace_id, self.state.get("Publication", publication_id))
        except PostizError as exc:
            return self._echec(workspace_id, publication, exc)
        except (ContentFactoryError, OSError) as exc:
            message = str(exc) if isinstance(exc, ContentFactoryError) else "fichier exporté illisible"
            return self._noter(workspace_id, publication, "failed", error=message)
        cible = publication["target"]
        reseau = {"__type": cible["network"]} if cible.get("network") else {}
        try:
            post_id = client.creer_post(
                mode=mode, date=date, integration_id=cible["integration_id"], texte=texte, media=media,
                settings={**cible.get("settings", {}), **reseau})
        except PostizError as exc:
            # 4xx ou connexion jamais établie : rien n'a été créé.
            if not exc.envoyee or (exc.statut is not None and 400 <= exc.statut < 500):
                return self._echec(workspace_id, publication, exc)
            publication = self._noter(workspace_id, publication, "uncertain", error=str(exc))
            return self._rapprocher(client, workspace_id, publication)
        return self._envoyee(workspace_id, publication, post_id)

    def livrer_en_attente(self) -> list[dict[str, Any]]:
        attente = ("queued", "sending", "uncertain")
        return [self.livrer(p["id"]) for p in self.state.all("Publication") if p["state"] in attente]

    def _controler(self, workspace_id: str, publication: Mapping[str, Any]) -> tuple[str, str, str, bytes, str]:
        verifier_publication(self.state, workspace_id, publication)
        cible, texte = publication["target"], publication.get("caption") or ""
        verifier_texte(texte)
        if not isinstance(cible.get("integration_id"), str) or not isinstance(cible.get("settings", {}), Mapping):
            raise InvalidEntity("target.integration_id obligatoire (et settings : un objet)")
        fichier = Path(self.export_pour(publication))
        suffixe = fichier.suffix.lower()
        if suffixe not in TYPES_MIME:
            raise InvalidEntity(f"type de fichier non envoyé : {suffixe!r}")
        # Les octets contrôlés sont ceux qui partent.
        contenu = fichier.read_bytes()
        if hashlib.sha256(contenu).hexdigest() != publication.get("export_sha256"):
            raise InvalidEntity("le fichier exporté ne correspond pas à export_sha256")
        date = publication.get("date") or iso_utc(datetime.now(timezone.utc))
        return publication.get("mode") or "draft", date, texte, contenu, suffixe

    def _rapprocher(self, client: PostizClient, workspace_id: str,
                    publication: Mapping[str, Any]) -> dict[str, Any]:
        """Cherche chez Postiz le post d'un envoi sans réponse. Aucun nouvel envoi."""
        prevue = publication.get("date") if publication.get("mode") != "now" else None
        repere = _instant(prevue or publication["sent_at"])
        try:
            posts = client.lister_posts(iso_utc(repere - timedelta(days=1)), iso_utc(repere + timedelta(days=1)))
            pris = {p.get("external_post_id") for p in self.state.all("Publication") if p["id"] != publication["id"]}
            trouves = [
                p for p in posts
                if p.get("id") not in pris
                and (p.get("integration") or {}).get("id") == publication["target"].get("integration_id")
                and texte_compare(p.get("content", "")) == texte_compare(publication.get("caption") or "")
                and (not prevue or abs((_instant(p["publishDate"]) - repere).total_seconds()) < 60)]
        except (PostizError, KeyError, TypeError, ValueError):
            trouves = []
        if len(trouves) == 1:
            return self._envoyee(workspace_id, publication, str(trouves[0]["id"]))
        message = ("envoi incertain : vérifier dans Postiz. Aucun nouvel envoi sans un humain "
                   f"(publication.debloquer). Posts correspondants : {len(trouves)}")
        # Un envoi « sending » peut être en cours dans un autre processus : ne rien écraser.
        with _exclusif(self.state):
            actuelle = self.state.get("Publication", publication["id"])
            if actuelle["state"] != "uncertain":
                return dict(actuelle, error=message) if actuelle["state"] == "sending" else actuelle
            return self._noter(workspace_id, actuelle, "uncertain", error=message)

    def _echec(self, workspace_id: str, publication: Mapping[str, Any], exc: PostizError) -> dict[str, Any]:
        """Rien n'a été créé : 429, 5xx au téléversement et coupure repassent en file, en nombre borné."""
        tentatives = publication.get("attempts", 0) + 1
        temporaire = exc.statut is None or exc.statut == 429 or exc.statut >= 500
        etat = "queued" if temporaire and tentatives < TENTATIVES_MAX else "failed"
        return self._noter(workspace_id, publication, etat, error=str(exc), attempts=tentatives)

    def _envoyee(self, workspace_id: str, publication: Mapping[str, Any], post_id: str) -> dict[str, Any]:
        mode = publication.get("mode") or "draft"
        champs: dict[str, Any] = {"external_post_id": post_id, "error": None}
        if mode == "now":
            champs["published_at"] = utcnow_iso()
        envoyee = self._noter(workspace_id, publication, ETAT_ENVOYE[mode], **champs)
        if mode != "draft":  # un brouillon ne clôt pas la production
            production = self.state.get("Production", publication["production_id"])
            self.state.put("Production", dict(production, stage="published", updated_at=utcnow_iso()))
        return envoyee

    def _noter(self, workspace_id: str, publication: Mapping[str, Any], etat: str, **champs: Any) -> dict[str, Any]:
        nouvelle = dict(publication, state=etat, **champs)
        if nouvelle == publication:
            return nouvelle
        self.state.put("Publication", nouvelle)
        self.audit.append(
            workspace_id=workspace_id, production_id=publication["production_id"], actor="livreur-postiz",
            action="publication.livraison", subject={"kind": "publication", "id": publication["id"]},
            payload={"state": etat, "mode": publication.get("mode") or "draft", "error": nouvelle.get("error"),
                     "sans_approbation": publication.get("sans_approbation")})
        return nouvelle
