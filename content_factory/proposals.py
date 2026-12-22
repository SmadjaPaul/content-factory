"""Propositions de montage (PRD-209) : soumission par l'agent, décision humaine.

Une proposition est une entité à part : elle ne touche ni aux ``EditVersion`` ni à
l'``EditSequence``. Seule une acceptation humaine dépose une **nouvelle** version,
par le même code que ``edit.version.commit`` ; une version existante, approuvée ou
non, n'est jamais modifiée.

L'appel au modèle (:meth:`EditorialService.draft`) est séparé de la commande qui
dépose son résultat : rejouer la commande ne rappelle pas le modèle.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from .analysis import Segment
from .canonical import canonical_bytes, digest
from .commands import COMMAND_SPECS, CommandBus, commit_edit_version, require_payload
from .editorial import (
    PROPOSAL_VERSION, SourceEvidence, assert_valid_brief, diff_plans, editorial_anomalies,
    evidence_digest, review_plan, revision_anomalies,
)
from .editorial_model import EditorialModel, build_request
from .entities import utcnow_iso
from .errors import ConflictError, InvalidEntity, InvalidRequest, PermissionDenied

#: Nom de l'entité dans le magasin d'état.
PROPOSAL = "EditProposal"

#: Critères de la grille (niveaux 0, 1, 2 décrits dans docs/agent-editorial.md).
EVALUATION_CRITERIA = ("hook", "structure", "fidelity", "rhythm", "brand", "call_to_action")

_ANOMALIES_MAX = 20

#: Lecture de l'index de segments : ``AnalysisService.segments_for`` convient tel quel.
SegmentReader = Callable[..., Sequence[Segment]]


def _copie(valeur: Any, champ: str) -> Any:
    """Copie JSON : détache de l'appelant et refuse ce qui n'est pas sérialisable."""
    try:
        return json.loads(canonical_bytes(valeur))
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidRequest(f"{champ} : JSON attendu ({type(exc).__name__})") from exc


class EditorialService:
    """Branche les commandes ``edit.proposal.*`` sur le bus et prépare leurs charges utiles."""

    def __init__(self, bus: CommandBus, *, segments: SegmentReader) -> None:
        self._bus = bus
        self._segments = segments
        bus.register("edit.proposal.submit", self._handle_submit)
        bus.register("edit.proposal.decide", self._handle_decide)

    # -- Appel au modèle (aucune écriture) ----------------------------------

    def draft(self, model: EditorialModel, *, workspace_id: str, production_id: str,
              brief: Mapping[str, Any], asset_ids: Sequence[str]) -> dict[str, Any]:
        """Demande un plan au modèle ; rend la charge utile de ``edit.proposal.submit``."""
        assert_valid_brief(brief)
        self._production(production_id, workspace_id)
        sources = self._sources(asset_ids, workspace_id)
        plan = model.propose(build_request(brief, sources))
        return {"production_id": production_id, "brief": _copie(brief, "brief"),
                "asset_ids": list(asset_ids), "model": model.name, "plan": _copie(plan, "plan")}

    def draft_revision(self, model: EditorialModel, *, workspace_id: str,
                       proposal_id: str) -> dict[str, Any]:
        """Demande la révision d'une proposition que l'humain a renvoyée."""
        parente = self.proposal(proposal_id, workspace_id=workspace_id)
        self._exiger_revisable(parente)
        sources = self._sources(parente["asset_ids"], workspace_id)
        plan = model.propose(build_request(parente["brief"], sources, revision={
            "instruction": parente["decision"]["instruction"],
            "cut_ids": list(parente["decision"]["cut_ids"]),
            "previous_plan": _copie(parente["plan"], "plan")}))
        return {"production_id": parente["production_id"], "brief": _copie(parente["brief"], "brief"),
                "asset_ids": list(parente["asset_ids"]), "model": model.name,
                "plan": _copie(plan, "plan"), "parent_proposal_id": proposal_id}

    # -- Lecture ------------------------------------------------------------

    def proposal(self, proposal_id: str, *, workspace_id: str) -> dict[str, Any]:
        """Proposition d'un workspace (refus explicite hors workspace)."""
        proposition = self._bus.state.get(PROPOSAL, str(proposal_id))
        if proposition is None:
            raise InvalidEntity(f"proposition inconnue: {proposal_id!r}")
        if proposition["workspace_id"] != workspace_id:
            raise PermissionDenied(f"proposition {proposal_id} hors du workspace {workspace_id}")
        return proposition

    # -- Commandes ----------------------------------------------------------

    def _handle_submit(self, bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
        require_payload(COMMAND_SPECS["edit.proposal.submit"], enveloppe["payload"])
        payload = _copie(enveloppe["payload"], "payload")
        workspace_id = enveloppe["workspace_id"]
        production = self._production(payload["production_id"], workspace_id)
        sources = self._sources(payload["asset_ids"], workspace_id)
        verdict = review_plan(payload["plan"], brief=payload["brief"], sources=sources,
                              production=production, prepared_by=enveloppe["actor"])
        parente, changements = None, []
        if payload.get("parent_proposal_id") is not None:
            parente = self.proposal(payload["parent_proposal_id"], workspace_id=workspace_id)
            self._exiger_revisable(parente)
            if any(parente[champ] != payload[champ] for champ in ("production_id", "brief", "asset_ids")):
                raise InvalidEntity("révision : production, brief et sources doivent rester ceux de la proposition d'origine")
        if parente and not verdict.errors:
            verdict.errors += revision_anomalies(parente["plan"], payload["plan"], parente["decision"]["cut_ids"])
            changements = diff_plans(parente["plan"], payload["plan"])
        if verdict.errors:
            lignes = verdict.errors[:_ANOMALIES_MAX]
            if len(verdict.errors) > _ANOMALIES_MAX:
                lignes.append(f"… {len(verdict.errors) - _ANOMALIES_MAX} autre(s) anomalie(s)")
            raise InvalidEntity("plan éditorial refusé:\n- " + "\n- ".join(lignes))
        base = self._derniere_version(production["id"])
        proposition = {
            "id": f"prop_{uuid.uuid4().hex}", "schema_version": PROPOSAL_VERSION,
            "workspace_id": workspace_id, "production_id": production["id"], "status": "pending",
            "model": payload["model"], "brief": payload["brief"], "asset_ids": payload["asset_ids"],
            "plan": payload["plan"], "storyboard": verdict.storyboard,
            "uncertainties": verdict.uncertainties, "document": verdict.document,
            "document_digest": digest(verdict.document), "evidence_digest": evidence_digest(sources),
            "base_version_id": base["id"] if base else None,
            "parent_proposal_id": parente["id"] if parente else None, "changes": changements,
            "created_by": enveloppe["actor"], "created_at": utcnow_iso(), "decision": None,
            "edit_version_id": None,
        }
        self._valider(proposition)
        bus.state.append(PROPOSAL, proposition)
        return {"proposal_id": proposition["id"], "status": "pending",
                "uncertainty_count": len(verdict.uncertainties), "change_count": len(changements)}

    def _handle_decide(self, bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
        require_payload(COMMAND_SPECS["edit.proposal.decide"], enveloppe["payload"])
        payload = _copie(enveloppe["payload"], "payload")
        proposition = self.proposal(payload["proposal_id"], workspace_id=enveloppe["workspace_id"])
        if proposition["production_id"] != payload["production_id"]:
            raise InvalidEntity(f"proposition {proposition['id']} : autre production")
        if proposition["status"] != "pending":
            raise ConflictError(f"proposition {proposition['id']} déjà décidée ({proposition['status']})")
        if enveloppe["actor"] == proposition["created_by"]:
            raise PermissionDenied("l'auteur d'une proposition ne peut pas la décider")
        choix = payload["decision"]
        decision = {"decision": choix, "subject": enveloppe["actor"], "decided_at": utcnow_iso(),
                    "reason": payload.get("reason"), "instruction": payload.get("instruction"),
                    "cut_ids": payload.get("cut_ids", []), "evaluation": payload.get("evaluation")}
        decidee = {**proposition, "status": choix, "decision": decision}
        self._valider(decidee)
        if choix == "rejected" and not decision["reason"]:
            raise InvalidEntity("refus : une raison est obligatoire")
        if choix == "revision_requested":
            connues = {cut["id"] for cut in proposition["plan"]["cuts"]}
            if not decision["instruction"] or not decision["cut_ids"]:
                raise InvalidEntity("révision : une consigne et au moins une coupe visée sont obligatoires")
            inconnues = sorted(set(decision["cut_ids"]) - connues)
            if inconnues:
                raise InvalidEntity(f"révision : coupes inconnues {inconnues}")
        elif decision["instruction"] or decision["cut_ids"]:
            raise InvalidEntity("instruction et cut_ids sont réservés à une demande de révision")
        resultat: dict[str, Any] = {"proposal_id": proposition["id"], "status": choix}
        if choix == "accepted":
            version = self._deposer(bus, enveloppe, role, proposition)
            decidee["edit_version_id"] = version["edit_version_id"]
            resultat |= version
        bus.state.put(PROPOSAL, decidee)
        return resultat

    # -- Internes -----------------------------------------------------------

    def _deposer(self, bus: CommandBus, enveloppe: Mapping[str, Any], role: str,
                 proposition: Mapping[str, Any]) -> Mapping[str, Any]:
        """Dépose le document accepté comme nouvelle version, si rien n'a bougé depuis."""
        self._exiger_a_jour(proposition)
        sources = self._sources(proposition["asset_ids"], enveloppe["workspace_id"])
        if evidence_digest(sources) != proposition["evidence_digest"]:
            raise ConflictError("les sources ou leur analyse ont changé : demander une nouvelle proposition")
        if digest(proposition["document"]) != proposition["document_digest"]:
            raise ConflictError(f"proposition {proposition['id']} : document modifié après le contrôle")
        return commit_edit_version(bus, {**enveloppe, "payload": {
            "production_id": proposition["production_id"],
            "document": _copie(proposition["document"], "document")}}, role)

    def _exiger_revisable(self, proposition: Mapping[str, Any]) -> None:
        if proposition["status"] != "revision_requested":
            raise ConflictError(f"proposition {proposition['id']} : aucune révision demandée")
        if any(fille["status"] != "rejected" for fille in
               self._bus.state.find(PROPOSAL, parent_proposal_id=proposition["id"])):
            raise ConflictError(f"proposition {proposition['id']} : déjà révisée")
        self._exiger_a_jour(proposition)

    def _exiger_a_jour(self, proposition: Mapping[str, Any]) -> None:
        base = self._derniere_version(proposition["production_id"])
        if (base["id"] if base else None) != proposition["base_version_id"]:
            raise ConflictError("une version plus récente existe : demander une nouvelle proposition")

    @staticmethod
    def _valider(proposition: Mapping[str, Any]) -> None:
        anomalies = editorial_anomalies(PROPOSAL, proposition)
        if anomalies:
            raise InvalidEntity("proposition non conforme:\n- " + "\n- ".join(anomalies[:_ANOMALIES_MAX]))

    def _derniere_version(self, production_id: str) -> Optional[dict[str, Any]]:
        for sequence in self._bus.state.find("EditSequence", production_id=production_id):
            return self._bus.state.latest_version(sequence["id"])
        return None

    def _production(self, production_id: Any, workspace_id: str) -> dict[str, Any]:
        production = self._bus.state.get("Production", str(production_id))
        if production is None:
            raise InvalidEntity(f"production inconnue: {production_id!r}")
        if production["workspace_id"] != workspace_id:
            raise PermissionDenied(f"production {production_id} hors du workspace {workspace_id}")
        return production

    def _sources(self, asset_ids: Any, workspace_id: str) -> list[SourceEvidence]:
        """Relit les sources en base : jamais celles que l'agent prétend avoir lues."""
        if (not isinstance(asset_ids, (list, tuple)) or not asset_ids
                or not all(isinstance(cle, str) for cle in asset_ids) or len(set(asset_ids)) != len(asset_ids)):
            raise InvalidEntity("asset_ids : liste d'identifiants distincts attendue")
        sources = []
        for cle in asset_ids:
            asset = self._bus.state.get("MediaAsset", cle)
            if asset is None:
                raise InvalidEntity(f"asset inconnu: {cle!r}")
            if asset["workspace_id"] != workspace_id:
                raise PermissionDenied(f"asset {cle} hors du workspace {workspace_id}")
            sources.append(SourceEvidence(asset, tuple(self._segments(cle, workspace_id=workspace_id))))
        return sources


# --- Mesure -----------------------------------------------------------------


def _taux(part: int, total: int) -> Optional[float]:
    return part / total if total else None


def correction_metrics(proposals: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Taux de corrections humaines et grille, calculés sur les seules décisions prises.

    Sans décision, un taux vaut ``None``, jamais zéro : l'absence de mesure n'est
    pas un bon résultat. Les notes de la grille sont celles saisies par l'humain.
    """
    decidees = [p for p in proposals if p["decision"] is not None]
    compte = {choix: sum(p["status"] == choix for p in decidees)
              for choix in ("accepted", "rejected", "revision_requested")}
    premieres = [p for p in decidees if p["parent_proposal_id"] is None]
    relues = [p for p in decidees if p["status"] != "rejected"]
    grille = {}
    for critere in EVALUATION_CRITERIA:
        notes = [p["decision"]["evaluation"][critere] for p in decidees
                 if critere in (p["decision"]["evaluation"] or {})]
        grille[critere] = {"count": len(notes), "mean": _taux(sum(notes), len(notes))}
    return {
        "pending": len(proposals) - len(decidees), "decided": len(decidees), **compte,
        "correction_rate": _taux(compte["rejected"] + compte["revision_requested"], len(decidees)),
        "first_pass_acceptance_rate": _taux(sum(p["status"] == "accepted" for p in premieres), len(premieres)),
        "corrected_cut_rate": _taux(sum(len(set(p["decision"]["cut_ids"])) for p in relues),
                                    sum(len(p["plan"]["cuts"]) for p in relues)),
        "evaluation": grille,
    }
