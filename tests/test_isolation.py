"""Isolation de trois workspaces sur l'API de commandes (PRD-212).

Chaque workspace a son propriétaire et une production complète. Toute commande
qui référence une entité d'un autre workspace est refusée côté serveur, sans
modifier l'état ni révéler que l'entité existe.
"""

import copy
import json
import unittest
from pathlib import Path

from content_factory.analysis import Segment
from content_factory.commands import COMMAND_SPECS, REFERENCES, CommandBus
from content_factory.entities import AuditLog, Store, make_entity, new_id, utcnow_iso
from content_factory.errors import ConflictError
from content_factory.proposals import EditorialService

FIXTURES = Path(__file__).parent / "fixtures" / "v1"
CHARGE = json.loads((FIXTURES / "commandes.json").read_text(encoding="utf-8"))
BRIEF = json.loads((FIXTURES / "creator-brief-5min.json").read_text(encoding="utf-8"))
DOCUMENT = json.loads((FIXTURES / "edit-document-5min.json").read_text(encoding="utf-8"))
SHA = "a" * 64


def segments_de(asset_id, *, workspace_id):
    """Index de segments synthétique : une scène par asset."""
    return [Segment(id=f"segment_{asset_id}", workspace_id=workspace_id, original_asset_id=asset_id,
                    asset_id=asset_id, analysis_id="analysis_1", analyzer_version="scenes/v1",
                    start_ms=0, end_ms=1000, source="scene")]


def proposition(production_id, asset_id):
    """Charge utile minimale de ``edit.proposal.submit``."""
    return {"production_id": production_id, "brief": BRIEF, "asset_ids": [asset_id], "model": "fige/v1",
            "plan": {"schema_version": "editorial-plan/v1", "synopsis": "essai", "cta": None,
                     "excluded": [], "uncertainties": [],
                     "cuts": [{"id": "cut-1", "role": "hook", "beat": "essai", "asset_id": asset_id,
                               "segment_ids": [f"segment_{asset_id}"], "in_ms": 0, "out_ms": 1000,
                               "reason": "seule scène"}]}}


class TestIsolation(unittest.TestCase):
    def setUp(self):
        self.state = Store()
        self.audit = AuditLog()
        self.bus = CommandBus(state=self.state, audit=self.audit)
        EditorialService(self.bus, segments=segments_de)
        self.compteur = 0
        self.espaces = {nom: new_id("Workspace") for nom in ("a", "b", "c")}
        for nom, espace in self.espaces.items():
            self.state.put("Membership", make_entity(
                "Membership", id=new_id("Membership"), workspace_id=espace,
                subject=f"proprio-{nom}", role="owner", created_at=utcnow_iso()))
        self.refs = {nom: self.parcours(nom) for nom in self.espaces}

    def envoyer(self, nom, kind, payload, *, sujet=None, cle=None):
        self.compteur += 1
        return self.bus.execute({
            "id": new_id("Command"), "kind": kind, "idempotency_key": cle or f"cle-{self.compteur}",
            "actor": sujet or f"proprio-{nom}", "workspace_id": self.espaces[nom],
            "payload": payload, "created_at": utcnow_iso()})

    def ok(self, nom, kind, payload):
        resultat = self.envoyer(nom, kind, payload)
        self.assertEqual("ok", resultat.status, resultat.error)
        return resultat.result

    def parcours(self, nom):
        """Une production en revue, avec asset, tâche, version et publication."""
        production = self.ok(nom, "production.create", CHARGE["production"])["production_id"]
        asset = self.ok(nom, "media.register", {
            "provenance": {"source": "upload", "sha256": SHA},
            "media": {"duration_ms": 1000, "fps": 25, "width": 1280, "height": 720},
            "object_ref": {"bucket": "cf-originals", "key": f"{nom}/rush.mp4"}})["media_asset_id"]
        tache = self.ok(nom, "task.enqueue", {"production_id": production, "kind": "transcribe"})["task_id"]
        for etape in ("ingest", "analysis", "edit"):
            self.ok(nom, "production.transition", {"production_id": production, "to_stage": etape})
        depot = self.ok(nom, "edit.version.commit", {"production_id": production, "document": DOCUMENT})
        proposee = self.ok(nom, "edit.proposal.submit", proposition(production, asset))["proposal_id"]
        self.ok(nom, "production.transition", {"production_id": production, "to_stage": "review"})
        publication = self.ok(nom, "publication.enqueue", {
            **CHARGE["publication"], "production_id": production,
            "edit_version_id": depot["edit_version_id"]})["publication_id"]
        return {"production_id": production, "media_asset_id": asset, "task_id": tache,
                "edit_sequence_id": depot["edit_sequence_id"], "edit_version_id": depot["edit_version_id"],
                "publication_id": publication, "proposal_id": proposee, "parent_proposal_id": proposee,
                "asset_ids": [asset]}

    def charges(self, refs):
        """Une charge utile par commande qui référence une entité existante."""
        production, version = refs["production_id"], refs["edit_version_id"]
        return {
            "production.transition": {"production_id": production, "to_stage": "approved"},
            "rendition.register": {"media_asset_id": refs["media_asset_id"], "kind": "proxy",
                                   "object_ref": {"bucket": "cf-proxies", "key": "p.mp4"}, "sha256": SHA},
            "task.enqueue": {"production_id": production, "kind": "transcribe"},
            "task.lease": {"task_id": refs["task_id"], "assignee": "agent-x"},
            "task.complete": {"task_id": refs["task_id"]},
            "edit.version.commit": {"production_id": production, "document": DOCUMENT},
            "edit.proposal.submit": proposition(production, refs["media_asset_id"]),
            "edit.proposal.decide": {"production_id": production, "proposal_id": refs["proposal_id"],
                                     "decision": "rejected", "reason": "essai"},
            "review.comment.add": {"production_id": production, "edit_version_id": version, "body": "note"},
            "approval.decide": {"production_id": production, "edit_version_id": version, "decision": "approved"},
            "publication.enqueue": {**CHARGE["publication"], "production_id": production, "edit_version_id": version},
            "publication.publish": {"production_id": production, "publication_id": refs["publication_id"]},
        }

    def refuse(self, resultat, avant, motif):
        self.assertEqual("rejected", resultat.status)
        self.assertIn(motif, resultat.error)
        self.assertEqual(avant, self.state._tables)

    # -- Isolation ----------------------------------------------------------

    def test_les_charges_couvrent_toutes_les_commandes_a_reference(self):
        attendues = {kind for kind, spec in COMMAND_SPECS.items()
                     if set(spec.required + spec.optional) & set(REFERENCES)}
        self.assertEqual(attendues, set(self.charges(self.refs["a"])))

    def test_aucune_commande_ne_traverse_les_trois_workspaces(self):
        avant = copy.deepcopy(self.state._tables)
        for cible in self.espaces:
            for intrus in self.espaces:
                if intrus == cible:
                    continue
                for kind, payload in self.charges(self.refs[cible]).items():
                    with self.subTest(cible=cible, intrus=intrus, kind=kind):
                        self.refuse(self.envoyer(intrus, kind, payload), avant, "inconnu dans ce workspace")

    def test_un_membre_d_un_workspace_n_a_aucun_role_dans_les_deux_autres(self):
        avant = copy.deepcopy(self.state._tables)
        for cible in self.espaces:
            for intrus in self.espaces:
                if intrus == cible:
                    continue
                for kind, payload in self.charges(self.refs[cible]).items():
                    with self.subTest(cible=cible, intrus=intrus, kind=kind):
                        resultat = self.envoyer(cible, kind, payload, sujet=f"proprio-{intrus}")
                        self.refuse(resultat, avant, "aucun rôle")

    def test_chaque_reference_secondaire_etrangere_est_refusee(self):
        chez_a, chez_b = self.refs["a"], self.refs["b"]
        cas = [
            ("edit.version.commit", {"document": DOCUMENT}, "edit_sequence_id"),
            ("edit.proposal.submit", proposition(chez_a["production_id"], chez_a["media_asset_id"]), "parent_proposal_id"),
            ("edit.proposal.submit", proposition(chez_a["production_id"], chez_a["media_asset_id"]), "asset_ids"),
            ("edit.proposal.decide", {"decision": "rejected", "reason": "essai"}, "proposal_id"),
            ("review.comment.add", {"body": "note"}, "edit_version_id"),
            ("approval.decide", {"decision": "approved"}, "edit_version_id"),
            ("publication.enqueue", dict(CHARGE["publication"]), "edit_version_id"),
            ("publication.publish", {}, "publication_id"),
            ("publication.publish", {"publication_id": chez_a["publication_id"]}, "edit_version_id"),
        ]
        avant = copy.deepcopy(self.state._tables)
        for kind, extra, champ in cas:
            with self.subTest(kind=kind, champ=champ):
                payload = {**extra, "production_id": chez_a["production_id"], champ: chez_b[champ]}
                self.refuse(self.envoyer("a", kind, payload), avant, f"{champ} inconnu")

    def test_le_refus_ne_revele_pas_l_existence_d_une_entite_etrangere(self):
        etrangere, absente = self.refs["a"]["task_id"], new_id("Task")
        erreurs = [self.envoyer("b", "task.complete", {"task_id": identifiant}).error.replace(identifiant, "ID")
                   for identifiant in (etrangere, absente)]
        self.assertEqual(erreurs[0], erreurs[1])

    # -- Cohérence dans un même workspace -----------------------------------

    def test_une_version_d_une_autre_production_est_refusee(self):
        autre = self.parcours("a")
        avant = copy.deepcopy(self.state._tables)
        resultat = self.envoyer("a", "approval.decide", {
            "production_id": self.refs["a"]["production_id"],
            "edit_version_id": autre["edit_version_id"], "decision": "approved"})
        self.refuse(resultat, avant, "n'appartient pas à la production")

    def test_publier_ne_peut_pas_emprunter_l_approbation_d_une_autre_version(self):
        refs = self.refs["a"]
        base = {"production_id": refs["production_id"]}
        self.ok("a", "production.transition", {**base, "to_stage": "edit"})
        seconde = self.ok("a", "edit.version.commit", {**base, "document": DOCUMENT})["edit_version_id"]
        self.ok("a", "production.transition", {**base, "to_stage": "review"})
        self.ok("a", "approval.decide", {**base, "edit_version_id": seconde, "decision": "approved"})
        self.ok("a", "production.transition", {**base, "to_stage": "approved"})
        avant = copy.deepcopy(self.state._tables)
        resultat = self.envoyer("a", "publication.publish", {
            **base, "publication_id": refs["publication_id"], "edit_version_id": seconde})
        self.refuse(resultat, avant, "ne porte pas sur la version")

    # -- Transitions, idempotence, audit ------------------------------------

    def test_une_tache_terminee_ne_change_plus_d_etat(self):
        tache = {"task_id": self.refs["a"]["task_id"]}
        self.ok("a", "task.complete", {**tache, "state": "cancelled"})
        avant = copy.deepcopy(self.state._tables)
        self.refuse(self.envoyer("a", "task.complete", tache), avant, "déjà terminée")

    def test_le_resultat_d_un_membre_n_est_pas_rejoue_pour_un_autre_sujet(self):
        self.envoyer("a", "production.create", CHARGE["production"], cle="partagee")
        with self.assertRaises(ConflictError):
            self.envoyer("a", "production.create", CHARGE["production"], sujet="proprio-b", cle="partagee")

    def test_un_refus_est_audite_dans_le_workspace_de_l_appelant(self):
        resultat = self.envoyer("b", "task.complete", {"task_id": self.refs["a"]["task_id"]})
        evenement = self.audit.events[-1]
        self.assertEqual(resultat.audit_id, evenement["id"])
        self.assertEqual((self.espaces["b"], "proprio-b", "task.complete", "rejected"),
                         (evenement["workspace_id"], evenement["actor"], evenement["action"],
                          evenement["payload"]["status"]))


if __name__ == "__main__":
    unittest.main()
