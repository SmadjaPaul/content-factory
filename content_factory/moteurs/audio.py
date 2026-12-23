"""Énergie du son : pauses, recalage des mots, parole non transcrite.

Whisper date mal les mots autour des pauses et n'écrit pas les hésitations. On
corrige avec l'énergie réelle du son : RMS par fenêtres de 10 ms sur du PCM
16 bits mono 16 kHz. Bibliothèque standard uniquement, sans E/S.
"""

from __future__ import annotations

import array
import difflib
import math
import re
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


def borner(mots: Sequence[dict[str, Any]], niveaux: Sequence[float], minimum_ms: int = 80) -> list[dict[str, Any]]:
    """Portées d'alignement forcé → bornes de mots utilisables pour couper.

    L'alignement ne date que les instants où le modèle reconnaît les lettres ;
    chaque mot est élargi jusqu'à la pause voisine, ou jusqu'au milieu entre les
    deux mots. Aucun mot ne dure moins de `minimum_ms` quand ses voisins
    peuvent céder la place.
    """
    resultat = [dict(mot) for mot in mots]
    if not resultat:
        return resultat
    duree = len(niveaux) * PAS_MS
    creux = silences(niveaux, 60)
    resultat[0]["debut_ms"] = max(0, resultat[0]["debut_ms"] - 60)
    resultat[-1]["fin_ms"] = min(duree, resultat[-1]["fin_ms"] + 60)
    for gauche, droite in zip(resultat, resultat[1:]):
        a, b = gauche["fin_ms"], droite["debut_ms"]
        dans = [(max(x, a), min(y, b)) for x, y in creux if min(y, b) - max(x, a) >= 60]
        if dans:  # une pause : chacun va jusqu'à son bord
            fin, debut = min(dans[0][0], a + 150), max(dans[-1][1], b - 150)
        elif b - a > 300:  # de la parole non transcrite : elle n'est à personne
            fin, debut = a + 60, b - 60
        else:  # les attaques précèdent leur reconnaissance : frontière un peu avant le milieu
            fin = debut = max(a, (a + b) // 2 - 20)
        gauche["fin_ms"], droite["debut_ms"] = fin, max(fin, debut)
    for mot in resultat:
        mot["debut_ms"], mot["fin_ms"] = (min(duree, max(0, round(mot[c] / PAS_MS) * PAS_MS))
                                          for c in ("debut_ms", "fin_ms"))
    precedente = 0  # monotone, et une durée vraisemblable prise sur le voisin de droite
    for rang, mot in enumerate(resultat):
        mot["debut_ms"] = max(mot["debut_ms"], precedente)
        suivant = resultat[rang + 1] if rang + 1 < len(resultat) else None
        limite = duree if suivant is None else max(suivant["debut_ms"], suivant["fin_ms"] - minimum_ms)
        mot["fin_ms"] = max(mot["fin_ms"], min(mot["debut_ms"] + minimum_ms, limite), mot["debut_ms"] + PAS_MS)
        precedente = mot["fin_ms"]
    for mot, avant in zip(reversed(resultat), [*reversed(resultat[:-1]), None]):
        manque = minimum_ms - (mot["fin_ms"] - mot["debut_ms"])
        libre = mot["debut_ms"] - (avant["debut_ms"] + minimum_ms) if avant else mot["debut_ms"]
        if manque > 0 and libre > 0:  # sinon on prend sur le voisin de gauche
            mot["debut_ms"] -= min(manque, libre)
            if avant:
                avant["fin_ms"] = min(avant["fin_ms"], mot["debut_ms"])
    limite = duree
    for mot in reversed(resultat):
        mot["fin_ms"] = min(mot["fin_ms"], limite)
        limite = mot["debut_ms"] = min(mot["debut_ms"], mot["fin_ms"] - PAS_MS)
    return [mot for mot in resultat if mot["debut_ms"] >= 0]


def zones_suspectes(mots: Sequence[dict[str, Any]], niveaux: Sequence[float]) -> list[tuple[int, int]]:
    """Passages où la transcription a probablement avalé des paroles.

    Un mot étiré bien au-delà de ce que ses lettres demandent, ou plus d'une
    seconde de voix sans mot : Whisper n'écrit souvent qu'une fois une répétition.
    """
    creux = silences(niveaux, 100)
    zones = [(m["debut_ms"], m["fin_ms"]) for m in mots
             if m["fin_ms"] - m["debut_ms"] > max(800, 150 * len(m["texte"]) + 300)]
    for a, b in zip((m["fin_ms"] for m in mots), (m["debut_ms"] for m in mots[1:])):
        if b - a - sum(max(0, min(y, b) - max(x, a)) for x, y in creux) >= 1000:
            zones.append((a, b))
    return sorted(zones)


def mots_avales(connus: Sequence[str], ecoutes: Sequence[tuple[int, Sequence[str]]]) -> dict[int, list[str]]:
    """Paroles qu'une seconde écoute a entendues et que la première a avalées.

    `ecoutes` : la même zone réécoutée par des fenêtres différentes, chacune avec le
    rang dans `connus` du premier mot qu'elle couvre. Retourne
    ``{position dans connus: mots à y insérer}``. Un ajout n'est retenu que s'il
    répète les mots voisins, ou si deux fenêtres l'entendent à la même place.
    """
    a = [_cle(m) for m in connus]
    retenus: dict[int, list[str]] = {}
    vus: dict[tuple[int, tuple[str, ...]], int] = {}
    for depart, ecoute in ecoutes:
        b = [_cle(m) for m in ecoute]
        for nature, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a[depart:], b, autojunk=False).get_opcodes():
            i1, i2, n = i1 + depart, i2 + depart, j2 - j1
            if nature == "equal" or not n or j2 == len(b):  # le dernier mot peut être tronqué
                continue
            if nature == "insert" and j1 and b[j1:j2] in (a[max(0, i1 - n):i1], a[i1:i1 + n]):
                retenus.setdefault(i1, list(ecoute[j1:j2]))
            elif not j1 and n >= 2 and (reprise := next(
                    (m for m in range(n, 9) if i2 + m <= len(a) and a[i2 + m - n:i2 + m] == b[:j2]), 0)):
                # La fenêtre commence au milieu de la première occurrence : on reprend la phrase entière.
                retenus.setdefault(i2, list(connus[i2:i2 + reprise]))
            elif nature == "insert" and n >= 3:
                cle = (i1, tuple(b[j1:j2]))
                vus[cle] = vus.get(cle, 0) + 1
                if vus[cle] == 2:
                    retenus.setdefault(i1, list(ecoute[j1:j2]))
    return retenus


def reprise_dans_portee(avant: Sequence[str], portee: Sequence[str], entendu: Sequence[str]) -> list[str]:
    """Reprise cachée sous un mot étiré : la portée seule, réécoutée, donne « X W ».

    `portee` (W) sont les mots que l'alignement place là, `avant` ceux qui précèdent.
    Retourne X s'il répète les mots juste avant : il a donc été dit deux fois.
    """
    h, w = [_cle(m) for m in entendu], [_cle(m) for m in portee]
    for fin in range(len(h), len(w) - 1, -1):  # la fenêtre peut déborder après W
        n = fin - len(w)
        if w and n >= 2 and h[fin - len(w):fin] == w and h[:n] == [_cle(m) for m in avant[-n:]]:
            return list(entendu[:n])
    return []


def _cle(mot: str) -> str:
    return re.sub(r"\W", "", mot.lower())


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
