"""Événements de workflow et webhooks sortants (PRD-212).

Deux besoins distincts, un seul support :

* **événement** : un changement d'état notable (étape de production, tâche,
  approbation, publication) publié dans un flux ordonné et consultable ;
* **webhook** : la même notification poussée vers une URL externe, signée en
  HMAC-SHA256, avec reprise sur échec.

Le journal d'audit reste la trace de sécurité ; l'événement est la trace de
coordination. Aucun binaire ne transite : les notifications ne portent que des
métadonnées et des références d'objets.
"""

import hashlib
import hmac
import ipaddress
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, MutableSet, Protocol, Sequence
from urllib.parse import urlsplit

from .canonical import canonical_json
from .errors import InvalidRequest

#: Types d'événements émis par la Content Factory.
EVENT_TYPES = (
    "production.created",
    "production.stage_changed",
    "asset.registered",
    "rendition.registered",
    "task.enqueued",
    "task.leased",
    "task.completed",
    "edit_version.committed",
    "review.comment_added",
    "approval.decided",
    "publication.enqueued",
    "publication.published",
)

#: En-tête de signature des webhooks : ``t=<horodatage>,v1=<hex>``.
SIGNATURE_HEADER = "X-Content-Factory-Signature"

#: Fenêtre d'acceptation d'une signature (secondes) : au-delà, rejeu refusé.
SIGNATURE_TOLERANCE = 300

#: Préfixes NAT64 (RFC 6052, RFC 8215) : ils traduisent vers n'importe quelle IPv4.
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))

#: Résolveur DNS : ``host -> adresses IP`` (injectable pour les tests).
Resolver = Callable[[str], Iterable[str]]


def system_resolver(host: str) -> list[str]:
    """Résout un nom d'hôte en adresses IP (IPv4 et IPv6)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError, ValueError) as exc:
        raise InvalidRequest("hôte de webhook non résolu ou invalide") from exc
    return sorted({str(info[4][0]) for info in infos})


def validate_webhook_url(url: str, *, resolver: Resolver = system_resolver) -> str:
    """Refuse toute URL de webhook qui permettrait une SSRF.

    ``https`` seul, sans identifiants dans l'URL ; l'hôte (littéral ou résolu)
    ne doit donner que des adresses publiques : loopback, privées,
    link-local (dont 169.254.169.254), multicast, réservées et non spécifiées
    sont refusées. La validation est rejouée à chaque livraison (rebinding DNS).
    """
    if not isinstance(url, str):
        raise InvalidRequest("URL de webhook invalide")
    try:
        morceaux = urlsplit(url)
        port = morceaux.port
    except ValueError as exc:
        raise InvalidRequest("URL de webhook invalide") from exc
    if morceaux.scheme != "https":
        raise InvalidRequest("URL de webhook : https:// obligatoire")
    if morceaux.username or morceaux.password:
        raise InvalidRequest("URL de webhook : identifiants dans l'URL refusés")
    hote = morceaux.hostname
    if not hote:
        raise InvalidRequest("URL de webhook : hôte manquant")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidRequest("URL de webhook : port invalide")
    try:
        adresses = [str(ipaddress.ip_address(hote))]
    except ValueError:
        if hote.rstrip(".").lower() in ("localhost",) or hote.rstrip(".").lower().endswith(".localhost"):
            raise InvalidRequest("URL de webhook : hôte local refusé") from None
        try:
            adresses = list(resolver(hote))
        except InvalidRequest:
            raise
        except Exception as exc:  # résolveur injecté : jamais d'erreur brute
            raise InvalidRequest("hôte de webhook non résolu ou invalide") from exc
    if not adresses:
        raise InvalidRequest(f"hôte de webhook non résolu : {hote}")
    for adresse in adresses:
        try:
            ip = ipaddress.ip_address(adresse)
        except ValueError as exc:
            raise InvalidRequest("URL de webhook : adresse résolue invalide") from exc
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if isinstance(ip, ipaddress.IPv6Address) and any(ip in reseau for reseau in _NAT64):
            raise InvalidRequest(f"URL de webhook : préfixe NAT64 refusé ({ip})")
        if not ip.is_global or ip.is_multicast:
            raise InvalidRequest(f"URL de webhook : adresse non publique refusée ({ip})")
    return url


@dataclass(frozen=True)
class Event:
    """Événement de workflow : type, payload et horodatage."""

    id: str
    type: str
    workspace_id: str
    at: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Forme sérialisée (JSON, ordre stable)."""
        return {"id": self.id, "type": self.type, "workspace_id": self.workspace_id,
                "at": self.at, "payload": dict(self.payload)}

    def canonical(self) -> str:
        """Forme canonique : elle est signée telle quelle."""
        return canonical_json(self.as_dict())


@dataclass(frozen=True)
class Webhook:
    """Point de terminaison d'un webhook."""

    id: str
    url: str
    workspace_id: str
    events: Sequence[str] = ()
    #: Secret HMAC : jamais affiché (repr) ni sérialisé.
    secret: bytes = field(default=b"", repr=False)
    active: bool = True

    def matches(self, type_evenement: str) -> bool:
        """Le webhook est-il intéressé par ce type d'événement ?"""
        if not self.active:
            return False
        return not self.events or type_evenement in self.events


class EventBus:
    """Bus d'événements : conserve l'historique et notifie les webhooks."""

    def __init__(self, *, deliverer: "Deliverer | None" = None, clock=time.time,
                 resolver: Resolver = system_resolver) -> None:
        self._events: list[Event] = []
        self._webhooks: dict[str, Webhook] = {}
        self._deliverer = deliverer
        self._clock = clock
        self._resolver = resolver

    # -- Abonnements -------------------------------------------------------

    def subscribe(self, webhook: Webhook) -> None:
        """Enregistre (ou remplace) un point de terminaison de webhook.

        Refuse une URL non https ou visant une adresse non publique (SSRF) et
        un secret de moins de 32 octets.
        """
        validate_webhook_url(webhook.url, resolver=self._resolver)
        if not isinstance(webhook.secret, bytes) or len(webhook.secret) < 32:
            raise InvalidRequest("secret de webhook : 32 octets au moins")
        if isinstance(webhook.events, str) or any(t not in EVENT_TYPES for t in webhook.events):
            raise InvalidRequest("webhook : liste de types d'événements connus attendue")
        existant = self._webhooks.get(webhook.id)
        if existant is not None and existant.workspace_id != webhook.workspace_id:
            raise InvalidRequest(f"webhook {webhook.id} : appartient à un autre workspace")
        self._webhooks[webhook.id] = webhook

    def unsubscribe(self, webhook_id: str) -> bool:
        """Retire un webhook ; renvoie ``True`` s'il existait."""
        return self._webhooks.pop(webhook_id, None) is not None

    def webhooks(self, workspace_id: str | None = None) -> list[Webhook]:
        """Liste des webhooks (d'un workspace ou de tous)."""
        return [w for w in self._webhooks.values()
                if workspace_id is None or w.workspace_id == workspace_id]

    # -- Publication --------------------------------------------------------

    def publish(self, type_evenement: str, *, workspace_id: str, payload: Mapping[str, Any],
                event_id: str, at: str) -> Event:
        """Enregistre un événement et le pousse vers les webhooks concernés."""
        if type_evenement not in EVENT_TYPES:
            raise ValueError(f"type d'événement inconnu : {type_evenement!r}")
        evenement = Event(id=event_id, type=type_evenement, workspace_id=workspace_id,
                          at=at, payload=dict(payload))
        self._events.append(evenement)
        for webhook in self.webhooks(workspace_id):
            if webhook.matches(type_evenement) and self._deliverer is not None:
                self._deliverer.deliver(webhook, evenement)
        return evenement

    # -- Lecture ------------------------------------------------------------

    def events(self, workspace_id: str | None = None, *, type_evenement: str | None = None,
               since: str | None = None) -> list[Event]:
        """Historique des événements, filtré par workspace, type et horodatage."""
        return [e for e in self._events
                if (workspace_id is None or e.workspace_id == workspace_id)
                and (type_evenement is None or e.type == type_evenement)
                and (since is None or e.at > since)]

    def get(self, event_id: str) -> Event | None:
        """Un événement par son identifiant."""
        return next((e for e in self._events if e.id == event_id), None)


class Deliverer(Protocol):
    """Livraison d'un événement vers un webhook."""

    def deliver(self, webhook: Webhook, evenement: Event) -> bool: ...


def _mac(secret: bytes, timestamp: int, body: str) -> str:
    return hmac.new(secret, f"{timestamp}.{body}".encode("utf-8"), hashlib.sha256).hexdigest()


def sign(secret: bytes, body: str, *, timestamp: int | None = None) -> str:
    """Signe un corps de webhook horodaté : ``t=<unix>,v1=<hex>``.

    La signature couvre ``<t>.<corps>`` : un corps capturé ne peut pas être
    rejoué hors de la fenêtre :data:`SIGNATURE_TOLERANCE`.
    """
    if not isinstance(secret, bytes) or not secret:
        raise InvalidRequest("secret de webhook vide : signature refusée")
    t = int(time.time()) if timestamp is None else int(timestamp)
    return f"t={t},v1={_mac(secret, t, body)}"


def verify(secret: bytes, body: str, signature: str, *, now: float | None = None,
           tolerance: int = SIGNATURE_TOLERANCE,
           seen: MutableSet[str] | None = None) -> bool:
    """Vérifie une signature de webhook (côté récepteur).

    Refuse : secret vide, en-tête mal formé, horodatage hors fenêtre,
    signature fausse, et (si ``seen`` est fourni) signature déjà reçue.
    """
    if not isinstance(secret, bytes) or not secret or not isinstance(signature, str):
        return False
    champs: dict[str, str] = {}
    for morceau in signature.split(","):
        cle, _, valeur = morceau.strip().partition("=")
        champs[cle] = valeur
    try:
        t = int(champs.get("t", ""))
    except ValueError:
        return False
    recue = champs.get("v1", "")
    maintenant = time.time() if now is None else now
    if abs(maintenant - t) > tolerance:
        return False
    try:
        attendue = _mac(secret, t, body)
    except UnicodeEncodeError:
        return False
    if not hmac.compare_digest(attendue.encode("ascii"), recue.encode("utf-8", "surrogatepass")):
        return False
    if seen is not None:
        if signature in seen:
            return False
        seen.add(signature)
    return True


@dataclass
class Delivery:
    """Résultat d'une livraison : succès, corps de réponse et erreur."""

    webhook_id: str
    event_id: str
    ok: bool
    status: int | None = None
    error: str | None = None
    attempts: int = 1


class RecordingDeliverer:
    """Livreur de test : enregistre les webhooks au lieu de les appeler."""

    def __init__(self) -> None:
        self.deliveries: list[tuple[Webhook, Event, bytes, str]] = []

    def deliver(self, webhook: Webhook, evenement: Event) -> bool:
        body = evenement.canonical().encode("utf-8")
        self.deliveries.append((webhook, evenement, body, sign(webhook.secret, body.decode("utf-8"))))
        return True


class HttpDeliverer:
    """Livreur HTTP : poste le corps canonique signé, avec reprise.

    Le client HTTP est injecté : le pod n'embarque pas de dépendance réseau
    et les tests n'ouvrent aucune connexion.
    """

    def __init__(self, *, post: Callable[[str, bytes, Mapping[str, str]], tuple[int, str]],
                 max_attempts: int = 3, backoff: float = 0.5,
                 resolver: Resolver = system_resolver, clock=time.time) -> None:
        # ``post`` ne doit suivre aucune redirection (un 3xx est un échec) et
        # doit se connecter à une adresse validée : la revalidation à chaque
        # livraison réduit la fenêtre de rebinding DNS sans la fermer.
        self._post = post
        self._resolver = resolver
        self._clock = clock
        self._max_attempts = max(1, int(max_attempts))
        self._backoff = backoff
        self.deliveries: list[Delivery] = []

    def deliver(self, webhook: Webhook, evenement: Event) -> bool:
        body = evenement.canonical().encode("utf-8")
        try:
            # Revalidée à chaque livraison : le DNS a pu changer (rebinding).
            validate_webhook_url(webhook.url, resolver=self._resolver)
            signature = sign(webhook.secret, body.decode("utf-8"), timestamp=int(self._clock()))
        except Exception as exc:  # une URL invalide n'arrête pas les autres webhooks
            erreur = str(exc) if isinstance(exc, InvalidRequest) else "URL de webhook invalide"
            self.deliveries.append(Delivery(webhook.id, evenement.id, False, None, erreur, 0))
            return False
        headers = {"Content-Type": "application/json", SIGNATURE_HEADER: signature,
                   "X-Content-Factory-Event": evenement.type,
                   "X-Content-Factory-Event-Id": evenement.id}
        erreur = None
        for tentative in range(1, self._max_attempts + 1):
            try:
                status, texte = self._post(webhook.url, body, headers)
            except Exception as exc:  # erreur réseau : on retente
                erreur = str(exc)
                status = None
            else:
                if 200 <= status < 300:
                    self.deliveries.append(Delivery(webhook.id, evenement.id, True, status,
                                                    None, tentative))
                    return True
                erreur = f"HTTP {status} : {texte[:200]}"
                if status < 500:
                    # 3xx (redirection non suivie) et 4xx : échec définitif.
                    self.deliveries.append(Delivery(webhook.id, evenement.id, False, status,
                                                    erreur, tentative))
                    return False
            if tentative < self._max_attempts:
                time.sleep(self._backoff * tentative)
        self.deliveries.append(Delivery(webhook.id, evenement.id, False, status, erreur,
                                        self._max_attempts))
        return False


def verify_body(secret: bytes, body: bytes, signature: str, **options: Any) -> bool:
    """Vérifie la signature d'un corps reçu (octets)."""
    try:
        texte = body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return verify(secret, texte, signature, **options)
