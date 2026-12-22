"""API de commandes idempotentes pour Hermes (orchestrateur) et les workers.

Règle d'idempotence : une clé d'idempotence identifie **une seule** commande
dans un workspace. Rejouer la même clé avec le même payload renvoie le
résultat initial **sans rejouer l'effet** (pas de second audit) ; réutiliser
la clé avec un autre payload est un conflit explicite ; un rejet métier est
mémorisé, donc la réponse reste déterministe d'un rejeu à l'autre.

L'enveloppe est un dictionnaire validé par ``schemas/v1/command.schema.json``,
les entités des dictionnaires validés par ``entities.schema.json`` : le code
n'en duplique jamais la forme.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
from .lifecycle import transition_production
from .schema import load_schema, validate_instance

Handler = Callable[["CommandBus", Mapping[str, Any], str], Mapping[str, Any]]


@dataclass(frozen=True)
class CommandSpec:
    """Contrat d'une commande : rôle autorisé et forme de la charge utile."""

    kind: str
    roles: frozenset[str]
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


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
        CommandSpec("edit.proposal.submit", frozenset({"owner", "editor"}), ("production_id", "brief", "asset_ids", "model", "plan"), ("parent_proposal_id",)),
        CommandSpec("edit.proposal.decide", frozenset({"owner", "reviewer"}), ("production_id", "proposal_id", "decision"), ("reason", "instruction", "cut_ids", "evaluation")),
        CommandSpec("review.comment.add", frozenset({"owner", "editor", "reviewer"}), ("production_id", "edit_version_id", "body"), ("anchor",)),
        CommandSpec("approval.decide", frozenset({"owner", "reviewer"}), ("production_id", "edit_version_id", "decision"), ("reason",)),
        CommandSpec("publication.enqueue", frozenset({"owner", "publisher"}), ("production_id", "edit_version_id", "target"), ("caption",)),
        CommandSpec("publication.publish", frozenset({"owner", "publisher"}), ("production_id",), ("publication_id", "edit_version_id", "external_post_id")),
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

    def __init__(self, *, state: Store, audit: AuditLog) -> None:
        self.state = state
        self.audit = audit
        self._handlers: dict[str, Handler] = {}
        self._idempotency: dict[tuple[str, str], tuple[str, CommandResult]] = {}
        _register_default_handlers(self)

    def register(self, kind: str, handler: Handler) -> None:
        """Branche un gestionnaire sur un nom de commande."""
        self._handlers[kind] = handler

    def execute(self, enveloppe: Mapping[str, Any]) -> CommandResult:
        """Exécute une commande, ou renvoie son résultat déjà mémorisé."""
        anomalies = validate_instance(enveloppe, load_schema("command.schema.json"))
        if anomalies:
            raise SchemaValidationError("enveloppe de commande non conforme:\n- " + "\n- ".join(anomalies))
        kind = enveloppe["kind"]
        scope = (enveloppe["workspace_id"], enveloppe["idempotency_key"])
        deja_vu = self._idempotency.get(scope)
        if deja_vu is not None:
            empreinte, resultat = deja_vu
            if empreinte != _request_digest(enveloppe):
                raise ConflictError(f"clé d'idempotence {enveloppe['idempotency_key']!r} déjà utilisée avec un payload différent")
            return CommandResult(**{**resultat.__dict__, "replayed": True})
        handler = self._handlers.get(kind)
        if handler is None:
            raise UnknownCommandError(f"commande inconnue: {kind!r}")
        try:
            role = self._role(enveloppe)
            _check_scope(self.state, enveloppe)
            payload = dict(handler(self, enveloppe, role))
            status, erreur = "ok", None
        except ContentFactoryError as exc:
            payload, status, erreur = {}, "rejected", str(exc)
        evenement = self.audit.append(
            workspace_id=enveloppe["workspace_id"], production_id=enveloppe["payload"].get("production_id"),
            actor=enveloppe["actor"], action=kind, subject=_subject_of(payload, enveloppe),
            payload={"status": status, **({"error": erreur} if erreur else {})},
            correlation_id=enveloppe["id"], idempotency_key=enveloppe["idempotency_key"],
        )
        resultat = CommandResult(
            command_id=enveloppe["id"], kind=kind, status=status, result=payload,
            error=erreur, audit_id=evenement["id"],
        )
        self._idempotency[scope] = (_request_digest(enveloppe), resultat)
        return resultat

    # -- Interne ------------------------------------------------------------

    def _role(self, enveloppe: Mapping[str, Any]) -> str:
        """Rôle de l'acteur dans le workspace, et vérification des droits."""
        role = self.state.role_for(enveloppe["workspace_id"], enveloppe["actor"])
        if role is None:
            raise PermissionDenied(f"aucun rôle pour {enveloppe['actor']!r} dans le workspace {enveloppe['workspace_id']}")
        autorises = COMMAND_PERMISSIONS[enveloppe["kind"]]
        if role not in autorises:
            raise PermissionDenied(f"rôle {role!r} non autorisé pour {enveloppe['kind']!r} (rôles autorisés: {sorted(autorises)})")
        return role


#: Références acceptées dans une charge utile : champ → type d'entité.
REFERENCES: dict[str, str] = {
    "production_id": "Production", "media_asset_id": "MediaAsset", "task_id": "Task",
    "edit_sequence_id": "EditSequence", "edit_version_id": "EditVersion", "publication_id": "Publication",
    "proposal_id": "EditProposal", "parent_proposal_id": "EditProposal",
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


def _subject_of(payload: Mapping[str, Any], enveloppe: Mapping[str, Any]) -> dict[str, Any]:
    """Déduit l'entité touchée par une commande à partir de son résultat."""
    for cle, valeur in payload.items():
        if cle.endswith("_id") and isinstance(valeur, str):
            return {"kind": cle[:-3], "id": valeur}
    return {"kind": "Command", "id": enveloppe["id"]}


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
        require_payload(COMMAND_SPECS[enveloppe["kind"]], payload)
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
    "approval.decide": ("Approval", "approval_id", {
        "production_id": "production_id", "edit_version_id": "edit_version_id",
        "subject": lambda e: e["actor"], "decision": "decision", "reason": "reason",
        "decided_at": _now}, {}),
    "publication.enqueue": ("Publication", "publication_id", {
        "production_id": "production_id", "edit_version_id": "edit_version_id",
        "target": "target", "caption": "caption"}, {"state": "draft"}),
}


def _register_default_handlers(bus: CommandBus) -> None:
    for kind, (entite, cle, champs, fixes) in CREATIONS.items():
        bus.register(kind, _create_handler(entite, cle, champs, fixes))
    bus.register("production.transition", _handle_production_transition)
    bus.register("task.lease", _handle_task_lease)
    bus.register("task.complete", _handle_task_complete)
    bus.register("edit.version.commit", commit_edit_version)
    bus.register("publication.publish", _handle_publication_publish)


def require_payload(spec: CommandSpec, payload: Mapping[str, Any]) -> None:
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


def _handle_production_transition(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    require_payload(COMMAND_SPECS["production.transition"], payload)
    production = _production(bus, str(payload["production_id"]))
    moved = transition_production(production, str(payload["to_stage"]), role=role)
    bus.state.put("Production", moved)
    return {"production_id": moved["id"], "stage": moved["stage"]}


def _handle_task_lease(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    require_payload(COMMAND_SPECS["task.lease"], payload)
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
    require_payload(COMMAND_SPECS["task.complete"], payload)
    task = bus.state.get("Task", str(payload["task_id"]))
    if task is None:
        raise InvalidEntity(f"tâche inconnue: {payload['task_id']!r}")
    etat = str(payload.get("state", "succeeded"))
    if etat not in ("succeeded", "failed", "cancelled"):
        raise InvalidEntity(f"état de tâche invalide: {etat!r}")
    if task["state"] not in ("pending", "leased"):
        raise ConflictError(f"tâche {task['id']} déjà terminée ({task['state']!r})")
    bus.state.put("Task", dict(task, state=etat, updated_at=utcnow_iso(),
                               output_refs=list(payload.get("output_refs") or ()), error=payload.get("error")))
    return {"task_id": task["id"], "state": etat}


def commit_edit_version(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    """Dépose une nouvelle ``EditVersion`` ; sert aussi à l'acceptation d'une proposition (PRD-209)."""
    payload = enveloppe["payload"]
    require_payload(COMMAND_SPECS["edit.version.commit"], payload)
    production = _production(bus, str(payload["production_id"]))
    if production["stage"] != "edit":
        raise ConflictError(f"production {production['id']} en étape {production['stage']!r} : "
                            "une version de montage ne peut être déposée qu'en étape 'edit'")
    document = payload["document"]
    assert_valid_edit_document(document)
    if document.get("schema_version") != EDIT_DOCUMENT_SCHEMA_VERSION:
        raise InvalidEntity(f"schema_version {document.get('schema_version')!r} : version attendue {EDIT_DOCUMENT_SCHEMA_VERSION!r}")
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


def _handle_publication_publish(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    payload = enveloppe["payload"]
    require_payload(COMMAND_SPECS["publication.publish"], payload)
    production = _production(bus, str(payload["production_id"]))
    if production["stage"] != "approved":
        raise ConflictError(f"production {production['id']} en étape {production['stage']!r} : "
                            "la publication exige une production approuvée")
    version_id = payload.get("edit_version_id")
    publication = None
    if payload.get("publication_id"):
        publication = bus.state.get("Publication", str(payload["publication_id"]))
        if publication is None:
            raise InvalidEntity(f"publication inconnue: {payload['publication_id']!r}")
        if version_id and version_id != publication["edit_version_id"]:
            raise InvalidEntity(f"la publication {publication['id']} ne porte pas sur la version {version_id}")
        version_id = publication["edit_version_id"]
    if not version_id:
        raise InvalidEntity("publication.publish: edit_version_id ou publication_id obligatoire")
    approuve = any(approval["decision"] == "approved" and approval["edit_version_id"] == str(version_id)
                   for approval in bus.state.all("Approval"))
    if not approuve:
        raise InvalidEntity(f"aucune approbation « approved » pour la version {version_id} : "
                            "aucune publication sociale sans approbation humaine explicite")
    if publication is None:
        raise InvalidEntity("publication.publish: publication_id obligatoire")
    published = dict(publication, state="published", external_post_id=payload.get("external_post_id"),
                     published_at=utcnow_iso())
    bus.state.put("Publication", published)
    # La publication courante clôt le cycle de vie de la production.
    bus.state.put("Production", transition_production(production, "published", role=role))
    return {"publication_id": published["id"], "state": published["state"],
            "external_post_id": published["external_post_id"]}
