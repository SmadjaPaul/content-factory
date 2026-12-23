"""Dates des mots par alignement forcé, en option (PRD-210).

L'aligneur replace dans le son les mots déjà transcrits : il ne change ni le
texte, ni leur nombre, ni leur ordre. Il est remplaçable (:class:`Aligneur`) ;
FuseAlign (Apache-2.0, portage C++/ggml) est le seul fourni. Un mot qu'il ne
trouve pas garde sa date Whisper ; un mot peu sûr est marqué ``douteux`` pour
être signalé, jamais redaté au hasard.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Optional, Protocol, Sequence

from . import audio
from .base import ErreurMoteur

PRESENCE_MIN = 0.5


class Placement(NamedTuple):
    intervalle: Optional[tuple[float, float]]  # secondes ; `None` : mot non placé
    presence: float  # probabilité que le mot soit dans le son


class Aligneur(Protocol):
    def placer(self, son: Path, mots: Sequence[Mapping[str, Any]], travail: Path) -> list[Placement]:
        """Un placement par mot, dans l'ordre. `son` : WAV mono 16 kHz."""


class FuseAlign:
    """`fusealign-cli` ; `lancer(commande, verrou=True)` l'exécute."""

    def __init__(self, programme: str, modele: str, lancer: Callable[..., Any]) -> None:
        self.programme, self.modele, self.lancer = programme, modele, lancer

    def placer(self, son: Path, mots: Sequence[Mapping[str, Any]], travail: Path) -> list[Placement]:
        # Le programme refuse les espaces dans un mot (« mot ? » en français).
        textes = ["".join(mot["texte"].split()) for mot in mots]
        demande = {"clip_id": "source", "audio": str(son), "words": textes,
                   "anchors": [{"word": t, "start": m["debut_ms"] / 1000, "end": m["fin_ms"] / 1000}
                               for t, m in zip(textes, mots)]}
        entree, reponse = travail / "alignement.jsonl", travail / "alignement-rendu.jsonl"
        entree.write_text(json.dumps(demande, ensure_ascii=False) + "\n", "utf-8")
        self.lancer([self.programme, "-m", self.modele, "--batch", str(entree), "-o", str(reponse),
                     "-t", "4"], verrou=True)
        try:
            rendu = json.loads(reponse.read_text("utf-8"))
            places = [Placement(None if i is None else (float(i[0]), float(i[1])), float(p))
                      for i, p in zip(rendu["intervals"], rendu["presence"], strict=True)]
        except (OSError, ValueError, KeyError, TypeError, IndexError) as erreur:
            raise ErreurMoteur(f"alignement illisible : {type(erreur).__name__} {erreur}") from None
        if len(places) != len(mots):
            raise ErreurMoteur(f"alignement incomplet : {len(places)} mots au lieu de {len(mots)}")
        return places


def appliquer(mots: Sequence[Mapping[str, Any]], places: Sequence[Placement],
              duree_ms: int) -> list[dict[str, Any]]:
    """Nouvelles dates, au pas de 10 ms, sans chevauchement ; les mots restent dans l'ordre."""
    pas = audio.PAS_MS
    dates: list[dict[str, Any]] = []
    for mot, place in zip(mots, places, strict=True):
        nouveau = dict(mot)
        if place.intervalle is not None:
            debut, fin = (round(t * 1000 / pas) * pas for t in place.intervalle)
            nouveau.update(debut_ms=debut, fin_ms=fin)
        if place.intervalle is None or not place.presence >= PRESENCE_MIN:
            nouveau["douteux"] = True
        nouveau["debut_ms"] = max(0, min(nouveau["debut_ms"], duree_ms - pas))
        nouveau["fin_ms"] = max(nouveau["debut_ms"] + pas, min(nouveau["fin_ms"], duree_ms))
        dates.append(nouveau)
    for avant, apres in zip(dates, dates[1:]):
        if avant["fin_ms"] > apres["debut_ms"]:  # la frontière commune est au milieu
            milieu = (avant["fin_ms"] + apres["debut_ms"]) // (2 * pas) * pas
            frontiere = min(max(avant["debut_ms"] + pas, milieu), duree_ms - pas)
            avant["fin_ms"] = max(frontiere, avant["debut_ms"] + pas)
            apres["debut_ms"] = frontiere
            apres["fin_ms"] = max(apres["fin_ms"], frontiere + pas)
    return dates
