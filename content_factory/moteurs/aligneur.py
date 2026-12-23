"""Dates des mots par alignement forcé, en option (PRD-210).

L'aligneur replace dans le son les mots déjà transcrits : il ne change ni le
texte, ni leur nombre, ni leur ordre. Il est remplaçable (:class:`Aligneur`) ;
FuseAlign (Apache-2.0, portage C++/ggml) est le seul fourni. Un mot qu'il ne
trouve pas garde sa date Whisper ; un mot peu sûr est marqué ``douteux`` pour
être signalé, jamais redaté au hasard.
"""

from __future__ import annotations

import bisect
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


def appliquer(mots: Sequence[Mapping[str, Any]], places: Sequence[Placement], duree_ms: int,
              silences: Sequence[tuple[int, int]] = ()) -> list[dict[str, Any]]:
    """Nouvelles dates au pas de 10 ms : mots dans l'ordre, sans chevauchement, dans le son.

    Un mot non placé, ou placé hors de l'ordre des autres, garde sa date Whisper
    ramenée entre ses voisins sûrs : il n'entraîne pas ceux-ci. Il est ``douteux``,
    comme un mot de faible présence ou dont le milieu tombe dans un silence.
    """
    pas = audio.PAS_MS
    total = duree_ms // pas
    if len(mots) != len(places) or len(mots) > total:
        raise ErreurMoteur(f"alignement impossible : {len(places)} placements, {len(mots)} mots, {duree_ms} ms")
    dates = [None if p.intervalle is None else [round(t * 1000 / pas) for t in p.intervalle] for p in places]
    surs = _en_ordre([None if d is None else d[0] + d[1] for d in dates])
    bornes, limite = [], total  # début du prochain mot sûr
    for i in reversed(range(len(mots))):
        bornes.append(limite)
        if i in surs:
            limite = dates[i][0]
    fin_sure = 0
    for i, (mot, limite) in enumerate(zip(mots, reversed(bornes))):
        if i in surs:
            fin_sure = dates[i][1]
        else:
            dates[i] = [max(fin_sure, min(round(mot[c] / pas), limite)) for c in ("debut_ms", "fin_ms")]
    for i, date in enumerate(dates):  # au moins un pas, dans le son
        debut = max(0, min(date[0], total - 1))
        dates[i] = [debut, max(debut + 1, min(date[1], total))]
    for avant, apres in zip(dates, dates[1:]):
        if avant[1] > apres[0]:  # la frontière commune est au milieu
            frontiere = max(avant[0] + 1, (avant[1] + apres[0]) // 2)
            avant[1] = apres[0] = frontiere
            apres[1] = max(apres[1], frontiere + 1)
    limite = total
    for date in reversed(dates):  # ce qui déborde à la fin est repoussé vers l'avant
        date[1] = min(date[1], limite)
        date[0] = limite = min(date[0], date[1] - 1)
    rendu = []
    for i, (mot, place, (debut, fin)) in enumerate(zip(mots, places, dates)):
        nouveau = {**mot, "debut_ms": debut * pas, "fin_ms": fin * pas}
        milieu = (nouveau["debut_ms"] + nouveau["fin_ms"]) / 2
        if i not in surs or not place.presence >= PRESENCE_MIN or any(a < milieu < b for a, b in silences):
            nouveau["douteux"] = True
        rendu.append(nouveau)
    return rendu


def _en_ordre(milieux: Sequence[Optional[int]]) -> set[int]:
    """Rangs de la plus longue suite de milieux croissants (les `None` sont ignorés)."""
    cles: list[int] = []  # plus petit dernier milieu de chaque longueur
    rangs: list[int] = []
    precedent: dict[int, Optional[int]] = {}
    for i, milieu in enumerate(milieux):
        if milieu is None:
            continue
        n = bisect.bisect_right(cles, milieu)
        precedent[i] = rangs[n - 1] if n else None
        cles[n:n + 1], rangs[n:n + 1] = [milieu], [i]
    suite, i = set(), rangs[-1] if rangs else None
    while i is not None:
        suite.add(i)
        i = precedent[i]
    return suite
