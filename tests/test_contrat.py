"""Schémas versionnés et contrat de montage (PRD-208).

Les fixtures de ``tests/fixtures/v1/`` décrivent une vidéo de cinq minutes :
elles doivent valider contre les schémas versionnés, produire une empreinte
reproductible et refuser toute entité non conforme.
"""

import json
import unittest
from pathlib import Path

from content_factory.canonical import digest
from content_factory.edit import EDIT_DOCUMENT_SCHEMA_VERSION, parse_timecode, validate_edit_document
from content_factory.entities import check_no_binary, make_entity, new_id, utcnow_iso
from content_factory.errors import InvalidEntity
from content_factory.schema import load_schema, validate_instance

FIXTURES = Path(__file__).parent / "fixtures" / "v1"

#: Fixture d'entité -> entité du schéma versionné.
ENTITES = {
    "production": "Production", "media-asset": "MediaAsset",
    "review-comment": "ReviewComment", "approval": "Approval",
    "publication": "Publication", "audit-event": "AuditEvent",
}


def fixture(nom: str) -> dict:
    """Charge une fixture de la version v1."""
    return json.loads((FIXTURES / f"{nom}-5min.json").read_text(encoding="utf-8"))


class TestSchemasVersionnes(unittest.TestCase):
    def test_les_fixtures_valident_leur_schema(self):
        entites = load_schema("entities.schema.json")
        for nom, kind in ENTITES.items():
            with self.subTest(nom=nom):
                self.assertEqual([], validate_instance(fixture(nom), {"$ref": f"#/$defs/{kind}"}, root=entites))

    def test_le_document_de_montage_valide(self):
        document = fixture("edit-document")
        self.assertEqual(EDIT_DOCUMENT_SCHEMA_VERSION, document["schema_version"])
        self.assertEqual([], validate_edit_document(document))

    def test_une_entite_hors_contrat_est_refusee(self):
        with self.assertRaises(InvalidEntity):
            make_entity("Production", id=new_id("Production"), workspace_id="ws_" + "0" * 32,
                        title="Hors contrat", stage="draft", target_ratio="9:16",
                        target_duration_ms=300000, created_at=utcnow_iso(),
                        updated_at=utcnow_iso(), champ_inconnu=1)

    def test_aucun_media_binaire_en_base(self):
        with self.assertRaises(InvalidEntity):
            check_no_binary({"object_ref": {"bucket": "b", "key": "k"}, "data": b"octets"})


class TestContratDeMontage(unittest.TestCase):
    def test_une_pause_mal_typee_est_une_erreur_de_validation(self):
        document = fixture("edit-document")
        next(p for p in document["tracks"] if p.get("clips"))["clips"][0]["pause_avant_ms"] = "600"
        self.assertTrue(any("pause_avant_ms" in e for e in validate_edit_document(document)))

    def test_les_fixtures_produisent_la_meme_empreinte(self):
        version = fixture("edit-version")
        self.assertEqual(digest(version["document"]), version["digest"])
        self.assertEqual(digest(fixture("edit-document")), version["digest"])

    def test_un_timecode_incoherent_est_signale(self):
        document = fixture("edit-document")
        document["tracks"][0]["clips"][0]["in_timecode"] = "00:00:01:00"
        self.assertTrue(validate_edit_document(document))

    def test_un_cheque_vide_est_signale(self):
        document = fixture("edit-document")
        document["tracks"][0]["clips"][0]["out_ms"] = document["tracks"][0]["clips"][0]["in_ms"]
        self.assertTrue(validate_edit_document(document))

    def test_un_timecode_illisible_est_rejete(self):
        self.assertIsNone(parse_timecode("00:70:00:00"))
        self.assertIsNone(parse_timecode("pas un timecode"))
        self.assertEqual(90, parse_timecode("00:00:03:00"))
