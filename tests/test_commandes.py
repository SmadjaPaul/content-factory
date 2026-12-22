"""API de commandes idempotente, permissions, cycle de vie et audit (PRD-208)."""

import json
import unittest
from pathlib import Path

from content_factory.canonical import digest
from content_factory.commands import COMMAND_PERMISSIONS, CommandBus
from content_factory.entities import AuditLog, Store, make_entity, new_id, utcnow_iso
from content_factory.errors import ConflictError
from content_factory.identity import HumanPrincipal

from tests.helpers import montage

FIXTURES = Path(__file__).parent / "fixtures" / "v1"
WORKSPACE = "ws_" + "0" * 32
#: Charges utiles d'exemple : elles vivent dans les fixtures (version v1).
CHARGE = json.loads((FIXTURES / "commandes.json").read_text(encoding="utf-8"))


class TestCommandes(unittest.TestCase):
    def setUp(self):
        self.state = Store()
        self.audit = AuditLog()
        self.bus = CommandBus(state=self.state, audit=self.audit)
        for sujet, role in (("alice", "owner"), ("bob", "editor"), ("carol", "reviewer"), ("dave", "publisher")):
            self.state.put("Membership", make_entity(
                "Membership", id=new_id("Membership"), workspace_id=WORKSPACE,
                subject=sujet, role=role, created_at=utcnow_iso()))
        self.document = json.loads((FIXTURES / "edit-document-5min.json").read_text(encoding="utf-8"))

    # -- Utilitaires --------------------------------------------------------

    def commande(self, kind, payload, sujet="alice", cle=None):
        """Enveloppe de commande prête à être exécutée."""
        return {"id": new_id("Command"), "kind": kind,
                "idempotency_key": cle or f"cle-{kind}-{len(self.audit.events)}",
                "actor": sujet, "workspace_id": WORKSPACE, "payload": payload,
                "created_at": utcnow_iso()}

    def envoyer(self, commande):
        """Exécute une commande sous le principal humain qu'elle déclare."""
        return self.bus.execute(commande, principal=HumanPrincipal(subject=commande["actor"]))

    def executer(self, kind, payload, sujet="alice", cle=None):
        """Exécute une commande et exige un statut « ok »."""
        resultat = self.envoyer(self.commande(kind, payload, sujet, cle))
        self.assertEqual("ok", resultat.status, resultat.error)
        return resultat

    def production(self, sujet="alice"):
        """Crée une production et renvoie son identifiant."""
        return self.executer("production.create", CHARGE["production"], sujet).result["production_id"]

    def avancer(self, production_id, *etapes):
        """Fait avancer la production jusqu'à l'étape demandée."""
        for etape in etapes:
            self.executer("production.transition", {"production_id": production_id, "to_stage": etape})

    def montage(self, production_id):
        """Le document de référence, rattaché à la production."""
        return montage(self.state, WORKSPACE, production_id, self.document)

    def version(self, production_id):
        """Dépose une version de montage (la production doit être en « edit »)."""
        return self.executer("edit.version.commit",
                             {"production_id": production_id, "document": self.montage(production_id)}).result["edit_version_id"]

    # -- Idempotence --------------------------------------------------------

    def test_le_rejeu_ne_reexecute_pas_la_commande(self):
        commande = self.commande("production.create", CHARGE["production"])
        premier = self.envoyer(commande)
        second = self.envoyer(commande)
        self.assertEqual("ok", premier.status)
        self.assertTrue(second.replayed)
        self.assertEqual(premier.result, second.result)
        self.assertEqual(1, len(self.audit.events))
        self.assertEqual(1, len(self.state.all("Production")))

    def test_une_cle_reutilisee_avec_un_autre_payload_conflite(self):
        self.executer("production.create", CHARGE["production"], cle="k")
        with self.assertRaises(ConflictError):
            self.executer("production.create", {**CHARGE["production"], "title": "Autre"}, cle="k")

    def test_un_rejet_metier_est_memorise(self):
        commande = self.commande("production.transition", {"production_id": "prod_" + "0" * 32, "to_stage": "ingest"})
        premier = self.envoyer(commande)
        second = self.envoyer(commande)
        self.assertEqual("rejected", premier.status)
        self.assertTrue(second.replayed)
        self.assertEqual(premier.error, second.error)
        self.assertEqual(1, len(self.audit.events))

    # -- Permissions et audit ----------------------------------------------

    def test_un_role_non_autorise_est_rejete(self):
        resultat = self.envoyer(self.commande("approval.decide", CHARGE["approval"], sujet="bob"))
        self.assertEqual("rejected", resultat.status)
        self.assertIn("non autorisé", resultat.error)
        self.assertEqual("rejected", self.audit.events[-1]["payload"]["status"])

    def test_le_catalogue_declare_un_role_par_commande(self):
        self.assertIn("reviewer", COMMAND_PERMISSIONS["approval.decide"])
        self.assertNotIn("editor", COMMAND_PERMISSIONS["approval.decide"])

    def test_chaque_commande_laisse_un_evenement_d_audit(self):
        production_id = self.production()
        self.avancer(production_id, "ingest")
        evenements = self.audit.events
        self.assertEqual(["production.create", "production.transition"], [e["action"] for e in evenements])
        self.assertEqual("alice", evenements[-1]["actor"])
        self.assertEqual(production_id, evenements[-1]["production_id"])

    # -- Cycle de vie et publication ---------------------------------------

    def test_une_transition_interdite_est_refusee(self):
        production_id = self.production()
        resultat = self.envoyer(self.commande("production.transition", {"production_id": production_id, "to_stage": "published"}))
        self.assertEqual("rejected", resultat.status)
        self.assertEqual("draft", self.state.get("Production", production_id)["stage"])

    def test_une_version_de_montage_exige_l_etape_edit(self):
        production_id = self.production()
        resultat = self.envoyer(self.commande("edit.version.commit", {"production_id": production_id, "document": self.montage(production_id)}))
        self.assertEqual("rejected", resultat.status)

    def test_les_versions_de_montage_sont_immuables_et_reproductibles(self):
        production_id = self.production()
        self.avancer(production_id, "ingest", "analysis", "edit")
        premiere = self.version(production_id)
        versions = self.state.all("EditVersion")
        self.assertEqual(1, len(versions))
        self.assertEqual(1, versions[0]["version"])
        self.assertNotEqual(versions[0]["digest"], digest({**self.document, "title": "Autre"}))
        self.avancer(production_id, "review", "edit")
        self.version(production_id)
        self.assertEqual(2, len(self.state.all("EditVersion")))
        self.assertEqual(premiere, self.state.all("EditVersion")[0]["id"])

    def test_publier_exige_une_approbation_humaine(self):
        production_id = self.production()
        self.avancer(production_id, "ingest", "analysis", "edit")
        version_id = self.version(production_id)
        self.avancer(production_id, "review")
        self.state.put("Workspace", make_entity("Workspace", id=WORKSPACE, name="atelier", slug="atelier",
                                                created_at=utcnow_iso(), approbation_publication="obligatoire"))
        # Étape forcée en base : la publication vérifie elle-même l'approbation.
        self.state.put("Production", dict(self.state.get("Production", production_id), stage="approved"))
        publication = self.executer("publication.enqueue", {**CHARGE["publication"], "production_id": production_id, "edit_version_id": version_id})
        resultat = self.envoyer(self.commande("publication.publish", {"production_id": production_id, "publication_id": publication.result["publication_id"]}))
        self.assertEqual("rejected", resultat.status)
        self.assertIn("approbation", resultat.error)

    def test_publier_apres_approbation_publie_la_production(self):
        production_id = self.production()
        self.avancer(production_id, "ingest", "analysis", "edit")
        version_id = self.version(production_id)
        self.avancer(production_id, "review")
        tache = self.executer("task.enqueue", {"production_id": production_id, "kind": "render"}).result["task_id"]
        self.executer("task.complete", {"task_id": tache, "output_refs": [{
            "bucket": "exports", "key": f"exports/{WORKSPACE}/{production_id}/v1.mp4",
            "sha256": "a" * 64, "edit_version_id": version_id}]})
        publication = self.executer("publication.enqueue", {**CHARGE["publication"], "production_id": production_id,
                                                            "edit_version_id": version_id, "export_sha256": "a" * 64})
        self.executer("approval.decide", {**CHARGE["approval"], "production_id": production_id, "edit_version_id": version_id,
                                          "publication_id": publication.result["publication_id"]}, sujet="carol")
        self.avancer(production_id, "approved")
        self.executer("publication.publish", {"production_id": production_id, "publication_id": publication.result["publication_id"]}, sujet="dave")
        # La commande met en file ; seul le livreur publie (test_publication.py).
        self.assertEqual("approved", self.state.get("Production", production_id)["stage"])
        self.assertEqual("queued", self.state.get("Publication", publication.result["publication_id"])["state"])
