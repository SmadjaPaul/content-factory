"""Sous-titres d'une voix off (PLT-1083). Voir ``docs/voix-off.md``.

Le texte affiché est celui que la personne a écrit. La transcription ne sert qu'à dater les mots :
les mots écrits sont mis en face des mots entendus ; ceux qui ne correspondent pas (nombres, sigles,
mot mal entendu) se partagent l'intervalle entre leurs voisins reconnus. Dates en millisecondes
depuis le début de la voix.
"""

from __future__ import annotations

import difflib
import unicodedata
from typing import Any, Mapping, Sequence

from .correction import LIGNE_MAX, SOUS_TITRE_MAX_MS, SOUS_TITRE_MIN_MS

#: Un silence au moins aussi long ferme le sous-titre.
PAUSE_MS = 600
_OUVRANTS = "«([“‘"


def mots_ecrits(texte: str) -> list[str]:
    """Les mots du texte ; une ponctuation isolée (« ? », « : » en français) reste avec son voisin."""
    mots: list[str] = []
    ouverture = ""
    for jeton in texte.split():
        if any(c.isalnum() for c in jeton):
            mots.append(ouverture + jeton)
            ouverture = ""
        elif jeton[0] in _OUVRANTS or not mots:
            ouverture += f"{jeton} "
        else:
            mots[-1] += f" {jeton}"
    if ouverture and mots:
        mots[-1] += f" {ouverture.strip()}"
    return mots


def _nu(mot: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", mot.casefold()) if c.isalnum())


def _poids(mot: str) -> int:
    """Temps de parole relatif : un chiffre se dit en plusieurs syllabes."""
    return max(1, sum(4 if c.isdigit() else 1 for c in _nu(mot)))


def dater(ecrits: Sequence[str], entendus: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[int, int]], int]:
    """``(début, fin)`` de chaque mot écrit et le nombre de mots datés par répartition.

    ``entendus`` : mots transcrits (``texte``, ``debut_ms``, ``fin_ms``), au moins un.
    """
    suite = difflib.SequenceMatcher(None, [_nu(m) for m in ecrits], [_nu(m["texte"]) for m in entendus],
                                    autojunk=False)
    dates: list[tuple[int, int]] = []
    repartis, fin = 0, entendus[0]["debut_ms"]
    codes = suite.get_opcodes()
    for rang, (sorte, i1, i2, j1, j2) in enumerate(codes):
        if sorte == "equal":
            for mot in entendus[j1:j2]:
                dates.append((max(mot["debut_ms"], fin), max(mot["fin_ms"], fin)))
                fin = dates[-1][1]
            continue
        if i1 == i2:  # entendu en trop : rien à afficher
            continue
        if j1 < j2:
            debut, limite = entendus[j1]["debut_ms"], entendus[j2 - 1]["fin_ms"]
        else:  # rien d'entendu en face : la place entre les voisins
            debut = fin
            limite = entendus[j1]["debut_ms"] if j1 < len(entendus) else entendus[-1]["fin_ms"]
        debut = max(debut, fin)
        limite = max(limite, debut)
        total, fait = sum(map(_poids, ecrits[i1:i2])), 0
        for mot in ecrits[i1:i2]:
            avant = debut + (limite - debut) * fait // total
            fait += _poids(mot)
            dates.append((avant, debut + (limite - debut) * fait // total))
        repartis += i2 - i1
        fin = limite
    return dates, repartis


def sous_titres(ecrits: Sequence[str], dates: Sequence[tuple[int, int]], duree_ms: int) -> list[dict[str, Any]]:
    """Lignes d'au plus ``LIGNE_MAX`` caractères, coupées aux fins de phrase et aux pauses."""
    blocs: list[list[Any]] = []  # [début, fin, texte]
    for mot, (debut, fin) in zip(ecrits, dates):
        courant = blocs[-1] if blocs else None
        if courant and (debut <= courant[0] or (
                len(f"{courant[2]} {mot}") <= LIGNE_MAX and not courant[2].endswith((".", "!", "?", "…"))
                and debut - courant[1] < PAUSE_MS and fin - courant[0] <= SOUS_TITRE_MAX_MS)):
            courant[1], courant[2] = max(courant[1], fin), f"{courant[2]} {mot}"
        else:
            blocs.append([debut, fin, mot])
    rendu = []
    for rang, (debut, fin, texte) in enumerate(blocs):
        limite = blocs[rang + 1][0] if rang + 1 < len(blocs) else duree_ms
        debut = max(0, min(debut, duree_ms - 1))
        sortie = max(fin, min(debut + SOUS_TITRE_MIN_MS, limite))
        rendu.append({"in_ms": debut, "out_ms": max(debut + 1, min(sortie, duree_ms)), "text": texte})
    return rendu
