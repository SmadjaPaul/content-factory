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
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from .canonical import canonical_json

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

#: En-tête de signature des webhooks.
SIGNATURE_HEADER = "X-Content-Factory-Signature"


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
    secret: bytes = b""
    active: bool = True

    def matches(self, type_evenement: str) -> bool:
        """Le webhook est-il intéressé par ce type d'événement ?"""
        if not self.active:
            return False
        return not self.events or type_evenement in self.events


class EventBus:
    """Bus d'événements : conserve l'historique et notifie les webhooks."""

    def __init__(self, *, deliverer: "Deliverer | None" = None, clock=time.time) -> None:
        self._events: list[Event] = []
        self._webhooks: dict[str, Webhook] = {}
        self._deliverer = deliverer
        self._clock = clock

    # -- Abonnements -------------------------------------------------------

    def subscribe(self, webhook: Webhook) -> None:
        """Enregistre (ou remplace) un point de terminaison de webhook."""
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


def sign(secret: bytes, body: str) -> str:
    """Signe un corps de webhook : ``sha256=<hex>``."""
    return "sha256=" + hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(secret: bytes, body: str, signature: str) -> bool:
    """Vérifie la signature d'un corps de webhook."""
    if not secret:
        return False
    return hmac.compare_digest(sign(secret, body), signature or "")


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
        self.deliveries.append((webhook, evenement, body, sign(webhook.secret, body.decode())))
        return True


class HttpDeliverer:
    """Livreur HTTP : poste le corps canonique signé, avec reprise.

    Le client HTTP est injecté : le pod n'embarque pas de dépendance réseau
    et les tests n'ouvrent aucune connexion.
    """

    def __init__(self, *, post: Callable[[str, bytes, Mapping[str, str]], tuple[int, str]],
                 max_attempts: int = 3, backoff: float = 0.5) -> None:
        self._post = post
        self._max_attempts = max(1, int(max_attempts))
        self._backoff = backoff
        self.deliveries: list[Delivery] = []

    def deliver(self, webhook: Webhook, evenement: Event) -> bool:
        body = evenement.canonical().encode("utf-8")
        signature = sign(webhook.secret, body.decode("utf-8"))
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
            if tentative < self._max_attempts:
                time.sleep(self._backoff * tentative)
        self.deliveries.append(Delivery(webhook.id, evenement.id, False, status, erreur,
                                        self._max_attempts))
        return False


def verify_body(secret: bytes, body: bytes, signature: str) -> bool:
    """Vérifie la signature d'un corps reçu (octets)."""
    return verify(secret, body.decode("utf-8"), signature)
