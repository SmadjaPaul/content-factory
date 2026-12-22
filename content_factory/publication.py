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
import unicodedata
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
REPONSE_MAX = 1_000_000
#: Au-delà, un envoi « sending » est tenu pour interrompu (réseau : 60 s par opération).
DELAI_BLOCAGE = timedelta(minutes=15)
#: Écart d'horloge toléré entre cette machine et l'instance Postiz.
DERIVE = timedelta(seconds=5)
#: État attendu chez Postiz (documentation « List Posts ») pour adopter un post.
ETATS_POSTIZ = {"draft": ("DRAFT",), "schedule": ("QUEUE", "PUBLISHED"), "now": ("PUBLISHED",)}


# --- Règles ----------------------------------------------------------------


def approbation_obligatoire(state: Store, workspace_id: str) -> bool:
    """Réglage ``approbation_publication`` du workspace (``facultative`` par défaut)."""
    workspace = state.get("Workspace", workspace_id) or {}
    return workspace.get("approbation_publication") == "obligatoire"


def empreinte_publication(publication: Mapping[str, Any]) -> str:
    """Contenu exact couvert par une approbation."""
    champs = ("edit_version_id", "export_sha256", "target", "caption", "date", "mode")
    return digest({champ: publication.get(champ) for champ in champs})


def _cle_refus(publication: Mapping[str, Any]) -> tuple:
    """Ce qu'un refus vise : version, export, compte et texte, sans date ni mode."""
    texte = unicodedata.normalize("NFKC", texte_compare(publication.get("caption") or "")).casefold()
    return (publication["edit_version_id"], publication.get("export_sha256"),
            publication["target"].get("integration_id"), " ".join(texte.split()))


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
    empreinte, approuve, refusee = empreinte_publication(publication), False, False
    for decision in decisions:
        visee = decision.get("publication_id")
        if decision["decision"] != "approved":
            approuve = False
            # Le refus suit le contenu : une copie avec un autre mode ou une autre date reste refusée.
            refuse = state.get("Publication", visee) if visee else None
            refusee = refusee or visee == publication["id"] or (
                refuse is not None and _cle_refus(refuse) == _cle_refus(publication))
        elif decision.get("content_digest") == empreinte:
            # L'approbation, elle, ne couvre que le contenu exact, date et mode compris.
            refusee = False
            approuve = approuve or visee == publication["id"]
    if refusee:
        raise InvalidEntity(f"aucune approbation « approved » depuis le refus de la publication {publication['id']}")
    if not approuve and approbation_obligatoire(state, workspace_id):
        raise InvalidEntity(f"aucune approbation « approved » en vigueur pour le contenu exact de la publication "
                            f"{publication['id']} (version, export, cible, texte, date, mode)")
    _verifier_export(state, publication)
    return not approuve


def _verifier_export(state: Store, publication: Mapping[str, Any]) -> None:
    """L'export doit sortir d'une tâche ``render`` réussie, enregistrée pour cette version.

    Une ``Rendition`` dérive d'un média source et ne porte pas de version : elle
    ne peut pas servir de preuve.
    """
    sha, version_id = publication.get("export_sha256"), publication["edit_version_id"]
    # ``Store.find`` ne filtre pas sur un champ nommé « kind ».
    taches = [t for t in state.find("Task", production_id=publication["production_id"], state="succeeded")
              if t.get("kind") == "render"]
    if not sha or not any(ref.get("sha256") == sha and ref.get("edit_version_id") == version_id
                          for tache in taches for ref in tache.get("output_refs") or []):
        raise InvalidEntity(f"export inconnu : aucun rendu enregistré pour la version {version_id} avec ce SHA-256")


def verifier_envoi(state: Store, workspace_id: str, publication: Mapping[str, Any], maintenant: float) -> None:
    """Règles revues à chaque envoi : état de la production, réglage, délégation."""
    stage = (state.get("Production", publication["production_id"]) or {}).get("stage")
    if stage == "failed":
        raise InvalidEntity("production en échec : envoi annulé")
    obligatoire = approbation_obligatoire(state, workspace_id)
    if obligatoire and stage not in ("approved", "published"):
        raise InvalidEntity("approbation obligatoire : production approuvée exigée")
    verifier_publication(state, workspace_id, publication)
    identifiant = publication.get("delegation_id")
    if not identifiant:
        return
    delegation = state.get("Delegation", identifiant)
    if (obligatoire or delegation is None or delegation["workspace_id"] != workspace_id
            or delegation.get("revoked_at") or _instant(delegation["expires_at"]).timestamp() <= maintenant
            or "publication.publish" not in delegation["permissions"]
            or state.role_for(workspace_id, delegation["delegator"]) not in ("owner", "publisher")):
        raise InvalidEntity("la délégation de l'agent ne permet plus cet envoi")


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
            return reponse.status, reponse.read(REPONSE_MAX + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, b""


class PostizClient:
    """Appels documentés de l'API publique. ``base`` finit par ``/public/v1``.

    ``hote_http`` : un seul hôte interne nommé accepté en http, en plus de 127.0.0.1.
    """

    def __init__(self, base: str, cle: str, *, hote_http: str = "",
                 transport: Transport = _transport_urllib, delai: float = 60.0) -> None:
        refus = InvalidEntity("URL Postiz refusée : hôte et port simples, sans identifiants ni paramètres")
        if not base.isascii() or not base.isprintable() or any(c in base for c in " \\?#"):
            raise refus
        try:
            url = urllib.parse.urlsplit(base)
            port = url.port
        except ValueError:
            raise refus from None
        if port == 0 or not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?", url.netloc):
            raise refus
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
        if len(reponse) > REPONSE_MAX:
            raise PostizError("réponse Postiz trop grosse", statut=statut)
        try:
            return json.loads(reponse)
        except (ValueError, RecursionError):
            raise PostizError("réponse Postiz illisible", statut=statut) from None

    def integrations(self) -> list[dict[str, Any]]:
        reponse = self._appel("GET", "/integrations")
        if not isinstance(reponse, list) or not all(isinstance(i, dict) for i in reponse):
            raise PostizError("liste d'intégrations inattendue")
        return reponse

    def televerser(self, nom: str, contenu: bytes, type_mime: str) -> dict[str, str]:
        borne = uuid.uuid4().hex
        entete = (f'--{borne}\r\nContent-Disposition: form-data; name="file"; filename="{nom}"\r\n'
                  f"Content-Type: {type_mime}\r\n\r\n")
        media = self._appel("POST", "/upload", entete.encode() + contenu + f"\r\n--{borne}--\r\n".encode(),
                            f"multipart/form-data; boundary={borne}")
        if not isinstance(media, dict) or not all(isinstance(media.get(c), str) and media[c] for c in ("id", "path")):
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
            post_id = reponse[0]["postId"]
        except (KeyError, IndexError, TypeError):
            post_id = None
        if not isinstance(post_id, str) or not post_id:
            raise PostizError("réponse de création inattendue")
        return post_id

    def lister_posts(self, debut: str, fin: str) -> list[dict[str, Any]]:
        requete = urllib.parse.urlencode({"startDate": debut, "endDate": fin})
        reponse = self._appel("GET", f"/posts?{requete}")
        if (not isinstance(reponse, dict) or not isinstance(reponse.get("posts"), list)
                or not all(isinstance(post, dict) for post in reponse["posts"])):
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


def _cree_le(post: Mapping[str, Any]) -> datetime:
    """Instant de création : ``createdAt`` s'il est là, sinon celui que porte l'identifiant.

    ``GET /posts`` ne renvoie pas de date de création. À la version v2.30.1,
    l'identifiant est un ``cuid()`` Prisma : « c », puis l'heure en base 36.
    """
    if post.get("createdAt"):
        return _instant(post["createdAt"])
    identifiant = post["id"]
    if not re.fullmatch(r"c[0-9a-z]{24}", identifiant):
        raise ValueError("date de création inconnue")
    return datetime.fromtimestamp(int(identifiant[1:9], 36) / 1000, timezone.utc)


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
        self.state, self.audit, self.horloge = bus.state, bus.audit, bus.clock
        self.export_pour, self.client_pour = export_pour, client_pour

    def _maintenant(self) -> datetime:
        return datetime.fromtimestamp(self.horloge(), timezone.utc)

    def livrer(self, publication_id: str) -> dict[str, Any]:
        """Envoie une publication en file, ou rapproche un envoi interrompu.

        Ne renvoie jamais une demande de création dont le sort est inconnu.
        """
        publication = self.state.get("Publication", publication_id)
        if publication is None:
            raise InvalidEntity(f"publication inconnue: {publication_id!r}")
        if publication["state"] not in ("queued", "sending", "uncertain"):
            return publication
        workspace_id = self.state.get("Production", publication["production_id"])["workspace_id"]
        try:
            client = self.client_pour(workspace_id)
        except Exception as exc:  # configuration d'un workspace : ne concerne que lui
            message = str(exc) if isinstance(exc, ContentFactoryError) else "configuration Postiz invalide"
            etat = "failed" if publication["state"] == "queued" else publication["state"]
            return self._noter(workspace_id, publication, etat, error=message)
        if publication["state"] != "queued":
            return self._rapprocher(client, workspace_id, publication) if client else publication
        with _exclusif(self.state):
            publication = self.state.get("Publication", publication_id)
            if publication["state"] != "queued":
                return publication
            if client is None:
                return self._noter(workspace_id, publication, "queued", error="en attente de configuration Postiz")
            publication = self._noter(workspace_id, publication, "sending", error=None,
                                      sent_at=iso_utc(self._maintenant()))
        try:
            mode, date, texte, contenu, suffixe = self._controler(workspace_id, publication)
            media = client.televerser(f"export{suffixe}", contenu, TYPES_MIME[suffixe])
            # Dernière lecture avant la création : ce qui a changé pendant le téléversement compte.
            actuelle = self.state.get("Publication", publication_id)
            if (actuelle["state"], actuelle.get("sent_at")) != ("sending", publication["sent_at"]):
                return actuelle
            verifier_envoi(self.state, workspace_id, actuelle, self.horloge())
        except PostizError as exc:
            return self._echec(workspace_id, publication, exc)
        except Exception as exc:  # avant la création : rien n'est parti
            message = str(exc) if isinstance(exc, ContentFactoryError) else f"envoi impossible ({type(exc).__name__})"
            return self._noter(workspace_id, publication, "failed", error=message)
        cible = publication["target"]
        reseau = {"__type": cible["network"]} if cible.get("network") else {}
        try:
            post_id = client.creer_post(
                mode=mode, date=date, integration_id=cible["integration_id"], texte=texte, media=media,
                settings={**cible.get("settings", {}), **reseau})
        except Exception as exc:
            # 4xx ou connexion jamais établie : rien n'a été créé.
            if isinstance(exc, PostizError) and (
                    not exc.envoyee or (exc.statut is not None and 400 <= exc.statut < 500)):
                return self._echec(workspace_id, publication, exc)
            message = str(exc) if isinstance(exc, PostizError) else f"envoi interrompu ({type(exc).__name__})"
            publication = self._noter(workspace_id, publication, "uncertain", error=message)
            return self._rapprocher(client, workspace_id, publication)
        return self._envoyee(workspace_id, publication, post_id)

    def livrer_en_attente(self) -> list[dict[str, Any]]:
        """Chaque livraison est isolée : une publication fautive n'arrête pas la file."""
        resultats = []
        for publication in self.state.all("Publication"):
            if publication.get("state") not in ("queued", "sending", "uncertain"):
                continue
            try:
                resultats.append(self.livrer(publication["id"]))
            except Exception as exc:
                resultats.append(dict(publication, error=f"livraison impossible ({type(exc).__name__})"))
        return resultats

    def _controler(self, workspace_id: str, publication: Mapping[str, Any]) -> tuple[str, str, str, bytes, str]:
        verifier_envoi(self.state, workspace_id, publication, self.horloge())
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
        date = publication.get("date") or iso_utc(self._maintenant())
        return publication.get("mode") or "draft", date, texte, contenu, suffixe

    def _rapprocher(self, client: PostizClient, workspace_id: str,
                    publication: Mapping[str, Any]) -> dict[str, Any]:
        """Cherche chez Postiz le post d'un envoi sans réponse. Aucun nouvel envoi."""
        mode = publication.get("mode") or "draft"
        try:
            debut = _instant(publication["sent_at"])
            prevue = _instant(publication["date"]) if mode != "now" and publication.get("date") else None
            repere = prevue or debut
            posts = client.lister_posts(iso_utc(repere - timedelta(days=1)), iso_utc(repere + timedelta(days=1)))
            pris = {p.get("external_post_id") for p in self.state.all("Publication") if p["id"] != publication["id"]}
            trouves = [p for p in posts if p.get("id") not in pris
                       and self._correspond(p, publication, mode, debut, prevue)]
        except Exception:  # réponse illisible ou inattendue : on ne conclut pas
            trouves = []
        if len(trouves) == 1:
            return self._envoyee(workspace_id, publication, trouves[0]["id"])
        message = ("envoi incertain : vérifier dans Postiz. Aucun nouvel envoi sans un humain "
                   f"(publication.debloquer). Posts correspondants : {len(trouves)}")
        with _exclusif(self.state):
            actuelle = self.state.get("Publication", publication["id"])
            if actuelle["state"] == "sending":
                # Récent : un autre processus peut être en train d'envoyer, ne rien écraser.
                if self._maintenant() - _instant(actuelle["sent_at"]) < DELAI_BLOCAGE:
                    return dict(actuelle, error=message)
            elif actuelle["state"] != "uncertain":
                return actuelle
            return self._noter(workspace_id, actuelle, "uncertain", error=message)

    @staticmethod
    def _correspond(post: Mapping[str, Any], publication: Mapping[str, Any], mode: str,
                    debut: datetime, prevue: Optional[datetime]) -> bool:
        """Intégration, texte, état, date et création après le début de l'envoi."""
        try:
            date = _instant(post["publishDate"])
            if prevue:
                a_l_heure = abs(date - prevue) < timedelta(minutes=1)
            else:
                a_l_heure = -timedelta(minutes=1) - DERIVE <= date - debut <= DELAI_BLOCAGE
            return (a_l_heure
                    and post["integration"]["id"] == publication["target"]["integration_id"]
                    and post["state"] in ETATS_POSTIZ[mode]
                    and texte_compare(post["content"]) == texte_compare(publication.get("caption") or "")
                    and -DERIVE <= _cree_le(post) - debut <= DELAI_BLOCAGE)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            return False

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
