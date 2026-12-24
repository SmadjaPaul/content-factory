"""Voix off (PLT-1083). La synthèse réelle exige ``CF_VOIX_MODELES`` et l'extra ``voix``."""

import importlib.util
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from content_factory import voix
from content_factory.errors import ContentFactoryError, InvalidRequest
from content_factory.identity import AgentPrincipal
from tests.test_atelier import FUTUR, Cas

REEL = bool(os.environ.get("CF_VOIX_MODELES")) and importlib.util.find_spec("kokoro_onnx") is not None


class VoixOff(Cas):
    def environnement(self, **valeurs):
        return mock.patch.dict(os.environ, {"CF_VOIX_MODELES": "", **valeurs})

    def test_modele_absent_puis_altere(self):
        with self.environnement():
            with self.assertRaisesRegex(ContentFactoryError, "CF_VOIX_MODELES est absente"):
                self.alice.creer_voix_off("Bonjour")
        with self.environnement(CF_VOIX_MODELES=str(self.tmp)):
            with self.assertRaisesRegex(ContentFactoryError, "absent de CF_VOIX_MODELES"):
                self.alice.creer_voix_off("Bonjour")
            for nom in voix.FICHIERS:
                (self.tmp / nom).write_bytes(b"autre modele")
            with self.assertRaisesRegex(ContentFactoryError, "SHA-256") as refus:
                self.alice.creer_voix_off("Bonjour")
            self.assertNotIn(str(self.tmp), str(refus.exception))

    def test_entrees_refusees(self):
        for attendu, arguments in (("obligatoire", {"texte": " "}),
                                   ("trop long", {"texte": "a" * (voix.TEXTE_MAX + 1)}),
                                   ("voix inconnue", {"texte": "a", "voix": "autre"}),
                                   ("vitesse", {"texte": "a", "vitesse": 3}),
                                   ("vitesse", {"texte": "a", "vitesse": True})):
            with self.subTest(attendu), self.assertRaisesRegex(InvalidRequest, attendu):
                self.alice.creer_voix_off(**arguments)

    def test_agent_sans_le_droit(self):
        delegation = self.alice.deleguer("agent-lecteur", expire_le=FUTUR, permissions=("edit.version.commit",))
        with self.assertRaises(ContentFactoryError) as refus:
            self.atelier(AgentPrincipal("agent-lecteur", scopes=("edit.version.commit",),
                                        delegation_id=delegation)).creer_voix_off("Bonjour")
        self.assertNotIn("CF_VOIX_MODELES", str(refus.exception))


@unittest.skipUnless(REEL, "modèle de voix ou extra « voix » absent")
class VoixReelle(unittest.TestCase):
    def test_synthese(self):
        with tempfile.TemporaryDirectory() as dossier:
            sortie = Path(dossier) / "v.wav"
            self.assertEqual(voix.synthetiser("Bonjour à toutes et à tous.", "ff_siwis", 1.0, sortie,
                                              voix.modeles()), "")
            with wave.open(str(sortie)) as son:
                self.assertGreater(son.getnframes() / son.getframerate(), 0.5)
