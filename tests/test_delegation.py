"""Agents sous délégation et version de la ressource dans l'audit (PRD-212).

Un agent n'a aucun droit propre : il agit au nom d'un humain, dans
l'intersection de la délégation, de son jeton et du rôle courant du délégant.
"""

import copy
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from content_factory.commands import COMMAND_SPECS, CommandBus
from content_factory.entities import AuditLog, Store, make_entity, new_id, utcnow_iso
from content_factory.errors import PermissionDenied
from content_factory.identity import AgentPrincipal, HumanPrincipal

from tests.helpers import montage

FIXTURES = Path(__file__).parent / "fixtures" / "v1"
CHARGE = json.loads((FIXTURES / "commandes.json").read_text(encoding="utf-8"))
DOCUMENT = json.loads((FIXTURES / "edit-document-5min.json").read_text(encoding="utf-8"))
DEBUT = datetime(2026, 12, 22, 8, tzinfo=timezone.utc).timestamp()
HERMES = "hermes@agent"
TOUT = tuple(COMMAND_SPECS)


def iso(secondes):
    return datetime.fromtimestamp(secondes, timezone.utc).isoformat().replace("+00:00", "Z")


class Base(unittest.TestCase):
    def setUp(self):
        self.maintenant = DEBUT
        self.state, self.audit = Store(), AuditLog()
        self.bus = CommandBus(state=self.state, audit=self.audit, clock=lambda: self.maintenant)
        self.espace, self.autre = new_id("Workspace"), new_id("Workspace")
        for espace, sujet, role in (
                (self.espace, "alice", "owner"), (self.espace, "bob", "editor"),
                (self.espace, "carol", "reviewer"), (self.autre, "zoe", "owner")):
            self.membre(espace, sujet, role)
        self.compteur = 0
        self.production = self.ok("alice", "production.create", CHARGE["production"])["production_id"]

    def imposer_approbation(self):
        """Réglage ``approbation_publication = obligatoire`` (défaut : facultative)."""
        self.state.put("Workspace", make_entity(
            "Workspace", id=self.espace, name="atelier", slug="atelier", created_at=utcnow_iso(),
            approbation_publication="obligatoire"))

    def membre(self, espace, sujet, role):
        membre = make_entity("Membership", id=new_id("Membership"), workspace_id=espace,
                             subject=sujet, role=role, created_at=utcnow_iso())
        self.state.put("Membership", membre)
        return membre

    def envoyer(self, principal, kind, payload, *, espace=None, acteur=None, cle=None):
        if isinstance(principal, str):
            principal = HumanPrincipal(subject=principal)
        self.compteur += 1
        return self.bus.execute({
            "id": new_id("Command"), "kind": kind, "idempotency_key": cle or f"cle-{self.compteur}",
            "actor": acteur or principal.subject, "workspace_id": espace or self.espace,
            "payload": payload, "created_at": utcnow_iso()}, principal=principal)

    def ok(self, principal, kind, payload, **options):
        resultat = self.envoyer(principal, kind, payload, **options)
        self.assertEqual("ok", resultat.status, resultat.error)
        return resultat.result

    def refuse(self, motif, principal, kind, payload, **options):
        """Refus attendu : motif, état inchangé et une trace, dans l'un des deux journaux."""
        avant, traces = copy.deepcopy(self.state._tables), self.traces()
        resultat = self.envoyer(principal, kind, payload, **options)
        self.assertEqual("rejected", resultat.status)
        self.assertIn(motif, resultat.error)
        self.assertEqual(avant, self.state._tables)
        self.assertEqual(traces + 1, self.traces())
        self.trace = next(e for e in self.audit.events + self.bus.denied.events if e["id"] == resultat.audit_id)
        self.assertEqual("rejected", self.trace["payload"]["status"])
        return resultat

    def traces(self):
        return len(self.audit.events) + len(self.bus.denied.events)

    def deleguer(self, *permissions, par="bob", agent=HERMES, duree=3600):
        return self.ok(par, "delegation.grant", {
            "agent": agent, "permissions": list(permissions),
            "expires_at": iso(self.maintenant + duree)})["delegation_id"]

    def hermes(self, delegation="", scopes=TOUT, sujet=HERMES):
        return AgentPrincipal(subject=sujet, scopes=tuple(scopes), delegation_id=delegation)

    @property
    def tache(self):
        return {"production_id": self.production, "kind": "transcribe"}


class TestPrincipal(Base):
    def test_un_principal_authentifie_est_obligatoire(self):
        enveloppe = {"id": new_id("Command"), "kind": "production.create", "idempotency_key": "k",
                     "actor": "alice", "workspace_id": self.espace, "payload": CHARGE["production"],
                     "created_at": utcnow_iso()}
        with self.assertRaises(TypeError):
            self.bus.execute(enveloppe)
        for faux in (None, "alice", {"subject": "alice"}):
            with self.subTest(faux=faux), self.assertRaises(PermissionDenied):
                self.bus.execute(enveloppe, principal=faux)

    def test_l_acteur_declare_doit_etre_le_principal(self):
        delegation = self.deleguer("task.enqueue")
        for principal in (HumanPrincipal(subject="zoe"), self.hermes(delegation)):
            with self.subTest(principal=principal.subject):
                self.refuse("n'est pas le principal", principal, "task.enqueue", self.tache, acteur="alice")
                # L'audit nomme l'auteur réel, pas l'identité usurpée.
                self.assertEqual(principal.subject, self.trace["actor"])


class TestDelegation(Base):
    def test_un_agent_agit_dans_les_droits_delegues(self):
        delegation = self.deleguer("task.enqueue")
        self.ok(self.hermes(delegation), "task.enqueue", self.tache)
        trace = self.audit.events[-1]
        self.assertEqual((HERMES, "agent", delegation),
                         (trace["actor"], trace["payload"]["principal"], trace["payload"]["delegation_id"]))

    def test_sans_delegation_un_role_propre_ne_donne_aucun_droit(self):
        self.membre(self.espace, HERMES, "owner")
        self.refuse("aucune délégation", self.hermes(), "task.enqueue", self.tache)

    def test_une_delegation_inconnue_ou_d_un_autre_agent_est_refusee(self):
        autrui = self.deleguer("task.enqueue", agent="worker@agent")
        refus = {self.refuse("aucune délégation", self.hermes(d), "task.enqueue", self.tache).error
                 for d in (autrui, new_id("Delegation"))}
        self.assertEqual(1, len(refus))

    def test_une_delegation_ne_vaut_que_dans_son_workspace(self):
        delegation = self.deleguer("production.create")
        self.refuse("aucune délégation", self.hermes(delegation), "production.create",
                    CHARGE["production"], espace=self.autre)

    def test_une_delegation_n_ouvre_pas_les_ressources_d_un_autre_workspace(self):
        delegation = self.ok("zoe", "delegation.grant", {
            "agent": HERMES, "permissions": ["task.enqueue"],
            "expires_at": iso(DEBUT + 3600)}, espace=self.autre)["delegation_id"]
        self.refuse("inconnu dans ce workspace", self.hermes(delegation), "task.enqueue",
                    self.tache, espace=self.autre)

    def test_un_droit_absent_de_la_delegation_est_refuse(self):
        delegation = self.deleguer("task.enqueue")
        self.refuse("hors de la délégation", self.hermes(delegation), "production.create", CHARGE["production"])

    def test_un_droit_absent_du_jeton_est_refuse(self):
        delegation = self.deleguer("task.enqueue", "production.create")
        self.refuse("hors du périmètre du jeton", self.hermes(delegation, scopes=["task.enqueue"]),
                    "production.create", CHARGE["production"])

    def test_le_role_courant_du_delegant_borne_l_agent(self):
        delegation = self.deleguer("task.enqueue")
        membre = self.state.find("Membership", subject="bob")[0]
        self.state.put("Membership", dict(membre, role="viewer"))
        self.refuse("non autorisé", self.hermes(delegation), "task.enqueue", self.tache)
        self.state.remove("Membership", membre["id"])
        self.refuse("aucun rôle", self.hermes(delegation), "task.enqueue", self.tache)

    def test_une_transition_reste_bornee_par_le_role_du_delegant(self):
        delegation = self.deleguer("production.transition", par="carol")
        self.refuse("réservée aux rôles", self.hermes(delegation), "production.transition",
                    {"production_id": self.production, "to_stage": "ingest"})

    def test_une_delegation_expiree_est_refusee_a_la_seconde_dite(self):
        delegation = self.deleguer("task.enqueue", duree=60)
        self.maintenant = DEBUT + 59
        self.ok(self.hermes(delegation), "task.enqueue", self.tache)
        self.maintenant = DEBUT + 60
        self.refuse("expirée", self.hermes(delegation), "task.enqueue", self.tache)

    def test_une_delegation_revoquee_est_refusee(self):
        delegation = self.deleguer("task.enqueue")
        self.ok("bob", "delegation.revoke", {"delegation_id": delegation})
        self.refuse("révoquée", self.hermes(delegation), "task.enqueue", self.tache)

    def test_le_rejeu_d_un_resultat_est_refuse_apres_revocation(self):
        delegation = self.deleguer("task.enqueue")
        self.ok(self.hermes(delegation), "task.enqueue", self.tache, cle="k")
        self.assertTrue(self.envoyer(self.hermes(delegation), "task.enqueue", self.tache, cle="k").replayed)
        self.ok("alice", "delegation.revoke", {"delegation_id": delegation})
        refus = self.refuse("révoquée", self.hermes(delegation), "task.enqueue", self.tache, cle="k")
        self.assertEqual({}, refus.result)

    def test_un_refus_d_autorisation_ne_bloque_pas_la_cle(self):
        perimee = self.deleguer("task.enqueue", duree=1)
        self.maintenant += 10
        self.refuse("expirée", self.hermes(perimee), "task.enqueue", self.tache, cle="k")
        neuve = self.deleguer("task.enqueue")
        self.assertFalse(self.envoyer(self.hermes(neuve), "task.enqueue", self.tache, cle="k").replayed)


class TestDecisionHumaine(Base):
    def setUp(self):
        super().setUp()
        for etape in ("ingest", "analysis", "edit"):
            self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": etape})
        self.version = self.ok("alice", "edit.version.commit", {
            "production_id": self.production, "document": montage(self.state, self.espace, self.production, DOCUMENT)})["edit_version_id"]
        self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": "review"})
        self.approbation = {"production_id": self.production, "edit_version_id": self.version, "decision": "approved"}

    def test_un_agent_reviewer_ne_peut_pas_approuver(self):
        self.membre(self.espace, HERMES, "reviewer")
        # Délégation forgée directement en base : la règle ne dépend pas de l'octroi.
        forgee = make_entity("Delegation", id=new_id("Delegation"), workspace_id=self.espace,
                             delegator="carol", agent=HERMES, permissions=["approval.decide", "production.transition"],
                             expires_at=iso(DEBUT + 3600), created_at=iso(DEBUT))
        self.state.put("Delegation", forgee)
        for delegation in ("", forgee["id"]):
            with self.subTest(delegation=bool(delegation)):
                self.refuse("décision humaine", self.hermes(delegation), "approval.decide", self.approbation)
                self.refuse("décision humaine", self.hermes(delegation), "production.transition",
                            {"production_id": self.production, "to_stage": "approved"})
        self.ok("carol", "approval.decide", self.approbation)

    def test_un_agent_ne_gere_pas_les_delegations(self):
        delegation = self.deleguer("task.enqueue", par="alice")
        agent = self.hermes(delegation)
        self.refuse("décision humaine", agent, "delegation.revoke", {"delegation_id": delegation})
        self.refuse("décision humaine", agent, "delegation.grant", {
            "agent": "autre@agent", "permissions": ["task.enqueue"], "expires_at": iso(DEBUT + 60)})

    def test_un_agent_ne_publie_pas_meme_apres_approbation_humaine(self):
        self.imposer_approbation()
        publication = self.ok("alice", "publication.enqueue", {
            **CHARGE["publication"], "production_id": self.production,
            "edit_version_id": self.version})["publication_id"]
        self.ok("carol", "approval.decide", {**self.approbation, "publication_id": publication})
        self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": "approved"})
        # Délégation forgée directement en base : la règle ne dépend pas de l'octroi.
        forgee = make_entity("Delegation", id=new_id("Delegation"), workspace_id=self.espace,
                             delegator="alice", agent=HERMES,
                             permissions=["publication.publish", "production.transition"],
                             expires_at=iso(DEBUT + 3600), created_at=iso(DEBUT))
        self.state.put("Delegation", forgee)
        agent = self.hermes(forgee["id"])
        self.refuse("décision humaine", agent, "publication.publish",
                    {"production_id": self.production, "publication_id": publication})
        self.refuse("décision humaine", agent, "production.transition",
                    {"production_id": self.production, "to_stage": "published"})
        self.assertEqual("approved", self.state.get("Production", self.production)["stage"])
        self.assertEqual("draft", self.state.get("Publication", publication)["state"])


class TestOctroi(Base):
    def octroi(self, **champs):
        return {"agent": HERMES, "permissions": ["task.enqueue"], "expires_at": iso(DEBUT + 60), **champs}

    def test_on_ne_delegue_ni_plus_que_ses_droits_ni_une_decision_humaine(self):
        self.refuse("qu'il n'a pas", "bob", "delegation.grant", self.octroi(permissions=["publication.enqueue"]))
        for kind in (k for k, spec in COMMAND_SPECS.items() if spec.human_only):
            with self.subTest(kind=kind):
                self.refuse("non délégable", "alice", "delegation.grant", self.octroi(permissions=[kind]))

    def test_un_octroi_mal_forme_est_refuse(self):
        for motif, champs in (
                ("commande inconnue", {"permissions": ["tout"]}), ("liste de commandes", {"permissions": "task.enqueue"}),
                ("liste de commandes", {"permissions": [1]}), ("non vide", {"permissions": []}),
                ("non conforme", {"agent": 7}), ("dans le futur", {"expires_at": iso(DEBUT)}),
                ("sans fuseau", {"expires_at": "2999-01-01T00:00:00"}), ("invalide", {"expires_at": "demain"}),
                ("invalide", {"expires_at": 4102444800}), ("obligatoires", {"expires_at": None})):
            with self.subTest(champs=champs):
                self.refuse(motif, "alice", "delegation.grant", self.octroi(**champs))

    def test_un_lecteur_ou_un_etranger_ne_delegue_pas(self):
        self.membre(self.espace, "victor", "viewer")
        self.refuse("non autorisé", "victor", "delegation.grant", self.octroi())
        self.refuse("aucun rôle", "zoe", "delegation.grant", self.octroi())

    def test_seuls_le_delegant_et_un_proprietaire_revoquent(self):
        delegation = {"delegation_id": self.deleguer("task.enqueue")}
        self.refuse("seul le délégant", "carol", "delegation.revoke", delegation)
        self.refuse("inconnu dans ce workspace", "zoe", "delegation.revoke", delegation, espace=self.autre)
        self.ok("alice", "delegation.revoke", delegation)
        self.refuse("déjà révoquée", "bob", "delegation.revoke", delegation)


class TestVersionAuditee(Base):
    def dernier(self):
        evenement = self.audit.events[-1]
        return evenement["subject"]["kind"], evenement["subject"]["id"], evenement["version"]

    def test_l_audit_porte_la_version_de_la_ressource(self):
        self.assertEqual(("production", self.production, 1), self.dernier())
        self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": "ingest"})
        self.assertEqual(("production", self.production, 2), self.dernier())

    def test_une_version_de_montage_porte_son_numero(self):
        for etape in ("ingest", "analysis", "edit"):
            self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": etape})
        for numero in (1, 2):
            identifiant = self.ok("alice", "edit.version.commit", {
                "production_id": self.production, "document": montage(self.state, self.espace, self.production, DOCUMENT)})["edit_version_id"]
            self.assertEqual(("edit_version", identifiant, numero), self.dernier())

    def test_un_refus_metier_porte_la_ressource_et_sa_version_inchangee(self):
        self.refuse("transition interdite", "alice", "production.transition",
                    {"production_id": self.production, "to_stage": "published"})
        self.assertEqual(("production", self.production, 1), self.dernier())

    def test_un_refus_de_perimetre_ne_revele_pas_de_version(self):
        transition = {"production_id": self.production, "to_stage": "ingest"}
        self.refuse("inconnu dans ce workspace", "zoe", "production.transition", transition, espace=self.autre)
        self.assertIsNone(self.dernier()[2])
        self.refuse("aucun rôle", "zoe", "production.transition", transition)
        self.assertIsNone(self.trace["version"])


if __name__ == "__main__":
    unittest.main()
