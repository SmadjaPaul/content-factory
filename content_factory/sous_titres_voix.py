"""Sous-titres d'une voix off (PLT-1083). Voir ``docs/voix-off.md``.

Le texte affiché est celui que la personne a écrit. La transcription ne sert qu'à dater les mots :
les mots écrits sont mis en face des mots entendus ; ceux qui ne correspondent pas (nombres, sigles,
mot mal entendu) se partagent l'intervalle entre leurs voisins reconnus. Dates en millisecondes
depuis le début de la voix.
"""

from __future__ import annotations

import difflib
import unicodedata
from typing import Any, Mapping, Optional, Sequence

from .correction import LIGNE_MAX, SOUS_TITRE_MAX_MS, SOUS_TITRE_MIN_MS
from .errors import ContentFactoryError

#: Un silence au moins aussi long ferme le sous-titre.
PAUSE_MS = 600
#: Part minimale des mots écrits que la transcription doit reconnaître. En dessous, plus de trois mots
#: sur cinq seraient placés au jugé. Un texte qui tient sur
#: une seule ligne n'est jamais refusé : il n'y a aucune ligne à caler.
RECONNUS_MIN = 0.4
#: Temps minimal d'une unité de ``_poids`` (environ un caractère) : 25 par seconde, plus vite que la parole.
_MS_PAR_UNITE = 40
#: Temps d'affichage d'une unité d'une phrase avalée par la transcription (environ 16 par seconde).
_MS_LECTURE = 60
#: Écart minimal entre les débuts de deux lignes, si les dates sont inutilisables.
_ECART_MS = 100
_BIDI = {0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)}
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


def caractere_refuse(texte: str) -> bool:
    """Caractère de contrôle ou marque de direction : refusé à la pose comme à l'export."""
    return any(unicodedata.category(c) == "Cs" or (unicodedata.category(c) == "Cc" and c not in "\n\t")
               or ord(c) in _BIDI for c in texte)


def _nu(mot: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", mot.casefold()) if c.isalnum())


def _poids(mot: str) -> int:
    """Temps de parole relatif : un chiffre se dit en plusieurs syllabes."""
    return max(1, sum(4 if c.isdigit() else 1 for c in _nu(mot)))


def dater(ecrits: Sequence[str], entendus: Sequence[Mapping[str, Any]],
          duree_ms: Optional[int] = None) -> tuple[list[tuple[int, int]], int]:
    """``(début, fin)`` de chaque mot écrit, dans ``[0, duree_ms]``, et le nombre de mots répartis.

    ``entendus`` : mots transcrits (``texte``, ``debut_ms``, ``fin_ms``). ``duree_ms`` : durée réelle
    de la voix (sinon la fin du dernier mot entendu). Lève si moins de ``RECONNUS_MIN`` des mots écrits
    sont reconnus.
    """
    if duree_ms is None:
        duree_ms = entendus[-1]["fin_ms"]

    def borner(ms: int) -> int:
        return max(0, min(ms, duree_ms))

    suite = difflib.SequenceMatcher(None, [_nu(m) for m in ecrits], [_nu(m["texte"]) for m in entendus],
                                    autojunk=False)
    connues: list[Any] = [None] * len(ecrits)
    entendu_en_face: dict[int, int] = {}  # premier mot d'un trou -> début de ce qui a été entendu à sa place
    for sorte, i1, i2, j1, j2 in suite.get_opcodes():
        if sorte == "equal":
            for i, mot in zip(range(i1, i2), entendus[j1:j2]):
                connues[i] = (borner(mot["debut_ms"]), borner(mot["fin_ms"]))
        elif i1 < i2 and j1 < j2:
            entendu_en_face[i1] = borner(entendus[j1]["debut_ms"])
    reconnus = sum(d is not None for d in connues)
    if reconnus < RECONNUS_MIN * len(ecrits) and len(" ".join(ecrits)) > LIGNE_MAX:
        raise ContentFactoryError(
            f"reconnaissance trop faible pour dater les sous-titres ({reconnus} mots reconnus sur "
            f"{len(ecrits)}) : le montage est inchangé. Récrire le texte (nombres et sigles en toutes "
            "lettres), rappeler creer_voix_off, ou poser la voix sans sous_titres")

    dates: list[tuple[int, int]] = []
    repartis: set[int] = set()  # rangs : un voisin repris n'est compté qu'une fois
    i, fin = 0, 0
    while i < len(ecrits):
        if connues[i] is not None:
            debut = max(connues[i][0], fin)
            fin = max(connues[i][1], debut)
            dates.append((debut, fin))
            i += 1
            continue
        i1, i2 = i, i + 1
        while i2 < len(ecrits) and connues[i2] is None:
            i2 += 1
        depart = entendu_en_face.get(i1)
        # La place entre les voisins reconnus, jusqu'à la fin réelle de la voix pour les derniers mots.
        # Trop étroite pour plus d'une ligne de mots (transcription tronquée), elle prend les voisins avec
        # elle. Quelques mots avalés ou entendus autrement gardent les instants entendus : whisper serre les
        # mots d'une phrase, les voisins sont souvent de l'autre côté d'un silence.
        while True:
            debut = dates[i1 - 1][1] if i1 else 0
            if depart is not None:
                debut = max(debut, depart)
            limite = max(connues[i2][0] if i2 < len(ecrits) else duree_ms, debut)
            total = sum(map(_poids, ecrits[i1:i2]))
            if total <= LIGNE_MAX or limite - debut >= total * _MS_PAR_UNITE or (i1 == 0 and i2 == len(ecrits)):
                break
            depart = None
            if i1:
                i1 -= 1
                dates.pop()
            if i2 < len(ecrits):
                i2 += 1
                while i2 < len(ecrits) and connues[i2] is None:
                    i2 += 1
        # Une phrase courte avalée entre voisins collés : le temps de la lire, pris sur la suite. Un mot
        # seul ne décale rien (les décalages s'ajouteraient d'un trou à l'autre).
        if depart is None and i2 - i1 > 1 and total <= LIGNE_MAX and limite - debut < total * _MS_PAR_UNITE:
            limite = max(limite, min(duree_ms, debut + total * _MS_LECTURE))
        fait = 0
        for mot in ecrits[i1:i2]:
            avant = debut + (limite - debut) * fait // total
            fait += _poids(mot)
            dates.append((avant, debut + (limite - debut) * fait // total))
        repartis.update(range(i1, i2))
        i, fin = i2, limite
    return dates, len(repartis)


def sous_titres(ecrits: Sequence[str], dates: Sequence[tuple[int, int]], duree_ms: int) -> list[dict[str, Any]]:
    """Lignes d'au plus ``LIGNE_MAX`` caractères, coupées aux fins de phrase et aux pauses.

    Quelles que soient les dates : aucune ligne plus longue, aucun chevauchement, rien après ``duree_ms``.
    """
    morceaux: list[tuple[str, int, int]] = []  # un mot plus long qu'une ligne est coupé
    for mot, (debut, fin) in zip(ecrits, dates):
        n = -(-len(mot) // LIGNE_MAX)
        morceaux += [(mot[k * LIGNE_MAX:(k + 1) * LIGNE_MAX], debut + (fin - debut) * k // n,
                      debut + (fin - debut) * (k + 1) // n) for k in range(n)]
    blocs: list[list[Any]] = []  # [début, fin, texte]
    for mot, debut, fin in morceaux:
        courant = blocs[-1] if blocs else None
        if courant and len(f"{courant[2]} {mot}") <= LIGNE_MAX and (debut <= courant[0] or (
                not courant[2].endswith((".", "!", "?", "…"))
                and debut - courant[1] < PAUSE_MS and fin - courant[0] <= SOUS_TITRE_MAX_MS)):
            courant[1], courant[2] = max(courant[1], fin), f"{courant[2]} {mot}"
        else:
            blocs.append([debut, fin, mot])
    ecart = max(1, min(_ECART_MS, duree_ms // max(1, len(blocs))))
    debuts: list[int] = []
    for bloc in blocs:
        debuts.append(max(bloc[0], debuts[-1] + ecart if debuts else 0))
    limite = duree_ms
    for rang in reversed(range(len(debuts))):  # les dernières lignes restent avant la fin du son
        debuts[rang] = max(0, min(debuts[rang], limite - ecart))
        limite = debuts[rang]
    rendu = []
    for rang, (bloc, debut) in enumerate(zip(blocs, debuts)):
        suivant = debuts[rang + 1] if rang + 1 < len(debuts) else duree_ms
        sortie = max(bloc[1], debut + SOUS_TITRE_MIN_MS)
        rendu.append({"in_ms": debut, "out_ms": max(debut + 1, min(sortie, suivant, duree_ms)), "text": bloc[2]})
    return rendu
