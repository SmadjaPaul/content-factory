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
CREUX_MS = 200         # plus court : occlusive ou liaison, le mot continue
MOT_MIN_MS = 60
RACCORD_MS = 150       # un bord aussi près d'un silence est ramené sur ce silence
JONCTION_MS = 150      # recherche du creux d'énergie entre deux mots collés
_DB_PAR_MS = 0.05      # s'éloigner de la date de Whisper coûte : 5 dB pour 100 ms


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
    return max(min(max(bruit + 8, voix - 30), voix - 10), -70.0)  # sous -70 dBFS : silence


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


def troncons(niveaux: Sequence[float], minimum_ms: int = 15_000,
             maximum_ms: int = 28_000, queue_ms: int = 5_000) -> list[tuple[int, int]]:
    """Découpe en morceaux d'au plus 28 s, au milieu d'une pause, de préférence après 15 s.

    Sur un fichier entier, Whisper dérive de plusieurs secondes ; par morceaux,
    l'erreur reste bornée. Une pause plus tôt vaut mieux qu'une coupe dans la voix ;
    sans aucune pause, la coupe va au creux d'énergie. Le dernier morceau dure au
    moins `queue_ms`. Les morceaux sans voix sont écartés.
    """
    total, coupes = len(niveaux) * PAS_MS, [0]
    creux = silences(niveaux)
    milieux = [(a + b) // 2 for a, b in creux]
    while True:
        debut, reste = coupes[-1], total - coupes[-1]
        dans = [m for m in milieux if debut + 1000 < m <= debut + maximum_ms and total - m >= queue_ms]
        tardives = [m for m in dans if m >= debut + minimum_ms]
        if tardives:
            coupes.append(tardives[0])
        elif reste <= maximum_ms:
            break
        elif dans:
            coupes.append(dans[-1])
        else:
            fin = min(debut + maximum_ms, total - queue_ms)
            fenetres = range((debut + minimum_ms) // PAS_MS, fin // PAS_MS + 1)
            coupes.append(min(fenetres, key=niveaux.__getitem__) * PAS_MS)
    voix = _voix(creux, total)
    return [(a, b) for a, b in zip(coupes, [*coupes[1:], total]) if any(c < b and d > a for c, d in voix)]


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
    Résultat trié, sans chevauchement, borné à la durée du son. Un mot daté après
    la dernière voix se colle à sa fin s'il y reste de la place, sinon il est écarté
    (Whisper invente souvent des mots sur le silence final).
    """
    duree = len(niveaux) * PAS_MS
    voix = _voix(silences(niveaux), duree)
    resultat = [dict(mot) for mot in mots]
    if not voix:
        return []
    ecartes = set()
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
        else:  # tout le mot est dans un silence
            reprise = next(((a, b) for a, b in voix if a >= debut), None)
            a, b = reprise or voix[-1]
            occupe = max([a, *(m["fin_ms"] for k, m in enumerate(resultat[:i]) if k not in ecartes)])
            if b - occupe < MOT_MIN_MS:  # aucune place : on l'écarte plutôt que d'écraser les autres
                ecartes.add(i)
                continue
            duree_mot = max(fin - debut, MOT_MIN_MS)
            if reprise:  # Whisper l'a daté avant la reprise de la voix
                debut, fin = occupe, min(b, occupe + duree_mot)
            else:  # après la dernière voix : collé à sa fin
                debut, fin = max(occupe, b - duree_mot), b
        mot["debut_ms"], mot["fin_ms"] = debut, fin
    resultat = [mot for i, mot in enumerate(resultat) if i not in ecartes]
    for precedent, mot in zip(resultat, resultat[1:]):
        ecart = mot["debut_ms"] - precedent["fin_ms"]
        if ecart >= CREUX_MS:  # une vraie pause les sépare : déjà recalés sur elle
            continue
        a = max(precedent["debut_ms"] + MOT_MIN_MS, min(precedent["fin_ms"], mot["debut_ms"]) - JONCTION_MS)
        b = min(mot["fin_ms"] - MOT_MIN_MS, max(precedent["fin_ms"], mot["debut_ms"]) + JONCTION_MS)
        if b > a:
            date = (precedent["fin_ms"] + mot["debut_ms"]) / 2
            creux = min(range(a // PAS_MS, min(b // PAS_MS + 1, len(niveaux))),
                        key=lambda j: niveaux[j] + _DB_PAR_MS * abs(j * PAS_MS - date))
            precedent["fin_ms"] = mot["debut_ms"] = creux * PAS_MS
    for precedent, mot in zip(resultat, resultat[1:]):
        if mot["debut_ms"] >= precedent["fin_ms"]:
            continue  # chevauchement : on coupe au milieu, en laissant une durée à chacun
        plancher = precedent["debut_ms"] + MOT_MIN_MS
        milieu = (precedent["fin_ms"] + mot["debut_ms"]) // 2
        precedent["fin_ms"] = mot["debut_ms"] = max(plancher, min(milieu, mot["fin_ms"] - MOT_MIN_MS))
        mot["fin_ms"] = max(mot["fin_ms"], mot["debut_ms"] + MOT_MIN_MS)
    limite = duree  # en remontant depuis la fin : rien ne dépasse le son ni le mot suivant
    for mot in reversed(resultat):
        mot["fin_ms"] = min(mot["fin_ms"], limite)
        limite = mot["debut_ms"] = min(mot["debut_ms"], mot["fin_ms"] - PAS_MS)
    return [mot for mot in resultat if mot["debut_ms"] >= 0]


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
