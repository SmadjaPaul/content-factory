"""Énergie du son : pauses, recalage des mots, parole non transcrite.

Whisper date mal les mots autour des pauses et n'écrit pas les hésitations. On
corrige avec l'énergie réelle du son : RMS par fenêtres de 10 ms sur du PCM
16 bits mono 16 kHz. Bibliothèque standard uniquement, sans E/S.
"""

from __future__ import annotations

import array
import math
import sys
from typing import Any, Mapping, Sequence

FREQUENCE = 16000
PAS_MS = 10
_PAR_FENETRE = FREQUENCE * PAS_MS // 1000
CREUX_MS = 80          # un silence plus court fait partie du mot
RACCORD_MS = 150       # un bord aussi près d'un silence est ramené sur ce silence
JONCTION_MS = 60       # recherche du creux d'énergie entre deux mots collés


def energies(pcm: bytes) -> list[float]:
    """Niveau (dBFS) de chaque fenêtre de 10 ms d'un PCM s16le mono 16 kHz."""
    echantillons = array.array("h")
    echantillons.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder == "big":
        echantillons.byteswap()
    niveaux = []
    for debut in range(0, len(echantillons), _PAR_FENETRE):
        bloc = echantillons[debut:debut + _PAR_FENETRE]
        rms = math.sqrt(sum(v * v for v in bloc) / len(bloc))
        niveaux.append(20 * math.log10(max(rms, 1.0) / 32768))
    return niveaux


def seuil(niveaux: Sequence[float]) -> float:
    """Seuil de silence adapté à l'enregistrement : au-dessus du bruit, sous la voix."""
    if not niveaux:
        return -45.0
    tries = sorted(niveaux)
    bruit, voix = tries[len(tries) // 10], tries[len(tries) * 95 // 100]
    return min(max(bruit + 8, voix - 30), voix - 10)


def silences(niveaux: Sequence[float], minimum_ms: int = CREUX_MS) -> list[tuple[int, int]]:
    """Plages (début, fin) en ms sous le seuil pendant au moins `minimum_ms`."""
    limite, plages, depart = seuil(niveaux), [], None
    for i, niveau in enumerate([*niveaux, 0.0]):
        if i < len(niveaux) and niveau < limite:
            depart = i if depart is None else depart
        elif depart is not None:
            if (i - depart) * PAS_MS >= minimum_ms:
                plages.append((depart * PAS_MS, i * PAS_MS))
            depart = None
    return plages


def _voix(creux: Sequence[tuple[int, int]], duree: int) -> list[tuple[int, int]]:
    """Complément des silences sur [0, duree]."""
    bords = [0, *[b for plage in creux for b in plage], duree]
    return [(a, b) for a, b in zip(bords[::2], bords[1::2]) if b > a]


def recaler(mots: Sequence[Mapping[str, Any]], niveaux: Sequence[float]) -> list[dict[str, Any]]:
    """Ramène début et fin de chaque mot (une source, triés) sur le son réel.

    - un mot qui enjambe une pause garde la partie parlée qu'il couvre le plus ;
    - un mot daté entièrement dans un silence est déplacé à la reprise de la voix ;
    - un bord proche d'un silence est collé à ce silence ;
    - entre deux mots collés, la jonction va au creux d'énergie le plus proche.
    Résultat sans chevauchement, chaque mot durant au moins 10 ms.
    """
    duree = len(niveaux) * PAS_MS
    voix = _voix(silences(niveaux), duree)
    resultat = [dict(mot) for mot in mots]
    if not voix:
        return resultat
    for i, mot in enumerate(resultat):
        debut, fin = mot["debut_ms"], mot["fin_ms"]
        communs = [(min(fin, b) - max(debut, a), a, b) for a, b in voix if min(fin, b) > max(debut, a)]
        if communs:
            _, a, b = max(communs)
            # On n'étire un mot que si le voisin n'occupe pas déjà ce bord.
            avant = mots[i - 1]["fin_ms"] if i else 0
            apres = mots[i + 1]["debut_ms"] if i + 1 < len(mots) else duree
            debut = a if debut <= a or (debut - a <= RACCORD_MS and avant <= a) else debut
            fin = b if fin >= b or (b - fin <= RACCORD_MS and apres >= b) else fin
        else:  # tout le mot est dans un silence : Whisper l'a daté avant la reprise
            a, b = next(((a, b) for a, b in voix if a >= debut), voix[-1])
            debut, fin = a, min(b, a + max(fin - debut, PAS_MS))
        mot["debut_ms"], mot["fin_ms"] = debut, fin
    for precedent, mot in zip(resultat, resultat[1:]):
        ecart = mot["debut_ms"] - precedent["fin_ms"]
        if ecart > 2 * JONCTION_MS:
            continue
        a = max(precedent["debut_ms"] + PAS_MS, min(precedent["fin_ms"], mot["debut_ms"]) - JONCTION_MS)
        b = min(mot["fin_ms"] - PAS_MS, max(precedent["fin_ms"], mot["debut_ms"]) + JONCTION_MS)
        if ecart > 0 and any(niveaux[j] < seuil(niveaux)
                             for j in range(precedent["fin_ms"] // PAS_MS, mot["debut_ms"] // PAS_MS)):
            continue  # un vrai silence les sépare déjà
        if b > a:
            creux = min(range(a // PAS_MS, min(b // PAS_MS + 1, len(niveaux))), key=niveaux.__getitem__)
            precedent["fin_ms"] = mot["debut_ms"] = creux * PAS_MS
    fin_precedente = 0
    for mot in resultat:
        mot["debut_ms"] = max(mot["debut_ms"], fin_precedente)
        mot["fin_ms"] = max(mot["fin_ms"], mot["debut_ms"] + PAS_MS)
        fin_precedente = mot["fin_ms"]
    return resultat


def parole_non_transcrite(mots: Sequence[Mapping[str, Any]], niveaux: Sequence[float],
                          minimum_ms: int = 200, marge_ms: int = 80) -> list[dict[str, int]]:
    """Zones audibles sans aucun mot (« euh », reprise, bruit) : ce ne sont pas des pauses."""
    couvert = sorted((m["debut_ms"] - marge_ms, m["fin_ms"] + marge_ms) for m in mots)
    zones = []
    for a, b in _voix(silences(niveaux), len(niveaux) * PAS_MS):
        for c, d in [*couvert, (b, b)]:
            if d <= a or c > b:
                continue
            if c - a >= minimum_ms:
                zones.append({"debut_ms": a, "fin_ms": c})
            a = max(a, d)
    return zones
