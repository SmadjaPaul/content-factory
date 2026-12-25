"""Texte que Whisper invente sur de la musique ou du bruit (« Sous-titrage ST' 501 »).

Le signal est la détection de voix (VAD Silero), lue à part : la transcription reste sans VAD,
qui décalerait les dates des mots. Un texte n'est retiré que si aucune voix n'est détectée dans
tout le morceau **et** s'il est impossible (mots étirés) ou typique d'une invention : la liste
seule ne retire jamais rien. Sinon le mot reste, marqué ``douteux``. Sans E/S.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Optional, Sequence

SEUIL_VOIX = 0.3       # plus permissif que le défaut (0,5) : au moindre doute, il y a une voix
MOT_LONG_MS = 3000     # un mot dit ne dure presque jamais autant
_CONNUES = (
    r"sous titrage( st 501| societe radio canada| fr)?",
    r"sous titres (realises )?(par|para) la communaute d amara org",
    r"merci d avoir regarde( (cette|la) video)?",
)
_INVENTION = re.compile(rf"(?:(?:{'|'.join(_CONNUES)})(?: |$))+")


def voix_detectee(sortie: str) -> Optional[bool]:
    """Réponse de ``whisper-vad-speech-segments`` ; ``None`` si elle est illisible."""
    nombre = re.search(r"^Detected (\d+) speech segments", sortie, re.MULTILINE)
    return None if nombre is None else int(nombre[1]) > 0


def connue(texte: str) -> bool:
    """Le texte entier n'est fait que de phrases que Whisper invente souvent."""
    simple = unicodedata.normalize("NFKD", texte.casefold())
    simple = "".join(c for c in simple if not unicodedata.combining(c))
    return _INVENTION.fullmatch(" ".join(re.findall(r"[a-z0-9]+", simple))) is not None


def trier(mots: Sequence[Mapping[str, Any]], voix: Optional[bool]) -> tuple[list[dict[str, Any]], str]:
    """Mots d'un morceau → (mots gardés, texte écarté). ``voix`` : ``None`` si elle n'a pas été mesurée."""
    mots = [dict(m) for m in mots]
    if not mots:
        return [], ""
    texte = " ".join(m["texte"] for m in mots)
    durees = [m["fin_ms"] - m["debut_ms"] for m in mots]
    typique = connue(texte)
    if voix is False and (typique or sum(durees) > MOT_LONG_MS * len(mots)):
        return [], texte
    for mot, duree in zip(mots, durees):
        if voix is False or duree > MOT_LONG_MS or (voix is None and typique):
            mot["douteux"] = True
    return mots, ""
