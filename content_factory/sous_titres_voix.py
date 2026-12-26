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
_FINS_DE_PHRASE = (".", "!", "?", "…")
#: Nombres écrits en lettres ; les composés (« vingt-sept ») sont reconnus partie par partie.
_NOMBRES = frozenset((
    "zéro un une deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize "
    "vingt vingts trente quarante cinquante soixante septante octante nonante cent cents mille million "
    "millions milliard milliards").split())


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


def _nombre(mot: str) -> bool:
    """Un nombre qui appelle le mot suivant : « 6 », « six », « 50 % », mais pas « six, » ni « 2027. »."""
    if mot.endswith((",", ";", ":", ")", "»", '"', "”", *_FINS_DE_PHRASE)):
        return False
    if any(c.isdigit() for c in mot):
        return True
    parties = [_nu(p) for p in mot.split("-")]
    return all(p in _NOMBRES or p == "et" for p in parties) and any(p in _NOMBRES for p in parties)


def _texte(mots: Sequence[tuple[str, int, int]]) -> str:
    return " ".join(m[0] for m in mots)


def _insecables(morceaux: Sequence[tuple[str, int, int]]) -> list[list[tuple[str, int, int]]]:
    """Groupes de mots à ne pas séparer : chaque nombre avec le mot qui le suit, s'ils tiennent sur une ligne
    et qu'aucun silence d'au moins ``PAUSE_MS`` ne les sépare.

    Formés depuis la fin : une suite trop longue garde le dernier nombre avec son mot.
    """
    groupes: list[list[tuple[str, int, int]]] = []
    for rang in reversed(range(len(morceaux))):
        mot = morceaux[rang][0]
        # « vingt et un » : le « et » reste entre ses deux nombres.
        lie = _nombre(mot) or (_nu(mot) == "et" and 0 < rang < len(morceaux) - 1
                               and _nombre(morceaux[rang - 1][0]) and _nu(morceaux[rang + 1][0]) in ("un", "une", "onze"))
        if (groupes and lie and groupes[-1][0][1] - morceaux[rang][2] < PAUSE_MS
                and len(f"{mot} {_texte(groupes[-1])}") <= LIGNE_MAX):
            groupes[-1].insert(0, morceaux[rang])
        else:
            groupes.append([morceaux[rang]])
    return groupes[::-1]


def _equilibrer(phrase: list[list[list[tuple[str, int, int]]]]) -> None:
    """Répartit les deux dernières lignes d'une phrase : la plus longue la plus courte possible.

    À égalité : coupure après une ponctuation, puis première ligne la plus longue.
    """
    if len(phrase) < 2:
        return
    groupes = phrase[-2] + phrase[-1]
    choix = []
    for coupe in range(1, len(groupes)):
        lignes = [sum(groupes[:coupe], []), sum(groupes[coupe:], [])]
        longueurs = [len(_texte(ligne)) for ligne in lignes]
        if max(longueurs) <= LIGNE_MAX and all(
                ligne[-1][2] - ligne[0][1] <= SOUS_TITRE_MAX_MS for ligne in lignes):
            ponctuee = lignes[0][-1][0].endswith((",", ";", ":"))
            choix.append(((max(longueurs), not ponctuee, -longueurs[0]), coupe))
    if choix:
        coupe = min(choix)[1]
        phrase[-2:] = [groupes[:coupe], groupes[coupe:]]


def _lignes(morceaux: Sequence[tuple[str, int, int]]) -> list[list[tuple[str, int, int]]]:
    """Mots de chaque ligne. Une phrase finit à sa ponctuation ou à une pause ; ses lignes se
    remplissent dans l'ordre, puis ses deux dernières sont équilibrées."""
    phrases: list[list[list[list[tuple[str, int, int]]]]] = []  # phrase > ligne > groupe > mot
    for groupe in _insecables(morceaux):
        mot, debut, _ = groupe[0]
        ligne = phrases[-1][-1] if phrases else None
        precedent = ligne[-1][-1] if ligne else None
        # ``debut <= début de la ligne`` : dates inutilisables, seule la longueur compte.
        if ligne is None or (debut > ligne[0][0][1] and (
                precedent[0].endswith(_FINS_DE_PHRASE) or debut - max(m[2] for g in ligne for m in g) >= PAUSE_MS)):
            phrases.append([[groupe]])
        elif len(_texte(sum(ligne, []) + groupe)) <= LIGNE_MAX and (
                debut <= ligne[0][0][1] or groupe[-1][2] - ligne[0][0][1] <= SOUS_TITRE_MAX_MS):
            ligne.append(groupe)
        else:
            phrases[-1].append([groupe])
    for phrase in phrases:
        _equilibrer(phrase)
    return [sum(ligne, []) for phrase in phrases for ligne in phrase]


def sous_titres(ecrits: Sequence[str], dates: Sequence[tuple[int, int]], duree_ms: int) -> list[dict[str, Any]]:
    """Lignes d'au plus ``LIGNE_MAX`` caractères, coupées aux fins de phrase et aux pauses.

    Les deux dernières lignes d'une phrase sont équilibrées ; un nombre reste avec le mot qui le suit.

    Quelles que soient les dates : aucune ligne plus longue, aucun chevauchement, rien après ``duree_ms``.
    """
    morceaux: list[tuple[str, int, int]] = []  # un mot plus long qu'une ligne est coupé
    for mot, (debut, fin) in zip(ecrits, dates):
        n = -(-len(mot) // LIGNE_MAX)
        morceaux += [(mot[k * LIGNE_MAX:(k + 1) * LIGNE_MAX], debut + (fin - debut) * k // n,
                      debut + (fin - debut) * (k + 1) // n) for k in range(n)]
    blocs = [[ligne[0][1], max(m[2] for m in ligne), _texte(ligne)] for ligne in _lignes(morceaux)]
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
