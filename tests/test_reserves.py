"""Réserves de la relecture de #14 : approbation, appartenance, références d'objets (PRD-212)."""

import copy
import unittest

from content_factory.entities import new_id
from content_factory.identity import HumanPrincipal
from tests.helpers import montage
from tests.test_delegation import CHARGE, DOCUMENT, Base


class Parcours(Base):
    """Une production en étape « edit », plus un asset propre à chaque workspace."""

    def setUp(self):
        super().setUp()
        self.avancer("ingest", "analysis", "edit")
        self.chez_zoe = montage(self.state, self.autre, new_id("Production"), DOCUMENT)

    def avancer(self, *etapes):
        for etape in etapes:
            self.ok("alice", "production.transition", {"production_id": self.production, "to_stage": etape})

    def document(self):
        return montage(self.state, self.espace, self.production, DOCUMENT)

    def deposer(self):
        return self.ok("alice", "edit.version.commit", {
            "production_id": self.production, "document": self.document()})["edit_version_id"]

    def decider(self, version, decision="approved"):
        self.ok("carol", "approval.decide", {
            "production_id": self.production, "edit_version_id": version, "decision": decision})


class TestApprobationExigee(Parcours):
    """R3 : ni « approved » ni « published » sans approbation humaine en vigueur."""

    def vers(self, etape):
        return {"production_id": self.production, "to_stage": etape}

    def forcer(self, etape):
        self.state.put("Production", dict(self.state.get("Production", self.production), stage=etape))

    def test_aucune_des_deux_etapes_sans_approbation(self):
        self.deposer()
        for depart, etape in (("review", "approved"), ("approved", "published")):
            with self.subTest(etape=etape):
                self.forcer(depart)
                self.refuse("aucune approbation", "alice", "production.transition", self.vers(etape))

    def test_aucune_des_deux_etapes_sans_version_de_montage(self):
        for depart, etape in (("review", "approved"), ("approved", "published")):
            with self.subTest(etape=etape):
                self.forcer(depart)
                self.refuse("aucune version de montage", "alice", "production.transition", self.vers(etape))

    def test_l_approbation_d_une_version_depassee_ne_vaut_pas(self):
        self.decider(self.deposer())
        self.deposer()
        for depart, etape in (("review", "approved"), ("approved", "published")):
            with self.subTest(etape=etape):
                self.forcer(depart)
                self.refuse("aucune approbation", "alice", "production.transition", self.vers(etape))

    def test_la_derniere_decision_l_emporte(self):
        self.imposer_approbation()
        version = self.deposer()
        publication = self.ok("alice", "publication.enqueue", {
            **CHARGE["publication"], "production_id": self.production, "edit_version_id": version})["publication_id"]
        for decision in ("rejected", "changes_requested"):
            self.decider(version)
            self.decider(version, decision)
            for depart, etape in (("review", "approved"), ("approved", "published")):
                with self.subTest(decision=decision, etape=etape):
                    self.forcer(depart)
                    self.refuse("aucune approbation", "alice", "production.transition", self.vers(etape))
            self.refuse("aucune approbation", "alice", "publication.publish",
                        {"production_id": self.production, "publication_id": publication})

    def test_on_ne_publie_pas_une_version_depassee(self):
        for decision in ("approved", "rejected"):
            with self.subTest(v2=decision):
                self.setUp()
                v1 = self.deposer()
                self.avancer("review")
                self.decider(v1)
                self.avancer("approved")
                publication = self.ok("alice", "publication.enqueue", {
                    **CHARGE["publication"], "production_id": self.production,
                    "edit_version_id": v1})["publication_id"]
                self.avancer("edit")
                v2 = self.deposer()
                self.avancer("review")
                self.decider(v2, decision)
                self.forcer("approved")
                self.refuse("plus la version courante", "alice", "publication.publish",
                            {"production_id": self.production, "publication_id": publication})
                self.assertEqual("draft", self.state.get("Publication", publication)["state"])

    def test_les_deux_etapes_passent_avec_une_approbation_en_vigueur(self):
        self.decider(self.deposer())
        self.avancer("review", "approved", "published")


class TestIdentifiantNonTextuel(Parcours):
    def test_un_production_id_non_textuel_est_refuse_proprement(self):
        for valeur in (5, True, [self.production], {"id": self.production}):
            charge = {"production_id": valeur, "to_stage": "review"}
            for acteur, motif in (("alice", "inconnu dans ce workspace"), ("zoe", "aucun rôle")):
                with self.subTest(valeur=valeur, acteur=acteur):
                    self.refuse(motif, acteur, "production.transition", charge)


class TestAppartenanceDAbord(Parcours):
    """R2 : un non-membre ne lit pas, ne réserve pas une clé et n'écrit pas dans l'audit."""

    def test_un_non_membre_ne_distingue_pas_une_cle_utilisee(self):
        self.ok("alice", "task.enqueue", self.tache, cle="prise")
        erreurs = {self.refuse("aucun rôle", "zoe", "task.enqueue", self.tache, cle=cle).error
                   for cle in ("prise", "libre")}
        self.assertEqual(1, len(erreurs))

    def test_un_non_membre_ne_reserve_pas_une_cle(self):
        self.refuse("aucun rôle", "zoe", "production.create", CHARGE["production"], cle="k")
        self.assertFalse(self.envoyer("alice", "task.enqueue", self.tache, cle="k").replayed)

    def test_un_etranger_n_ecrit_rien_dans_l_audit_du_workspace(self):
        delegation = self.deleguer("task.enqueue", agent="worker@agent")
        avant = copy.deepcopy(self.audit.events)
        etrangers = (("aucun rôle", HumanPrincipal(subject="zoe"), {}),
                     ("n'est pas le principal", HumanPrincipal(subject="zoe"), {"acteur": "alice"}),
                     ("aucune délégation", self.hermes(), {}), ("aucune délégation", self.hermes(delegation), {}))
        for motif, principal, options in etrangers:
            with self.subTest(motif=motif, principal=principal.subject):
                self.refuse(motif, principal, "task.enqueue", self.tache, **options)
                self.assertEqual(avant, self.audit.events)
                self.assertEqual(principal.subject, self.bus.denied.events[-1]["actor"])

    def test_le_refus_d_un_membre_reste_dans_l_audit_du_workspace(self):
        delegation = self.deleguer("task.enqueue", duree=1)
        self.maintenant += 10
        for motif, principal in (("non autorisé", "carol"), ("expirée", self.hermes(delegation))):
            with self.subTest(motif=motif):
                refus = self.refuse(motif, principal, "task.enqueue", self.tache)
                self.assertEqual(refus.audit_id, self.audit.events[-1]["id"])


class TestReferencesInternes(Parcours):
    """R1 : aucune référence d'asset ou d'objet ne sort du workspace."""

    def depot(self, document):
        return {"production_id": self.production, "document": document}

    def meme_refus(self, kind, etrangere, absente, noms):
        """Refus identique, au nom de la référence près."""
        erreurs = {self.refuse("inconnu dans ce workspace", "alice", kind, charge).error.replace(nom, "REF")
                   for charge, nom in zip((etrangere, absente), noms)}
        self.assertEqual(1, len(erreurs))

    def test_un_asset_etranger_dans_le_document_est_refuse_comme_un_absent(self):
        etranger, absent = self.chez_zoe["sources"][0]["media_asset_id"], new_id("MediaAsset")
        documents = []
        for asset in (etranger, absent):
            document = self.document()
            document["sources"][0]["media_asset_id"] = asset
            documents.append(self.depot(document))
        self.meme_refus("edit.version.commit", *documents, (etranger, absent))

    def test_un_objet_etranger_sous_un_asset_du_workspace_est_refuse(self):
        etranger = self.chez_zoe["sources"][0]["object_ref"]["key"]
        absent = f"originals/{self.espace}/jamais-depose"
        documents = []
        for cle in (etranger, absent):
            document = self.document()
            document["sources"][0]["object_ref"]["key"] = cle
            documents.append(self.depot(document))
        self.meme_refus("edit.version.commit", *documents, (etranger, absent))
        document = self.document()
        document["sources"][0]["object_ref"]["bucket"] = "autre-bucket"
        self.refuse("inconnu dans ce workspace", "alice", "edit.version.commit", self.depot(document))

    def test_un_overlay_ou_une_production_etrangere_est_refuse(self):
        document = self.document()
        overlay = next(p for p in document["tracks"] if p["kind"] == "overlay")["elements"][0]
        overlay["object_ref"] = dict(self.chez_zoe["sources"][0]["object_ref"])
        self.refuse("object_ref inconnu", "alice", "edit.version.commit", self.depot(document))
        overlay["object_ref"] = {"key": 3}
        self.refuse("bucket et key", "alice", "edit.version.commit", self.depot(document))
        self.refuse("document.production_id inconnu", "alice", "edit.version.commit",
                    self.depot({**self.document(), "production_id": self.chez_zoe["production_id"]}))

    def test_une_rendition_de_l_asset_est_une_source_valable(self):
        document = self.document()
        proxy = {"bucket": "cf-proxies", "key": f"proxies/{self.espace}/p.mp4"}
        self.ok("alice", "rendition.register", {
            "media_asset_id": document["sources"][0]["media_asset_id"], "kind": "proxy",
            "object_ref": proxy, "sha256": "a" * 64})
        document["sources"][0]["object_ref"] = proxy
        self.ok("alice", "edit.version.commit", self.depot(document))

    def commandes_a_objet(self):
        """Les commandes qui déposent une référence d'objet, une charge par clé."""
        tache = self.ok("alice", "task.enqueue", self.tache)["task_id"]
        asset = self.document()["sources"][0]["media_asset_id"]
        return {
            "media.register": lambda ref: {
                "provenance": {"source": "upload", "sha256": "a" * 64}, "object_ref": ref,
                "media": {"duration_ms": 1000, "fps": 25, "width": 1280, "height": 720}},
            "rendition.register": lambda ref: {
                "media_asset_id": asset, "kind": "proxy", "object_ref": ref, "sha256": "a" * 64},
            "task.complete": lambda ref: {"task_id": tache, "output_refs": [ref]},
        }

    def test_une_cle_hors_du_workspace_est_refusee_partout(self):
        etranger = self.chez_zoe["sources"][0]["object_ref"]["key"]
        absent = f"originals/{self.autre}/jamais-depose"
        for kind, charge in self.commandes_a_objet().items():
            with self.subTest(kind=kind):
                self.meme_refus(kind, charge({"bucket": "b", "key": etranger}),
                                charge({"bucket": "b", "key": absent}), (etranger, absent))
                for cle in (f"renders/{self.espace}/../{self.autre}/x", f"renders/{self.espace}//x",
                            f"{self.espace}/x", f"/{self.espace}/x", f"renders/{self.espace}", "x"):
                    self.refuse("inconnu dans ce workspace", "alice", kind, charge({"bucket": "b", "key": cle}))
                for ref in ({}, {"bucket": "b"}, {"bucket": "b", "key": 1}, "x"):
                    self.refuse("bucket et key", "alice", kind, charge(ref))
                self.ok("alice", kind, charge({"bucket": "b", "key": f"renders/{self.espace}/x.mp4"}))

    def test_output_refs_doit_etre_une_liste(self):
        tache = self.ok("alice", "task.enqueue", self.tache)["task_id"]
        self.refuse("liste de références", "alice", "task.complete", {"task_id": tache, "output_refs": {"key": "x"}})


if __name__ == "__main__":
    unittest.main()
