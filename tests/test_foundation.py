"""Tests du socle : stockage objet local, métadonnées seules, ffprobe, rétention."""

import hashlib
import os
import unittest
from pathlib import Path

from content_factory.errors import InvalidRequest, NotFound
from content_factory.media import parse_probe
from content_factory.retention import RetentionService
from content_factory.storage import safe_name
from content_factory.store import MemoryMetadataStore

from .helpers import StorageCase, make_settings

SCHEMA = Path(__file__).resolve().parents[1] / "content_factory" / "schema.sql"
RUSH_5_MINUTES = {
    "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920,
                 "height": 1080, "avg_frame_rate": "25/1"}],
    "format": {"duration": "300.000000", "format_name": "mov,mp4,m4a"},
}


class LocalObjectStoreTests(StorageCase):
    """Clés d'objets : lecture, listage, refus des chemins dangereux."""

    def test_put_open_stat_delete(self) -> None:
        key = "originals/ws/asset/rush.mov"
        stat = self.objects.put(key, b"payload", content_type="video/quicktime")
        self.assertEqual((stat.size, stat.sha256), (7, hashlib.sha256(b"payload").hexdigest()))
        with self.objects.open(key) as handle:
            self.assertEqual(handle.read(), b"payload")
        self.assertEqual(self.objects.stat(key).content_type, "video/quicktime")
        self.objects.delete(key)
        with self.assertRaises(NotFound):
            self.objects.stat(key)

    def test_cle_non_sure_refusee(self) -> None:
        with self.assertRaises(InvalidRequest):
            self.objects.put("../evasion.mov", b"x")
        with self.assertRaises(InvalidRequest):
            self.objects.put("/absolu.mov", b"x")

    def test_nom_de_fichier_assaini(self) -> None:
        self.assertEqual(safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(safe_name(""), "media")


class MetadataOnlyTests(unittest.TestCase):
    """Pas de média binaire en base : au niveau du magasin et du schéma."""

    def test_le_magasin_refuse_un_moctet_de_media(self) -> None:
        store = MemoryMetadataStore()
        with self.assertRaises(InvalidRequest):
            store.insert("assets", {"id": "asset-1", "blob": b"octets"})

    def test_le_schema_sql_ne_contient_aucune_colonne_binaire(self) -> None:
        schema = SCHEMA.read_text(encoding="utf-8").lower()
        for forbidden in ("bytea", "blob", "binary", "large object"):
            self.assertNotIn(forbidden, schema)
        self.assertRegex(schema, r"storage_key\s+text not null")
        self.assertRegex(schema, r"provenance\s+jsonb")

    def test_metadonnees_ffprobe_d_un_rush_de_cinq_minutes(self) -> None:
        info = parse_probe(RUSH_5_MINUTES)
        self.assertEqual((info.duration_ms, info.codec, info.fps), (300_000, "h264", 25.0))
        self.assertEqual((info.width, info.height), (1920, 1080))

    def test_metadonnees_ffprobe_d_un_audio_seul(self) -> None:
        info = parse_probe({
            "streams": [{"codec_type": "audio", "codec_name": "pcm_s16be",
                         "avg_frame_rate": "0/0"}],
            "format": {"duration": "2.500000", "format_name": "aiff"}})
        self.assertEqual((info.duration_ms, info.container), (2_500, "aiff"))
        self.assertEqual((info.codec, info.width, info.height, info.fps), ("", 0, 0, 0.0))


class RetentionTests(StorageCase):
    """Purge des temporaires périmés et abandon des sessions mortes."""

    def setUp(self) -> None:
        super().setUp()
        self.settings = make_settings(self.tmp_path, temp_retention_hours=1)
        self.service = RetentionService(store=self.store, objects=self.objects,
                                        settings=self.settings, clock=self.clock)

    def test_purge_des_temporaires_perimes_seulement(self) -> None:
        ancien = self.objects.put("tmp/session-1/part-00001", b"vieux")
        recent = self.objects.put("tmp/session-2/part-00001", b"recent")
        perime = self.clock.now - 7200
        os.utime(self.tmp_path / "objects" / ancien.key, (perime, perime))

        self.assertEqual(self.service.purge_temporaries()["objects_deleted"], 1)
        self.assertEqual([stat.key for stat in self.objects.list("tmp/")], [recent.key])

    def test_session_abandonnee_apres_echec(self) -> None:
        self.store.insert("upload_sessions", {
            "id": "session-1", "workspace_id": "ws-1", "production_id": None,
            "filename": "rush.mov", "declared_size": 10, "declared_sha256": None,
            "mime_type": None, "status": "failed", "received_bytes": 0, "parts": [],
            "actor_subject": "alice@example.org", "asset_id": None, "error": "réseau",
            "created_at": self.clock.now - 7200, "updated_at": self.clock.now - 7200,
        })
        self.assertEqual(self.service.purge_temporaries()["sessions_aborted"], 1)
        self.assertEqual(self.store.get("upload_sessions", "session-1")["status"], "aborted")


if __name__ == "__main__":
    unittest.main()
