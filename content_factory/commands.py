"""API de commandes idempotentes pour Hermes (orchestrateur) et les workers.

Règle d'idempotence : une clé d'idempotence identifie **une seule** commande
dans un workspace. Rejouer la même clé avec le même payload renvoie le
résultat initial **sans rejouer l'effet** (pas de second audit) ; réutiliser
la clé avec un autre payload est un conflit explicite ; un rejet métier est
mémorisé, donc la réponse reste déterministe d'un rejeu à l'autre. Un refus
d'autorisation, lui, n'est pas mémorisé : les droits sont revus à chaque appel.

L'enveloppe est un dictionnaire validé par ``schemas/v1/command.schema.json``,
les entités des dictionnaires validés par ``entities.schema.json`` : le code
n'en duplique jamais la forme.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from .canonical import digest
from .edit import EDIT_DOCUMENT_SCHEMA_VERSION, assert_valid_edit_document
from .entities import AuditLog, Store, make_entity, new_id, utcnow_iso
from .errors import (
    ConflictError,
    ContentFactoryError,
    InvalidEntity,
    PermissionDenied,
    SchemaValidationError,
    UnknownCommandError,
)
from .identity import AgentPrincipal, HumanPrincipal, Principal
from .lifecycle import transition_production
from .publication import (
    DELAI_BLOCAGE,
    MODES,
    approbation_obligatoire,
    empreinte_publication,
    verifier_publication,
    verifier_texte,
)
from .schema import load_schema, validate_instance

Handler = Callable[["CommandBus", Mapping[str, Any], str], Mapping[str, Any]]


@dataclass(frozen=True)
class CommandSpec:
    """Contrat d'une commande : rôle autorisé et forme de la charge utile."""

    kind: str
    roles: frozenset[str]
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    #: Décision réservée à un humain : aucune délégation ne l'ouvre à un agent.
    human_only: bool = False


#: Catalogue des commandes : qui peut les émettre, et ce qu'elles exigent.
COMMAND_SPECS: dict[str, CommandSpec] = {
    spec.kind: spec
    for spec in (
        CommandSpec("production.create", frozenset({"owner", "editor"}), ("title", "target_ratio", "target_duration_ms"), ("spec",)),
        CommandSpec("production.transition", frozenset({"owner", "editor", "reviewer", "publisher"}), ("production_id", "to_stage")),
        CommandSpec("media.register", frozenset({"owner", "editor"}), ("provenance", "media", "object_ref")),
        CommandSpec("rendition.register", frozenset({"owner", "editor"}), ("media_asset_id", "kind", "object_ref", "sha256")),
        CommandSpec("task.enqueue", frozenset({"owner", "editor"}), ("production_id", "kind")),
        CommandSpec("task.lease", frozenset({"owner", "editor"}), ("task_id", "assignee")),
        CommandSpec("task.complete", frozenset({"owner", "editor"}), ("task_id",), ("state", "output_refs", "error")),
        CommandSpec("edit.version.commit", frozenset({"owner", "editor"}), ("production_id", "document"), ("edit_sequence_id",)),
        CommandSpec("review.comment.add", frozenset({"owner", "editor", "reviewer"}), ("production_id", "edit_version_id", "body"), ("anchor",)),
        CommandSpec("approval.decide", frozenset({"owner", "reviewer"}), ("production_id", "edit_version_id", "decision"), ("reason", "publication_id"), human_only=True),
        CommandSpec("publication.enqueue", frozenset({"owner", "publisher"}), ("production_id", "edit_version_id", "target"), ("caption", "export_sha256", "date", "mode")),
        # Ouverte à un agent délégué, sauf si le workspace impose l'approbation (_delegated_role).
        CommandSpec("publication.publish", frozenset({"owner", "publisher"}), ("production_id",), ("publication_id", "edit_version_id")),
        CommandSpec("publication.debloquer", frozenset({"owner", "publisher"}), ("production_id", "publication_id"), human_only=True),
        CommandSpec("workspace.settings", frozenset({"owner"}), ("approbation_publication",), human_only=True),
        CommandSpec("delegation.grant", frozenset({"owner", "editor", "reviewer", "publisher"}), ("agent", "permissions", "expires_at"), human_only=True),
        CommandSpec("delegation.revoke", frozenset({"owner", "editor", "reviewer", "publisher"}), ("delegation_id",), human_only=True),
    )
}

#: Rôles autorisés à émettre chaque commande (vue tabulaire, pour la doc).
COMMAND_PERMISSIONS = {kind: spec.roles for kind, spec in COMMAND_SPECS.items()}


@dataclass(frozen=True)
class CommandResult:
    """Résultat d'une commande : statut, charge utile et trace d'audit."""

    command_id: str
    kind: str
    status: str  # "ok" | "rejected"
    result: Mapping[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    replayed: bool = False
    audit_id: Optional[str] = None


def _request_digest(enveloppe: Mapping[str, Any]) -> str:
    """Empreinte de la demande : distingue deux appels à la même clé.

    L'acteur en fait partie : le résultat d'un membre n'est jamais rejoué
    pour un autre sujet, qui n'a peut-être aucun droit dans le workspace.
    """
    return digest({"kind": enveloppe["kind"], "actor": enveloppe["actor"], "payload": enveloppe["payload"],
                   "expected_version": enveloppe.get("expected_version")})


class CommandBus:
    """Bus de commandes idempotent, journalisé et contrôlé par rôle."""

    def __init__(self, *, state: Store, audit: AuditLog, clock: Callable[[], float] = time.time) -> None:
        self.state = state
        self.audit = audit
        #: Refus opposés à un principal étranger au workspace annoncé : gardés à
        #: part, pour qu'un tiers ne puisse rien écrire dans l'audit d'un workspace.
        self.denied = AuditLog()
        self.clock = clock
        self._handlers: dict[str, Handler] = {}
        self._idempotency: dict[tuple[str, str], tuple[str, CommandResult]] = {}
        _register_default_handlers(self)

    def register(self, kind: str, handler: Handler) -> None:
        """Branche un gestionnaire sur un nom de commande."""
        self._handlers[kind] = handler

    def execute(self, enveloppe: Mapping[str, Any], *, principal: Principal) -> CommandResult:
        """Exécute une commande, ou renvoie son résultat déjà mémorisé.

        ``principal`` est l'identité authentifiée (jeton résolu) : l'``actor``
        de l'enveloppe n'est qu'une déclaration, qui doit lui correspondre.
        Les droits sont vérifiés à chaque appel, rejeu compris, et un refus
        d'autorisation n'est pas mémorisé : il ne bloque pas la clé.
        """
        if not isinstance(principal, (HumanPrincipal, AgentPrincipal)):
            raise PermissionDenied("principal authentifié obligatoire")
        anomalies = validate_instance(enveloppe, load_schema("command.schema.json"))
        if anomalies:
            raise SchemaValidationError("enveloppe de commande non conforme:\n- " + "\n- ".join(anomalies))
        kind = enveloppe["kind"]
        handler = self._handlers.get(kind)
        if handler is None:
            raise UnknownCommandError(f"commande inconnue: {kind!r}")
        try:
            role = self._authorize(enveloppe, principal)
        except PermissionDenied as exc:
            return self._record(enveloppe, principal, {}, str(exc), in_scope=False)
        # Après l'autorisation seulement : une clé ne se lit ni ne se réserve sans droit.
        scope = (enveloppe["workspace_id"], enveloppe["idempotency_key"])
        deja_vu = self._idempotency.get(scope)
        if deja_vu is not None:
            if deja_vu[0] != _request_digest(enveloppe):
                raise ConflictError(f"clé d'idempotence {enveloppe['idempotency_key']!r} déjà utilisée avec un payload différent")
            return CommandResult(**{**deja_vu[1].__dict__, "replayed": True})
        in_scope = False
        try:
            _check_scope(self.state, enveloppe)
            in_scope = True
            payload = dict(handler(self, enveloppe, role))
            erreur = None
            if kind == "publication.publish" and isinstance(principal, AgentPrincipal):
                # Le livreur revérifiera cette délégation avant l'envoi.
                publication = self.state.get("Publication", payload["publication_id"])
                self.state.put("Publication", dict(publication, delegation_id=principal.delegation_id))
        except ContentFactoryError as exc:
            payload, erreur = {}, str(exc)
        resultat = self._record(enveloppe, principal, payload, erreur, in_scope=in_scope)
        self._idempotency[scope] = (_request_digest(enveloppe), resultat)
        return resultat

    # -- Interne ------------------------------------------------------------

    def _record(self, enveloppe: Mapping[str, Any], principal: Principal, payload: Mapping[str, Any],
                erreur: Optional[str], *, in_scope: bool) -> CommandResult:
        """Journalise la commande : qui, quoi, sur quelle ressource et quelle version."""
        status = "rejected" if erreur else "ok"
        sujet = _subject_of(payload, enveloppe)
        # Hors périmètre, la version trahirait l'existence d'une donnée étrangère.
        version = self.state.version_of(_entity_kind(sujet["kind"]), sujet["id"]) if in_scope else None
        trace: dict[str, Any] = {"status": status, "principal": principal.kind}
        if erreur:
            trace["error"] = erreur
        if isinstance(principal, AgentPrincipal):
            trace["delegation_id"] = principal.delegation_id or None
        if "sans_approbation" in payload:
            trace["sans_approbation"] = payload["sans_approbation"]
        journal = self.audit if self._belongs(enveloppe["workspace_id"], principal) else self.denied
        # Charge non validée : un identifiant non textuel ne doit pas faire échouer l'audit.
        production_id = enveloppe["payload"].get("production_id")
        evenement = journal.append(
            workspace_id=enveloppe["workspace_id"],
            production_id=production_id if isinstance(production_id, str) else None,
            actor=principal.subject, action=enveloppe["kind"], subject=sujet, version=version,
            payload=trace, correlation_id=enveloppe["id"], idempotency_key=enveloppe["idempotency_key"],
        )
        return CommandResult(command_id=enveloppe["id"], kind=enveloppe["kind"], status=status,
                             result=payload, error=erreur, audit_id=evenement["id"])

    def _belongs(self, workspace_id: str, principal: Principal) -> bool:
        """Le principal est-il rattaché au workspace (membre, ou agent délégué) ?"""
        if isinstance(principal, HumanPrincipal):
            return self.state.role_for(workspace_id, principal.subject) is not None
        return self._delegation(workspace_id, principal) is not None

    def _delegation(self, workspace_id: str, agent: AgentPrincipal) -> Optional[dict[str, Any]]:
        """Délégation portée par le jeton, si elle vise cet agent dans ce workspace."""
        delegation = self.state.get("Delegation", agent.delegation_id) if agent.delegation_id else None
        if delegation is None or (delegation["workspace_id"], delegation["agent"]) != (workspace_id, agent.subject):
            return None
        return delegation

    def _authorize(self, enveloppe: Mapping[str, Any], principal: Principal) -> str:
        """Rôle sous lequel la commande s'exécute, ou :class:`PermissionDenied`."""
        if enveloppe["actor"] != principal.subject:
            raise PermissionDenied("l'acteur déclaré n'est pas le principal authentifié")
        if isinstance(principal, HumanPrincipal):
            return self._role(enveloppe, principal.subject)
        return self._delegated_role(enveloppe, principal)

    def _delegated_role(self, enveloppe: Mapping[str, Any], agent: AgentPrincipal) -> str:
        """Rôle du délégant, si l'agent agit dans l'intersection de ses droits.

        Un rôle attribué directement à l'agent (``Membership``) ne compte pas :
        droits = délégation ∩ périmètre du jeton ∩ rôle **courant** du délégant.
        """
        kind = enveloppe["kind"]
        if COMMAND_SPECS[kind].human_only or (
                kind == "production.transition" and enveloppe["payload"].get("to_stage") in ("approved", "published")):
            raise PermissionDenied(f"{kind!r} est une décision humaine : refusée à un agent")
        delegation = self._delegation(enveloppe["workspace_id"], agent)
        # Même refus pour une délégation absente, d'un autre agent ou d'un autre workspace.
        if delegation is None:
            raise PermissionDenied("aucune délégation pour cet agent dans ce workspace")
        if delegation.get("revoked_at"):
            raise PermissionDenied(f"délégation {delegation['id']} révoquée")
        if _timestamp(delegation["expires_at"]) <= self.clock():
            raise PermissionDenied(f"délégation {delegation['id']} expirée")
        if kind not in delegation["permissions"]:
            raise PermissionDenied(f"{kind!r} hors de la délégation {delegation['id']}")
        if kind not in agent.scopes:
            raise PermissionDenied(f"{kind!r} hors du périmètre du jeton de l'agent")
        role = self._role(enveloppe, delegation["delegator"])
        # Après la délégation : sans elle, le refus ne révèle pas le réglage.
        if kind == "publication.publish" and approbation_obligatoire(self.state, enveloppe["workspace_id"]):
            raise PermissionDenied(f"{kind!r} est une décision humaine : refusée à un agent")
        return role

    def _role(self, enveloppe: Mapping[str, Any], sujet: str) -> str:
        """Rôle de l'humain ``sujet`` dans le workspace, et vérification des droits."""
        role = self.state.role_for(enveloppe["workspace_id"], sujet)
        if role is None:
            raise PermissionDenied(f"aucun rôle pour {sujet!r} dans le workspace {enveloppe['workspace_id']}")
        autorises = COMMAND_PERMISSIONS[enveloppe["kind"]]
        if role not in autorises:
            raise PermissionDenied(f"rôle {role!r} non autorisé pour {enveloppe['kind']!r} (rôles autorisés: {sorted(autorises)})")
        return role


def _timestamp(texte: str) -> float:
    """Horodatage ISO 8601 avec fuseau → secondes Unix."""
    try:
        instant = datetime.fromisoformat(texte)
    except (TypeError, ValueError) as exc:
        raise InvalidEntity(f"horodatage ISO 8601 invalide: {texte!r}") from exc
    if instant.tzinfo is None:
        raise InvalidEntity(f"horodatage sans fuseau: {texte!r}")
    return instant.timestamp()


#: Références acceptées dans une charge utile : champ → type d'entité.
REFERENCES: dict[str, str] = {
    "production_id": "Production", "media_asset_id": "MediaAsset", "task_id": "Task",
    "edit_sequence_id": "EditSequence", "edit_version_id": "EditVersion", "publication_id": "Publication",
    "delegation_id": "Delegation",
}


def _check_scope(state: Store, enveloppe: Mapping[str, Any]) -> None:
    """Refuse toute référence hors du workspace (ou de la production) de la commande.

    Le message est le même pour une entité inconnue et pour celle d'un autre
    workspace : un refus ne révèle pas l'existence d'une donnée étrangère.
    """
    payload = enveloppe["payload"]
    for champ, kind in REFERENCES.items():
        identifiant = payload.get(champ)
        if identifiant in (None, ""):
            continue  # champ obligatoire absent : refusé par le gestionnaire
        entite = state.get(kind, str(identifiant))
        parent = entite
        if entite is not None and "workspace_id" not in entite:
            parent = state.get("Production", str(entite["production_id"]))
        if parent is None or parent["workspace_id"] != enveloppe["workspace_id"]:
            raise InvalidEntity(f"{champ} inconnu dans ce workspace: {identifiant!r}")
        if payload.get("production_id") and entite.get("production_id", payload["production_id"]) != payload["production_id"]:
            raise InvalidEntity(f"{champ} {identifiant!r} n'appartient pas à la production {payload['production_id']!r}")


def _unknown(champ: str, valeur: Any) -> InvalidEntity:
    """Refus commun à une référence absente et à une référence étrangère."""
    return InvalidEntity(f"{champ} inconnu dans ce workspace: {valeur!r}")


def _object_name(champ: str, ref: Any) -> tuple[str, str]:
    """``(bucket, clé)`` d'une référence d'objet bien formée."""
    if not isinstance(ref, Mapping) or not all(isinstance(ref.get(c), str) and ref[c] for c in ("bucket", "key")):
        raise InvalidEntity(f"{champ}: bucket et key obligatoires")
    return ref["bucket"], ref["key"]


def _check_object_ref(champ: str, ref: Any, workspace_id: str) -> None:
    """La clé doit suivre ``<préfixe>/<workspace>/…`` (:func:`storage.object_key`).

    Le stockage n'est pas interrogé : le refus ne dit pas si l'objet existe.
    """
    bucket, cle = _object_name(champ, ref)
    segments = cle.split("/")
    if len(segments) < 3 or segments[1] != workspace_id or any(s in ("", ".", "..") for s in segments):
        raise _unknown(champ, f"{bucket}/{cle}")


def _check_document(state: Store, document: Mapping[str, Any], production: Mapping[str, Any]) -> None:
    """Références internes d'un document de montage : production, sources, overlays."""
    workspace_id = production["workspace_id"]
    if document["production_id"] != production["id"]:
        raise _unknown("document.production_id", document["production_id"])
    for source in document["sources"]:
        asset = state.get("MediaAsset", source["media_asset_id"])
        if asset is None or asset["workspace_id"] != workspace_id:
            raise _unknown("media_asset_id", source["media_asset_id"])
        # L'objet monté est celui de l'asset, ou l'une de ses dérivations.
        connus = {_object_name("object_ref", e["object_ref"])
                  for e in (asset, *state.find("Rendition", media_asset_id=asset["id"]))}
        objet = _object_name("object_ref", source["object_ref"])
        if objet not in connus:
            raise _unknown("object_ref", "/".join(objet))
    for piste in document["tracks"]:
        for element in piste.get("elements") or []:
            if element.get("object_ref"):
                _check_object_ref("object_ref", element["object_ref"], workspace_id)


#: Ressource visée par une commande refusée : la référence la plus précise.
_TARGETS = ("delegation_id", "publication_id", "task_id", "edit_version_id", "media_asset_id", "production_id")


def _subject_of(payload: Mapping[str, Any], enveloppe: Mapping[str, Any]) -> dict[str, Any]:
    """Ressource touchée (résultat) ou, pour un refus, ressource visée (demande)."""
    for cle, valeur in payload.items():
        if cle.endswith("_id") and isinstance(valeur, str):
            return {"kind": cle[:-3], "id": valeur}
    for cle in _TARGETS:
        valeur = enveloppe["payload"].get(cle)
        if valeur and isinstance(valeur, str):
            return {"kind": cle[:-3], "id": valeur}
    return {"kind": "Command", "id": enveloppe["id"]}


def _entity_kind(kind: str) -> str:
    """``media_asset`` → ``MediaAsset``."""
    return "".join(mot[:1].upper() + mot[1:] for mot in kind.split("_"))


# --- Gestionnaires par défaut ---------------------------------------------


def _now(enveloppe: Mapping[str, Any]) -> str:
    """Horodatage de création d'une entité."""
    return utcnow_iso()


def _create_handler(kind: str, cle: str, champs: Mapping[str, Any], fixes: Mapping[str, Any]) -> Handler:
    """Gestionnaire générique : dépose une nouvelle entité ``kind``.

    ``champs`` associe un champ d'entité à sa source : une clé du payload ou
    un appelable recevant l'enveloppe. ``fixes`` impose les valeurs de
    contrat (étape initiale, état). Le schéma versionné fait foi.
    """

    def handler(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
        payload = enveloppe["payload"]
        _require(COMMAND_SPECS[enveloppe["kind"]], payload)
        if "object_ref" in payload:
            _check_object_ref("object_ref", payload["object_ref"], enveloppe["workspace_id"])
        valeurs: dict[str, Any] = {}
        calcules: dict[Any, Any] = {}
        for cible, source in champs.items():
            if callable(source):
                if source not in calcules:
                    calcules[source] = source(enveloppe)
                valeurs[cible] = calcules[source]
            elif source in payload:
                valeurs[cible] = payload[source]
        valeurs.update(fixes)
        entite = make_entity(kind, id=new_id(kind), **valeurs)
        bus.state.put(kind, entite)
        return {cle: entite["id"]}

    return handler


#: Recettes des commandes « création » : entité déposée, clé du résultat,
#: champs (clé du payload ou appelable) et valeurs imposées par le contrat.
CREATIONS: dict[str, tuple] = {
    "production.create": ("Production", "production_id", {
        "workspace_id": lambda e: e["workspace_id"], "title": "title", "target_ratio": "target_ratio",
        "target_duration_ms": "target_duration_ms", "created_at": _now, "updated_at": _now,
        "spec": "spec"}, {"stage": "draft"}),
    "media.register": ("MediaAsset", "media_asset_id", {
        "workspace_id": lambda e: e["workspace_id"], "provenance": "provenance", "media": "media",
        "object_ref": "object_ref", "created_at": _now}, {}),
    "rendition.register": ("Rendition", "rendition_id", {
        "media_asset_id": "media_asset_id", "kind": "kind", "object_ref": "object_ref",
        "sha256": "sha256", "created_at": _now}, {}),
    "task.enqueue": ("Task", "task_id", {
        "production_id": "production_id", "kind": "kind", "created_at": _now,
        "updated_at": _now}, {"state": "pending"}),
    "review.comment.add": ("ReviewComment", "review_comment_id", {
        "production_id": "production_id", "edit_version_id": "edit_version_id",
        "author": lambda e: e["actor"], "body": "body", "anchor": "anchor",
        "created_at": _now}, {"state": "open"}),
}


def _register_default_handlers(bus: CommandBus) -> None:
    for kind, (entite, cle, champs, fixes) in CREATIONS.items():
        bus.register(kind, _create_handler(entite, cle, champs, fixes))
    bus.register("production.transition", _handle_production_transition)
    bus.register("task.lease", _handle_task_lease)
    bus.register("task.complete", _handle_task_complete)
    bus.register("edit.version.commit", _handle_edit_version_commit)
    bus.register("approval.decide", _handle_approval_decide)
    bus.register("publication.enqueue", _handle_publication_enqueue)
    bus.register("publication.publish", _handle_publication_publish)
    bus.register("publication.debloquer", _handle_publication_debloquer)
    bus.register("workspace.settings", _handle_workspace_settings)
    bus.register("delegation.grant", _handle_delegation_grant)
    bus.register("delegation.revoke", _handle_delegation_revoke)


def _require(spec: CommandSpec, payload: Mapping[str, Any]) -> None:
    """Vérifie les champs obligatoires et refuse les champs inattendus."""
    manquants = [champ for champ in spec.required if payload.get(champ) in (None, "")]
    if manquants:
        raise InvalidEntity(f"{spec.kind}: champs obligatoires manquants: {', '.join(manquants)}")
    attendus = set(spec.required) | set(spec.optional)
    inconnus = sorted(set(payload) - attendus)
    if inconnus:
        raise InvalidEntity(f"{spec.kind}: champ(s) inconnu(s) {inconnus}, attendus {sorted(attendus)}")


def _production(bus: CommandBus, production_id: str) -> dict[str, Any]:
    production = bus.state.get("Production", production_id)
    if production is None:
        raise InvalidEntity(f"production inconnue: {production_id!r}")
    return production


def _is_approved(state: Store, version_id: str) -> bool:
    """La **dernière** décision humaine sur cette version est-elle une approbation ?"""
    decisions = state.find("Approval", edit_version_id=version_id)
    return bool(decisions) and decisions[-1]["decision"] == "approved"


def _require_current_approval(state: Store, production: Mapping[str, Any]) -> None:
    """Exige l'approbation de la version courante de chaque séquence de la production."""
    versions = [s["current_version_id"] for s in state.find("EditSequence", production_id=production["id"])
                if s.get("current_version_id")]
    if not versions:
        raise InvalidEntity(f"production {production['id']} : aucune version de montage à approuver")
    for version_id in versions:
        if not _is_approved(state, version_id):
            raise InvalidEntity(f"aucune approbation « approved » en vigueur pour la version courante {version_id}")


def _handle_production_transition(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["production.transition"], payload)
    production = _production(bus, str(payload["production_id"]))
    moved = transition_production(production, str(payload["to_stage"]), role=role)
    if moved["stage"] in ("approved", "published"):
        _require_current_approval(bus.state, production)
    bus.state.put("Production", moved)
    return {"production_id": moved["id"], "stage": moved["stage"]}


def _handle_task_lease(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["task.lease"], payload)
    task = bus.state.get("Task", str(payload["task_id"]))
    if task is None:
        raise InvalidEntity(f"tâche inconnue: {payload['task_id']!r}")
    if task["state"] not in ("pending", "leased"):
        raise ConflictError(f"tâche {task['id']} nonailable depuis l'état {task['state']!r}")
    assignment = make_entity("Assignment", id=new_id("Assignment"), task_id=task["id"],
                              assignee=payload["assignee"], state="active", created_at=utcnow_iso())
    bus.state.put("Assignment", assignment)
    bus.state.put("Task", dict(task, state="leased", updated_at=utcnow_iso()))
    return {"assignment_id": assignment["id"], "task_id": task["id"]}


def _handle_task_complete(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["task.complete"], payload)
    task = bus.state.get("Task", str(payload["task_id"]))
    if task is None:
        raise InvalidEntity(f"tâche inconnue: {payload['task_id']!r}")
    etat = str(payload.get("state", "succeeded"))
    if etat not in ("succeeded", "failed", "cancelled"):
        raise InvalidEntity(f"état de tâche invalide: {etat!r}")
    if task["state"] not in ("pending", "leased"):
        raise ConflictError(f"tâche {task['id']} déjà terminée ({task['state']!r})")
    sorties = payload.get("output_refs") or []
    if not isinstance(sorties, list):
        raise InvalidEntity("output_refs: liste de références d'objets attendue")
    for ref in sorties:
        _check_object_ref("output_refs", ref, enveloppe["workspace_id"])
    bus.state.put("Task", dict(task, state=etat, updated_at=utcnow_iso(),
                               output_refs=sorties, error=payload.get("error")))
    return {"task_id": task["id"], "state": etat}


def _handle_edit_version_commit(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["edit.version.commit"], payload)
    production = _production(bus, str(payload["production_id"]))
    if production["stage"] != "edit":
        raise ConflictError(f"production {production['id']} en étape {production['stage']!r} : "
                            "une version de montage ne peut être déposée qu'en étape 'edit'")
    document = payload["document"]
    assert_valid_edit_document(document)
    if document.get("schema_version") != EDIT_DOCUMENT_SCHEMA_VERSION:
        raise InvalidEntity(f"schema_version {document.get('schema_version')!r} : version attendue {EDIT_DOCUMENT_SCHEMA_VERSION!r}")
    _check_document(bus.state, document, production)
    sequence_id = payload.get("edit_sequence_id")
    if sequence_id:
        sequence = bus.state.get("EditSequence", str(sequence_id))
        if sequence is None:
            raise InvalidEntity(f"séquence de montage inconnue: {sequence_id!r}")
    else:
        sequence = _default_sequence(bus, production)
    version = bus.state.next_version_number(sequence["id"])
    if enveloppe.get("expected_version") not in (None, version):
        raise ConflictError(f"version attendue {enveloppe['expected_version']}, version courante {version}")
    parent = bus.state.latest_version(sequence["id"])
    edit_version = make_entity(
        "EditVersion", id=new_id("EditVersion"), edit_sequence_id=sequence["id"],
        production_id=production["id"], version=version, schema_version=EDIT_DOCUMENT_SCHEMA_VERSION,
        document=document, digest=digest(document), created_by=enveloppe["actor"],
        created_at=utcnow_iso(), parent_version_id=parent["id"] if parent else None,
    )
    bus.state.append("EditVersion", edit_version)
    bus.state.put("EditSequence", dict(sequence, current_version_id=edit_version["id"]))
    return {"edit_version_id": edit_version["id"], "edit_sequence_id": sequence["id"],
            "version": edit_version["version"], "digest": edit_version["digest"]}


def _default_sequence(bus: CommandBus, production: Mapping[str, Any]) -> dict[str, Any]:
    for sequence in bus.state.find("EditSequence", production_id=production["id"]):
        return sequence
    sequence = make_entity("EditSequence", id=new_id("EditSequence"), production_id=production["id"],
                           name="séquence principale", created_at=utcnow_iso())
    bus.state.put("EditSequence", sequence)
    return sequence


def _handle_approval_decide(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Décision humaine ; avec ``publication_id``, elle couvre son contenu exact."""
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["approval.decide"], payload)
    champs = {c: payload[c] for c in ("production_id", "edit_version_id", "decision", "reason") if c in payload}
    if payload.get("publication_id"):
        publication = bus.state.get("Publication", str(payload["publication_id"]))
        if publication["edit_version_id"] != payload["edit_version_id"]:
            raise InvalidEntity(f"la publication {publication['id']} ne porte pas sur la version {payload['edit_version_id']}")
        champs.update(publication_id=publication["id"], content_digest=empreinte_publication(publication))
    approval = make_entity("Approval", id=new_id("Approval"), subject=enveloppe["actor"],
                           decided_at=utcnow_iso(), **champs)
    bus.state.put("Approval", approval)
    return {"approval_id": approval["id"]}


def _handle_publication_enqueue(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["publication.enqueue"], payload)
    mode, date = payload.get("mode", "draft"), payload.get("date")
    if mode not in MODES:
        raise InvalidEntity(f"mode invalide: {mode!r}, attendu {list(MODES)}")
    if date is not None:
        _timestamp(date)
    elif mode == "schedule":
        raise InvalidEntity("publication.enqueue: date obligatoire pour le mode schedule")
    verifier_texte(str(payload.get("caption") or ""))
    publication = make_entity("Publication", id=new_id("Publication"), state="draft", mode=mode,
                              **{c: v for c, v in payload.items() if c != "mode"})
    bus.state.put("Publication", publication)
    return {"publication_id": publication["id"]}


def _handle_publication_publish(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Met en file ; l'envoi est fait par :class:`~content_factory.publication.Livreur`."""
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["publication.publish"], payload)
    production = _production(bus, str(payload["production_id"]))
    obligatoire = approbation_obligatoire(bus.state, enveloppe["workspace_id"])
    if production["stage"] not in (("approved",) if obligatoire else ("edit", "review", "approved")):
        raise ConflictError(f"production {production['id']} en étape {production['stage']!r} : publication impossible"
                            + (" (production approuvée exigée)" if obligatoire else ""))
    if not payload.get("publication_id"):
        raise InvalidEntity("publication.publish: publication_id obligatoire")
    publication = bus.state.get("Publication", str(payload["publication_id"]))
    if publication is None:
        raise InvalidEntity(f"publication inconnue: {payload['publication_id']!r}")
    if payload.get("edit_version_id") not in (None, publication["edit_version_id"]):
        raise InvalidEntity(f"la publication {publication['id']} ne porte pas sur la version {payload['edit_version_id']}")
    if publication["state"] not in ("draft", "failed"):
        raise ConflictError(f"publication {publication['id']} déjà en état {publication['state']!r}")
    sans_approbation = verifier_publication(bus.state, enveloppe["workspace_id"], publication)
    if obligatoire:
        _require_current_approval(bus.state, production)
    humaine = {c: v for c, v in publication.items() if c != "delegation_id"}
    bus.state.put("Publication", dict(humaine, state="queued", sans_approbation=sans_approbation,
                                      attempts=0, error=None))
    return {"publication_id": publication["id"], "state": "queued", "sans_approbation": sans_approbation}


def _handle_publication_debloquer(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Un humain atteste que Postiz n'a rien créé : la publication peut être relancée."""
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["publication.debloquer"], payload)
    publication = bus.state.get("Publication", str(payload["publication_id"]))
    interrompue = (publication["state"] == "sending"
                   and bus.clock() - _timestamp(publication["sent_at"]) > DELAI_BLOCAGE.total_seconds())
    if publication["state"] != "uncertain" and not interrompue:
        raise ConflictError(f"publication {publication['id']} en état {publication['state']!r} : rien à débloquer "
                            f"(un envoi en cours se débloque après {DELAI_BLOCAGE})")
    bus.state.put("Publication", dict(publication, state="failed", error="débloquée après vérification humaine"))
    return {"publication_id": publication["id"], "state": "failed"}


def _handle_workspace_settings(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["workspace.settings"], payload)
    workspace = bus.state.get("Workspace", enveloppe["workspace_id"])
    if workspace is None:
        raise InvalidEntity(f"workspace non enregistré: {enveloppe['workspace_id']}")
    valeur = payload["approbation_publication"]
    if valeur not in ("facultative", "obligatoire"):
        raise InvalidEntity("approbation_publication : facultative ou obligatoire")
    bus.state.put("Workspace", dict(workspace, approbation_publication=valeur))
    return {"workspace_id": workspace["id"], "approbation_publication": valeur}


def _handle_delegation_grant(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Un humain délègue à un agent une partie de ses propres droits, pour un temps borné."""
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["delegation.grant"], payload)
    permissions = payload["permissions"]
    if not isinstance(permissions, list) or not permissions or not all(isinstance(p, str) for p in permissions):
        raise InvalidEntity("delegation.grant: permissions doit être une liste de commandes, non vide")
    for permission in permissions:
        spec = COMMAND_SPECS.get(permission)
        if spec is None:
            raise InvalidEntity(f"delegation.grant: commande inconnue {permission!r}")
        if spec.human_only:
            raise PermissionDenied(f"{permission!r} est une décision humaine : non délégable")
        if role not in spec.roles:
            raise PermissionDenied(f"le rôle {role!r} ne peut pas déléguer {permission!r}, qu'il n'a pas")
    if _timestamp(payload["expires_at"]) <= bus.clock():
        raise InvalidEntity("delegation.grant: expires_at doit être dans le futur")
    delegation = make_entity(
        "Delegation", id=new_id("Delegation"), workspace_id=enveloppe["workspace_id"],
        delegator=enveloppe["actor"], agent=payload["agent"], permissions=sorted(set(permissions)),
        expires_at=payload["expires_at"], created_at=utcnow_iso())
    bus.state.put("Delegation", delegation)
    return {"delegation_id": delegation["id"], "expires_at": delegation["expires_at"]}


def _handle_delegation_revoke(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Révocation immédiate, par le délégant ou un propriétaire du workspace."""
    payload = enveloppe["payload"]
    _require(COMMAND_SPECS["delegation.revoke"], payload)
    delegation = bus.state.get("Delegation", str(payload["delegation_id"]))
    if role != "owner" and delegation["delegator"] != enveloppe["actor"]:
        raise PermissionDenied("seul le délégant ou un propriétaire peut révoquer cette délégation")
    if delegation.get("revoked_at"):
        raise ConflictError(f"délégation {delegation['id']} déjà révoquée")
    revoquee = dict(delegation, revoked_at=utcnow_iso())
    bus.state.put("Delegation", revoquee)
    return {"delegation_id": revoquee["id"], "revoked_at": revoquee["revoked_at"]}
