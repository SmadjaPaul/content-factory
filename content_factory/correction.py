"""Correction d'un montage par opérations typées (PRD-209). Pur, sans E/S.

Le document `edit-document/v1` est le seul état : un mot est visible si le
milieu du mot tombe dans un plan de sa source. Les plans sont recollés et les
sous-titres recalculés depuis les mots visibles. Voir
`docs/correction-par-messages.md`.

Transcription : liste, dans l'ordre du montage initial, de
``{"id": int, "source_id": str, "texte": str, "debut_ms": int, "fin_ms": int}``.
"""

from __future__ import annotations

import copy
import functools
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Mapping, Optional, Sequence

from .edit import assert_valid_edit_document
from .errors import InvalidRequest, SchemaValidationError
from .hyperframes import RATIOS
from .schema import validate_instance

LIGNE_MAX = 42
SOUS_TITRE_MAX_MS = 6000
SOUS_TITRE_PAUSE_MS = 700
SOUS_TITRE_MIN_MS = 700  # en dessous, un sous-titre ne se lit pas
#: Caractères « lettre » ou « symbole » qui ne dessinent rien.
_BLANCS = {0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0}
GAIN_MIN_DB, GAIN_MAX_DB = -60, 20
TEXTE_MAX = 200
CITATION_MAX = 120  # au-delà, un résumé cite le début et la fin
ENTIER_MAX = 10**9
PAUSE_MIN_MS, PAUSE_MAX_MS = 100, 2000
#: Cadences dont l'image dure un nombre entier de millisecondes (40 et 20 ms).
CADENCES = (25, 50)
CENTRE = {"x": 0.5, "y": 0.5}
#: Un mot plus bref (au total ou par caractère) est probablement mal daté.
MOT_SUSPECT_MS, CARACTERE_SUSPECT_MS = 60, 25
_FINS_DE_PHRASE = (".", "!", "?", "…")
_BIDI = {0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)}


def _operation(nom: str, **champs: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": ["op", *champs],
            "properties": {"op": {"type": "string", "enum": [nom]}, **champs}}


_MOT = {"type": "integer", "minimum": 0, "description": "identifiant d'un mot"}
_PLAN = {"type": "string", "minLength": 1, "description": "identifiant d'un plan"}
_BORD = {"type": "string", "enum": ["debut", "fin"]}
_MS = {"type": "integer", "minimum": 1, "description": "durée en millisecondes"}

#: Opérations possibles sur un montage sans paroles : elles ne visent que des plans.
SANS_PAROLE = ("raccourcir", "supprimer_plan", "deplacer_plan")

_OPERATIONS = {
    "supprimer_mots": _operation("supprimer_mots", premier_mot=_MOT, dernier_mot=_MOT),
    "retablir_mots": _operation("retablir_mots", premier_mot=_MOT, dernier_mot=_MOT),
    "rallonger": _operation("rallonger", clip_id=_PLAN, bord=_BORD, ms=_MS),
    "raccourcir": _operation("raccourcir", clip_id=_PLAN, bord=_BORD, ms=_MS),
    "supprimer_plan": _operation("supprimer_plan", clip_id=_PLAN),
    "deplacer_plan": _operation("deplacer_plan", clip_id=_PLAN, position={
        "type": "integer", "minimum": 1, "description": "nouvelle place, 1 = début"}),
    "corriger_sous_titre": _operation("corriger_sous_titre", sous_titre_id={
        "type": "integer", "minimum": 0, "description": "identifiant d'un mot du sous-titre"},
        texte={"type": "string", "minLength": 1, "maxLength": TEXTE_MAX}),
    "corriger_texte": _operation("corriger_texte", premier_mot=_MOT, dernier_mot=_MOT,
                                 texte={"type": "string", "minLength": 1, "maxLength": TEXTE_MAX}),
    "scinder_plan": _operation("scinder_plan", avant_mot={
        "type": "integer", "minimum": 0, "description": "premier mot du second plan"}),
    "deplacer_mots": _operation("deplacer_mots", premier_mot=_MOT, dernier_mot=_MOT, avant_mot={
        "type": ["integer", "null"], "minimum": 0, "description": "mot devant lequel placer ; null = à la fin"}),
    "ajouter_pause": _operation("ajouter_pause", avant_mot={
        "type": "integer", "minimum": 0, "description": "mot avant lequel marquer un temps"}, duree_ms={
        "type": "integer", "minimum": 0, "maximum": PAUSE_MAX_MS,
        "description": f"0 retire la pause, sinon {PAUSE_MIN_MS} à {PAUSE_MAX_MS} : image figée et fond sonore ; "
                       "remplace la pause déjà placée là"}),
    "activer_sous_titres": _operation("activer_sous_titres", actif={"type": "boolean"}),
    "volume": _operation("volume", clip_id={"type": ["string", "null"], "description": "null = tous les plans"},
                         gain_db={"type": "number", "minimum": GAIN_MIN_DB, "maximum": GAIN_MAX_DB}),
    "cadrer": _operation("cadrer", clip_id={"type": ["string", "null"], "description": "null = tous les plans"},
                         x={"type": "number", "minimum": 0, "maximum": 1, "description": "0 gauche, 0.5 centre"},
                         y={"type": "number", "minimum": 0, "maximum": 1, "description": "0 haut, 0.5 centre"}),
}

#: Schéma JSON des arguments d'un outil « corriger le montage » (MCP).
schema: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["operations"],
    "properties": {"operations": {"type": "array", "minItems": 1,
                                  "items": {"oneOf": list(_OPERATIONS.values())}}},
}


def _sans_surprise(fonction):
    """Toute entrée mal formée devient une :class:`InvalidRequest`."""

    @functools.wraps(fonction)
    def enveloppe(*args, **kwargs):
        try:
            return fonction(*args, **kwargs)
        except (SchemaValidationError, TypeError, ValueError, KeyError, AttributeError, IndexError,
                ArithmeticError, RecursionError) as erreur:
            raise InvalidRequest(f"entrée mal formée ({type(erreur).__name__}) : {str(erreur)[:500]}") from erreur

    return enveloppe


def _entier(valeur: Any) -> bool:
    return isinstance(valeur, int) and not isinstance(valeur, bool) and 0 <= valeur <= ENTIER_MAX


def _zones(anciens: Sequence[tuple[str, int]], nouveaux: Sequence[str]) -> list[tuple[list[int], str]]:
    """Zones remplacées : (mots d'origine, nouveau texte), sur des mots entiers, jamais vides.

    `anciens` : (jeton d'origine, rang du mot) dans l'ordre du sous-titre.
    """
    codes = SequenceMatcher(None, [t for t, _ in anciens], list(nouveaux), autojunk=False).get_opcodes()
    plages = [list(code[1:]) for code in codes if code[0] != "equal"]
    zones: list[list[int]] = []
    k = 0
    while k < len(plages):
        a, b, c, d = plages[k]
        k += 1
        while True:
            if zones and a <= zones[-1][1]:
                a, _, c, _ = zones.pop()
            elif k < len(plages) and plages[k][0] <= b:
                b, d = plages[k][1], plages[k][3]
                k += 1
            elif (a == b or c == d or (0 < a and anciens[a - 1][1] == anciens[a][1])
                  or (b < len(anciens) and anciens[b - 1][1] == anciens[b][1])):
                if a and c:
                    a, c = a - 1, c - 1
                elif b < len(anciens) and d < len(nouveaux):
                    b, d = b + 1, d + 1
                else:
                    a, b, c, d = 0, len(anciens), 0, len(nouveaux)
                    break
            else:
                break
        zones.append([a, b, c, d])
    return [(list(dict.fromkeys(i for _, i in anciens[a:b])), " ".join(nouveaux[c:d])) for a, b, c, d in zones]


class _Montage:
    """État de travail : transcription, plans dans l'ordre du montage, réglages."""

    def __init__(self, mots: Sequence[Mapping[str, Any]], sources: Sequence[Mapping[str, Any]],
                 fps: int, reglages: dict[str, Any]) -> None:
        if not _entier(fps) or fps not in CADENCES:
            raise InvalidRequest(f"cadence non prise en charge : {', '.join(map(str, CADENCES))} images par seconde")
        self.fps, self.pas = fps, 1000 // fps
        self.durees = {s["id"]: s["duration_ms"] for s in sources}
        self.mots = list(mots)
        self.rang: dict[int, int] = {}
        vues: set[str] = set()
        for i, mot in enumerate(self.mots):
            ident, source = mot.get("id"), mot.get("source_id")
            debut, fin = mot.get("debut_ms"), mot.get("fin_ms")
            if not _entier(ident) or ident in self.rang:
                raise InvalidRequest(f"mot de rang {i} : identifiant entier unique attendu")
            if source not in self.durees:
                raise InvalidRequest(f"mot {ident} : source inconnue {source!r}")
            texte = mot.get("texte")
            if not (_entier(debut) and _entier(fin) and debut < fin and debut < self.durees[source]
                    and isinstance(texte, str) and texte.strip()):
                raise InvalidRequest(f"mot {ident} : texte ou horodatage invalide")
            precedent = self.mots[i - 1] if i else None
            if precedent and precedent["source_id"] == source:
                if debut < precedent["debut_ms"] or fin < precedent["fin_ms"]:
                    raise InvalidRequest(f"mot {ident} : mots non triés dans le temps")
            elif source in vues:
                raise InvalidRequest(f"mot {ident} : mots d'une même source non contigus")
            vues.add(source)
            self.rang[ident] = i
        if not self.mots:
            raise InvalidRequest("transcription vide")
        self.reglages = reglages
        self.plans: list[dict[str, Any]] = []
        self.groupes = self._grouper()

    # --- Bornes ------------------------------------------------------------

    def _bas(self, ms: float) -> int:
        return int(ms // self.pas) * self.pas

    def _haut(self, ms: float) -> int:
        return -self._bas(-ms)

    def _voisin(self, i: int, sens: int) -> Optional[Mapping[str, Any]]:
        j = i + sens
        if 0 <= j < len(self.mots) and self.mots[j]["source_id"] == self.mots[i]["source_id"]:
            return self.mots[j]
        return None

    def _frontiere(self, g: Optional[int], d: Optional[int], voulu: float, repli: int) -> int:
        """Seule définition d'un bord : l'image entre le mot de rang `g` et celui de rang `d`.

        Le milieu de `g` reste à gauche du bord, celui de `d` à droite : chaque
        mot garde donc son plan. Dans ces limites, l'image de la pause la plus
        proche de `voulu`, ou `repli` si la pause ne contient aucune image.
        """
        gauche = None if g is None else self.mots[g]
        droite = None if d is None else self.mots[d]
        source = (gauche or droite)["source_id"]
        fin_source = self._bas(self.durees[source])
        mini = 0 if gauche is None else (gauche["debut_ms"] + gauche["fin_ms"]) // (2 * self.pas) * self.pas + self.pas
        maxi = fin_source if droite is None else min(
            fin_source, (droite["debut_ms"] + droite["fin_ms"]) // (2 * self.pas) * self.pas)
        if mini > maxi:
            raise InvalidRequest("mots trop rapprochés pour couper entre " + " et ".join(
                f"« {m['texte'].strip()} » (mot {m['id']})" for m in (gauche, droite) if m))
        a = self._haut(gauche["fin_ms"] if gauche else 0)
        b = self._bas(droite["debut_ms"] if droite else self.durees[source])
        point = min(max(self._bas(voulu), a), b) if a <= b else repli
        return min(max(point, mini), maxi)

    def _rang_voisin(self, i: int, sens: int) -> Optional[int]:
        return i + sens if self._voisin(i, sens) else None

    def avant(self, i: int, voulu: Optional[float] = None) -> int:
        """Point d'entrée d'un plan qui commence au mot de rang `i`."""
        mot = self.mots[i]
        if voulu is None:
            if mot["id"] in self.reglages["scissions"] and self._voisin(i, -1):
                return self._point_de_scission(i)
            voulu = mot["debut_ms"] - self.reglages["marge_ms"]
        return self._frontiere(self._rang_voisin(i, -1), i, voulu, self._bas(mot["debut_ms"]))

    def apres(self, i: int, voulu: Optional[float] = None) -> int:
        """Point de sortie d'un plan qui finit au mot de rang `i`."""
        mot, n = self.mots[i], self._voisin(i, 1)
        if voulu is None:
            if n and n["id"] in self.reglages["scissions"]:
                return self._point_de_scission(i + 1)
            voulu = mot["fin_ms"] + self.reglages["marge_ms"]
        return self._frontiere(i, self._rang_voisin(i, 1), self._haut(voulu), self._haut(mot["fin_ms"]))

    def _point_de_scission(self, i: int) -> int:
        mot, p = self.mots[i], self._voisin(i, -1)
        milieu = self._bas(((p["fin_ms"] if p else 0) + mot["debut_ms"]) / 2 + self.pas / 2)
        return self._frontiere(self._rang_voisin(i, -1), i, mot["debut_ms"] - self.reglages["marge_ms"], milieu)

    def mots_du_plan(self, plan: Mapping[str, Any]) -> list[int]:
        return [i for i, m in enumerate(self.mots) if m["source_id"] == plan["source_id"]
                and 2 * plan["in_ms"] <= m["debut_ms"] + m["fin_ms"] < 2 * plan["out_ms"]]

    def lecture(self) -> list[int]:
        """Rangs des mots montés, dans l'ordre où on les entend."""
        return [i for plan in self.plans for i in self.mots_du_plan(plan)]

    def visibles(self) -> set[int]:
        return set(self.lecture())

    def suspect(self, i: int) -> bool:
        mot = self.mots[i]
        duree = mot["fin_ms"] - mot["debut_ms"]
        lettres = sum(c.isalnum() for c in mot["texte"])
        return (bool(mot.get("douteux")) or duree <= MOT_SUSPECT_MS
                or duree < CARACTERE_SUSPECT_MS * lettres)

    def phrases(self) -> list[list[int]]:
        """Phrases dans l'ordre de lecture ; un mot déplacé en ouvre une nouvelle."""
        phrases: list[list[int]] = []
        montes = self.visibles()
        for i in self.lecture():
            p = phrases[-1][-1] if phrases else None
            if (p is None or self.mots[p]["texte"].strip().endswith(_FINS_DE_PHRASE)
                    or self.mots[p]["source_id"] != self.mots[i]["source_id"]
                    or i < p or any(j in montes for j in range(p + 1, i))):
                phrases.append([i])
            else:
                phrases[-1].append(i)
        return phrases

    def pause_longue(self, i: int, j: int, seuil: int) -> bool:
        a, b = self.mots[i], self.mots[j]
        return a["source_id"] != b["source_id"] or b["debut_ms"] - a["fin_ms"] >= seuil

    # --- Plans -------------------------------------------------------------

    def nouveau_plan(self, source: str, entree: int, sortie: int) -> dict[str, Any]:
        numero = self.reglages["prochain_plan"]
        self.reglages["prochain_plan"] += 1
        return {"id": f"plan-{numero}", "source_id": source, "in_ms": entree, "out_ms": sortie,
                "mix": {"gain_db": self.reglages["gain_db"]}, "cadre": dict(self.reglages["cadrage_defaut"]),
                "pause": 0}

    def rang_plan(self, clip_id: str) -> int:
        for k, plan in enumerate(self.plans):
            if plan["id"] == clip_id:
                return k
        raise InvalidRequest(f"plan {clip_id!r} inconnu (plans : {', '.join(p['id'] for p in self.plans)})")

    def rang_mot(self, ident: int) -> int:
        if ident not in self.rang:
            raise InvalidRequest(f"mot {ident} inconnu")
        return self.rang[ident]

    def plage(self, premier: int, dernier: int) -> range:
        a, b = self.rang_mot(premier), self.rang_mot(dernier)
        if a > b:
            raise InvalidRequest(f"le mot {premier} vient après le mot {dernier}")
        return range(a, b + 1)

    # --- Sous-titres -------------------------------------------------------

    def _grouper(self) -> list[int]:
        """Groupe de sous-titre de chaque mot, calculé sur la transcription entière.

        Il ne dépend pas des coupes : une correction ailleurs ne déplace donc
        aucune limite de sous-titre.
        """
        groupes, debut, longueur = [], 0, 0
        for i, mot in enumerate(self.mots):
            texte = mot["texte"].strip()
            if i and (self.pause_longue(i - 1, i, SOUS_TITRE_PAUSE_MS)
                      or longueur + 1 + len(texte) > LIGNE_MAX
                      or mot["fin_ms"] - self.mots[debut]["debut_ms"] > SOUS_TITRE_MAX_MS - 2 * self.pas
                      or self.mots[i - 1]["texte"].strip().endswith(_FINS_DE_PHRASE)):
                debut, longueur = i, len(texte)
            else:
                longueur += len(texte) + (1 if i else 0)
            groupes.append(debut)
        return groupes

    def _zones_entieres(self, lecture: Sequence[int]) -> list[tuple[int, int, str]]:
        """(première place, dernière place, texte) des zones qui peuvent s'afficher.

        Tous leurs mots sont montés, dans le même ordre, et aucun autre mot
        ne les sépare.
        """
        place = {self.mots[i]["id"]: k for k, i in enumerate(lecture)}
        entieres = []
        for zone in self.reglages["texte"]:
            places = [place.get(ident) for ident in zone["mots"]]
            if None not in places and places == list(range(places[0], places[0] + len(places))):
                entieres.append((places[0], places[-1], zone["texte"]))
        return entieres

    def _reunir(self, blocs: list[list[tuple[int, int, int]]]) -> list[list[tuple[int, int, int]]]:
        """Redécoupe ensemble les lignes qu'une zone corrigée enjambe, sans la couper."""
        elements = [e for bloc in blocs for e in bloc]
        ligne = [n for n, bloc in enumerate(blocs) for _ in bloc]
        zones = {a: (z, texte) for a, z, texte in self._zones_entieres([e[0] for e in elements])}
        etendues: list[list[int]] = []
        for a, (z, _) in sorted(zones.items()):
            if ligne[a] == ligne[z]:
                continue
            if etendues and ligne[a] <= etendues[-1][1]:
                etendues[-1][1] = max(etendues[-1][1], ligne[z])
            else:
                etendues.append([ligne[a], ligne[z]])
        resultat: list[list[tuple[int, int, int]]] = []
        suivant = 0
        for premiere, derniere in etendues:
            resultat += blocs[suivant:premiere]
            suivant = derniere + 1
            k, fin = ligne.index(premiere), len(ligne) - ligne[::-1].index(derniere)
            courant: list[tuple[int, int, int]] = []
            longueur = 0
            while k < fin:
                z, texte = zones.get(k, (k, self.mots[elements[k][0]]["texte"].strip()))
                if courant:
                    precedent = self.mots[courant[-1][0]]
                    if (longueur + 1 + len(texte) > LIGNE_MAX
                            or elements[z][2] - courant[0][1] > SOUS_TITRE_MAX_MS - 2 * self.pas
                            or precedent["source_id"] != self.mots[elements[k][0]]["source_id"]
                            or abs(self.mots[elements[k][0]]["debut_ms"] - precedent["fin_ms"]) >= SOUS_TITRE_PAUSE_MS
                            or precedent["texte"].strip().endswith(_FINS_DE_PHRASE)):
                        resultat.append(courant)
                        courant, longueur = [], 0
                longueur += len(texte) + (1 if courant else 0)
                courant += elements[k:z + 1]
                k = z + 1
            resultat.append(courant)
        return resultat + blocs[suivant:]

    def _textes(self, bloc: Sequence[int]) -> tuple[list[str], set[tuple[int, ...]]]:
        """Texte affiché par chaque mot d'un sous-titre, et zones corrigées visibles.

        Une zone ne s'affiche que si tous ses mots sont là et se suivent ;
        sinon les mots restants gardent leur texte d'origine.
        """
        textes = [self.mots[i]["texte"].strip() for i in bloc]
        place = {self.mots[i]["id"]: k for k, i in enumerate(bloc)}
        montrees = set()
        for zone in self.reglages["texte"]:
            rangs = [place.get(ident) for ident in zone["mots"]]
            if None not in rangs and rangs == list(range(rangs[0], rangs[0] + len(rangs))):
                for k in rangs:
                    textes[k] = ""
                textes[rangs[0]] = zone["texte"]
                montrees.add(tuple(zone["mots"]))
        return textes, montrees

    def citer(self, rangs: Sequence[int]) -> str:
        """Paroles citées dans un résumé ; un long passage garde son début et sa fin."""
        mots: list[str] = []
        for k, texte in enumerate(self._textes(rangs)[0]):
            if k and rangs[k] != rangs[k - 1] + 1:  # deux passages séparés
                mots.append("…")
            mots += texte.split()
        if len(" ".join(mots)) > CITATION_MAX and len(mots) > 14:
            mots = [*mots[:8], "…", *mots[-5:]]
        return f"« {' '.join(mots)} »"

    def cues(self) -> list[dict[str, Any]]:
        """Sous-titres calculés sur les plans recollés, puis décalés des pauses qui précèdent."""
        coupes: list[tuple[int, int]] = []  # (instant sans les pauses, durée de la pause)
        blocs: list[list[tuple[int, int, int]]] = []  # (rang, début et fin sur la timeline)
        depart = 0
        for plan in self.plans:
            longueur = plan["out_ms"] - plan["in_ms"]
            if plan["pause"]:
                coupes.append((depart, plan["pause"]))
            for i in self.mots_du_plan(plan):
                mot = self.mots[i]
                element = (i, depart + max(0, mot["debut_ms"] - plan["in_ms"]),
                           depart + min(longueur, mot["fin_ms"] - plan["in_ms"]))
                if blocs and self.groupes[blocs[-1][-1][0]] == self.groupes[i]:
                    blocs[-1].append(element)
                else:
                    blocs.append([element])
            depart += longueur
        # Ce qui commence à la coupe vient après la pause ; ce qui y finit reste avant.
        def debut(t: int) -> int:
            return t + sum(d for instant, d in coupes if instant <= t)

        def fin(t: int) -> int:
            return t + sum(d for instant, d in coupes if instant < t)

        cues: list[dict[str, Any]] = []
        self.montrees: set[tuple[int, ...]] = set()
        for entree, sortie, bloc in self._lisibles(self._reunir(blocs), depart):
            # La place libre prise pour être lisible ne traverse pas une pause : une ligne dite
            # entièrement d'un côté reste de ce côté. Seule une ligne à cheval la couvre.
            for instant, _ in coupes:
                if min(a for _, a, _ in bloc) >= instant:
                    entree = max(entree, instant)
                elif max(b for _, _, b in bloc) <= instant:
                    sortie = min(sortie, instant)
            textes, montrees = self._textes([i for i, _, _ in bloc])
            self.montrees |= montrees
            mots = [{"id": self.mots[i]["id"], "text": t, "start_ms": debut(a), "end_ms": fin(b)}
                    for (i, a, b), t in zip(bloc, textes)]
            cues.append({"index": len(cues) + 1, "in_ms": debut(entree), "out_ms": fin(sortie),
                         "text": " ".join(t for t in textes if t), "words": mots})
        return cues

    def _lisibles(self, blocs: list[list[tuple[int, int, int]]], duree: int) -> list[list[Any]]:
        """[entrée, sortie, mots] de chaque sous-titre : sans chevauchement, et lisible.

        Un sous-titre trop bref prend la place libre après puis avant lui ; sinon
        il rejoint une ligne voisine, seulement si le tout tient en 42 caractères
        (de la transcription) ; sinon il reste bref. Les regroupements précèdent le choix du texte,
        pour qu'une correction à cheval sur deux lignes regroupées s'affiche.
        """
        def tient(*morceaux: Sequence[tuple[int, int, int]]) -> bool:
            return len(" ".join(self.mots[i]["texte"].strip() for m in morceaux for i, _, _ in m)) <= LIGNE_MAX

        places: list[list[Any]] = []
        for bloc in blocs:
            fin_precedente = places[-1][1] if places else 0
            entree = max(self._bas(bloc[0][1]), fin_precedente)
            sortie = min(max(self._haut(bloc[-1][2]), entree + self.pas), duree)
            if sortie <= entree:  # plus de place à la toute fin du montage
                precedent = places[-1]
                if tient(precedent[2], bloc) or precedent[1] - precedent[0] <= self.pas:
                    precedent[2] += bloc
                    continue
                entree = precedent[1] = sortie - self.pas
            places.append([entree, sortie, list(bloc)])
        minimum, k = self._haut(SOUS_TITRE_MIN_MS), 0
        while k < len(places):
            entree, sortie, bloc = places[k]
            limite = places[k + 1][0] if k + 1 < len(places) else duree
            sortie = max(sortie, min(entree + minimum, limite))
            entree = min(entree, max(sortie - minimum, places[k - 1][1] if k else 0))
            places[k][:2] = entree, sortie
            if sortie - entree >= minimum or len(places) == 1:
                k += 1
                continue
            # On rejoint, si la ligne reste assez courte, la voisine dont la parole est la plus proche.
            voisines = []
            if k and tient(places[k - 1][2], bloc):
                voisines.append((bloc[0][1] - places[k - 1][2][-1][2], k - 1))
            if k + 1 < len(places) and tient(bloc, places[k + 1][2]):
                voisines.append((places[k + 1][2][0][1] - bloc[-1][2], k + 1))
            if not voisines:  # deux lignes, dont une brève
                k += 1
                continue
            _, choisie = min(voisines)
            if choisie < k:
                places[choisie][1], places[choisie][2] = sortie, places[choisie][2] + bloc
            else:
                places[choisie][0], places[choisie][2] = entree, bloc + places[choisie][2]
            del places[k]
        return places

    # --- Opérations --------------------------------------------------------

    def supprimer_mots(self, premier_mot: int, dernier_mot: int) -> str:
        cibles = set(self.plage(premier_mot, dernier_mot))
        avant = self.visibles()
        if not cibles & avant:
            raise InvalidRequest("ces mots sont déjà retirés")
        plans: list[dict[str, Any]] = []
        for plan in self.plans:
            dedans = self.mots_du_plan(plan)
            if not cibles & set(dedans):
                plans.append(plan)
                continue
            morceaux: list[list[int]] = [[]]
            for i in dedans:
                if i in cibles:
                    morceaux.append([])
                else:
                    morceaux[-1].append(i)
            premier = True
            for morceau in filter(None, morceaux):
                a, b = morceau[0], morceau[-1]
                entree = plan["in_ms"] if a == dedans[0] else max(plan["in_ms"], self.avant(a))
                sortie = plan["out_ms"] if b == dedans[-1] else min(plan["out_ms"], self.apres(b))
                if premier:
                    plans.append({**plan, "in_ms": entree, "out_ms": sortie})
                else:
                    nouveau = self.nouveau_plan(plan["source_id"], entree, sortie)
                    plans.append({**nouveau, "mix": dict(plan["mix"]), "cadre": dict(plan["cadre"])})
                premier = False
        self.plans = plans
        self._verifier(avant - cibles)
        return f"Paroles retirées : {self.citer(sorted(cibles & avant))}."

    def retablir_mots(self, premier_mot: int, dernier_mot: int) -> str:
        avant = self.visibles()
        caches = [i for i in self.plage(premier_mot, dernier_mot) if i not in avant]
        if not caches:
            raise InvalidRequest("ces mots sont déjà présents")
        seuil = self.reglages["couper_ms"]
        passages: list[list[int]] = []
        for i in caches:
            if (passages and passages[-1][-1] == i - 1 and not self.pause_longue(i - 1, i, seuil)
                    and self.mots[i]["id"] not in self.reglages["scissions"]):
                passages[-1].append(i)
            else:
                passages.append([i])
        for passage in passages:
            self._retablir(passage[0], passage[-1], seuil)
        self._verifier(avant | set(caches))
        return f"Paroles rétablies : {self.citer(caches)}."

    def _retablir(self, a: int, b: int, seuil: int) -> None:
        """Rend visible le passage caché [a, b], en prolongeant les plans voisins."""
        contenus = [self.mots_du_plan(p) for p in self.plans]
        scissions = self.reglages["scissions"]
        joint_avant = (self._voisin(a, -1) is not None and self.mots[a]["id"] not in scissions
                       and not self.pause_longue(a - 1, a, seuil))
        joint_apres = (self._voisin(b, 1) is not None and self.mots[b + 1]["id"] not in scissions
                       and not self.pause_longue(b, b + 1, seuil))
        gauche = droite = None
        for k, dedans in enumerate(contenus):
            if dedans and joint_avant and dedans[-1] == a - 1:
                gauche = k
            if dedans and joint_apres and dedans[0] == b + 1:
                droite = k
        if gauche is not None and droite == gauche + 1:
            avant, apres = self.plans[gauche], self.plans[droite]
            if (avant["mix"], avant["cadre"]) == (apres["mix"], apres["cadre"]) and not apres["pause"]:
                avant["out_ms"] = apres["out_ms"]
                del self.plans[droite]
            else:  # réglages différents : deux plans jointifs, sans son répété
                avant["out_ms"] = apres["in_ms"] = max(self.apres(b), apres["in_ms"])
        elif gauche is not None:
            self.plans[gauche]["out_ms"] = max(self.plans[gauche]["out_ms"], self.apres(b))
        elif droite is not None:
            self.plans[droite]["in_ms"] = min(self.plans[droite]["in_ms"], self.avant(a))
        else:
            source = self.mots[a]["source_id"]
            # Place : après le plan du mot visible qui précède, sinon avant celui qui suit.
            precedents = [(i, k) for k, d in enumerate(contenus) for i in d
                          if i < a and self.mots[i]["source_id"] == source]
            suivants = [(i, k) for k, d in enumerate(contenus) for i in d
                        if i > b and self.mots[i]["source_id"] == source]
            if not precedents and not suivants:  # source entièrement retirée : ordre de la transcription
                precedents = [(i, k) for k, d in enumerate(contenus) for i in d if i < a]
                suivants = [(i, k) for k, d in enumerate(contenus) for i in d if i > b]
            place = max(precedents)[1] + 1 if precedents else min(suivants)[1] if suivants else len(self.plans)
            self.plans.insert(place, self.nouveau_plan(source, self.avant(a), self.apres(b)))

    def raccourcir(self, clip_id: str, bord: str, ms: int) -> str:
        plan = self.plans[self.rang_plan(clip_id)]
        dedans = self.mots_du_plan(plan)
        avant = self.visibles()
        if bord == "debut":
            cible = plan["in_ms"] + ms
            retires = [i for i in dedans if self.mots[i]["debut_ms"] < cible]
        else:
            cible = plan["out_ms"] - ms
            retires = [i for i in dedans if self.mots[i]["fin_ms"] > cible]
        gardes = [i for i in dedans if i not in retires]
        if not gardes:
            raise InvalidRequest(f"plus aucun mot dans {clip_id} : utiliser supprimer_plan")
        marge = self.reglages["marge_ms"]
        if bord == "debut":
            i = gardes[0]
            voulu = max(cible, self.mots[i]["debut_ms"] - marge) if retires else self._haut(cible)
            point = self.avant(i, self._haut(voulu))
            valide = plan["in_ms"] < point < plan["out_ms"]
            plan["in_ms"] = point if valide else plan["in_ms"]
        else:
            i = gardes[-1]
            voulu = min(cible, self.mots[i]["fin_ms"] + marge) if retires else self._bas(cible)
            point = self.apres(i, self._bas(voulu))
            valide = plan["in_ms"] < point < plan["out_ms"]
            plan["out_ms"] = point if valide else plan["out_ms"]
        if not valide:
            raise InvalidRequest(f"{clip_id} ne peut pas être raccourci ({bord}) sans couper un mot")
        self._verifier(avant - set(retires))
        cote = "au début" if bord == "debut" else "à la fin"
        return (f"Passage raccourci {cote}, paroles retirées : {self.citer(retires)}." if retires
                else f"Passage raccourci {cote}, aucune parole retirée.")

    def rallonger(self, clip_id: str, bord: str, ms: int) -> str:
        plan = self.plans[self.rang_plan(clip_id)]
        dedans = self.mots_du_plan(plan)
        if not dedans:
            raise InvalidRequest(f"{clip_id} ne contient aucun mot")
        avant = self.visibles()
        ajoutes: list[int] = []
        sens = -1 if bord == "debut" else 1
        i = dedans[0 if bord == "debut" else -1]
        cible = plan["in_ms"] - ms if bord == "debut" else plan["out_ms"] + ms
        # Un mot entamé par la cible est repris en entier ; un mot déjà monté arrête l'extension.
        while (self._voisin(i, sens) and i + sens not in avant
               and self.mots[i if sens < 0 else i + 1]["id"] not in self.reglages["scissions"]):
            mot = self.mots[i + sens]
            if (mot["fin_ms"] <= cible) if sens < 0 else (mot["debut_ms"] >= cible):
                break
            i += sens
            ajoutes.append(i)
        marge = self.reglages["marge_ms"]
        if bord == "debut":
            voulu = min(cible, self.mots[i]["debut_ms"] - marge) if ajoutes else cible
            point = self.avant(i, voulu)
            if point >= plan["in_ms"]:
                raise InvalidRequest(f"{clip_id} ne peut pas être rallongé au début")
            plan["in_ms"] = point
        else:
            voulu = max(cible, self.mots[i]["fin_ms"] + marge) if ajoutes else cible
            point = self.apres(i, voulu)
            if point <= plan["out_ms"]:
                raise InvalidRequest(f"{clip_id} ne peut pas être rallongé à la fin")
            plan["out_ms"] = point
        self._verifier(avant | set(ajoutes))
        return f"{clip_id} rallongé ({bord}), {len(ajoutes)} mot(s) ajouté(s)."

    def supprimer_plan(self, clip_id: str) -> str:
        k = self.rang_plan(clip_id)
        if len(self.plans) == 1:
            raise InvalidRequest("le montage serait vide")
        dedans = self.mots_du_plan(self.plans.pop(k))
        return f"Passage supprimé : {self.citer(dedans)}." if dedans else "Passage sans parole supprimé."

    def deplacer_plan(self, clip_id: str, position: int) -> str:
        k = self.rang_plan(clip_id)
        if position > len(self.plans):
            raise InvalidRequest(f"position {position} hors du montage ({len(self.plans)} plans)")
        if position == k + 1:
            raise InvalidRequest(f"{clip_id} est déjà à la position {position}")
        self.plans.insert(position - 1, self.plans.pop(k))
        return f"{clip_id} placé en position {position}."

    def _scinder(self, i: int) -> int:
        """Fait commencer un plan au mot monté de rang `i` ; retourne la place de ce plan."""
        for k, plan in enumerate(self.plans):
            dedans = self.mots_du_plan(plan)
            if i not in dedans:
                continue
            if i == dedans[0]:
                return k
            point = self._point_de_scission(i)
            if not plan["in_ms"] < point < plan["out_ms"]:
                raise InvalidRequest("mots trop rapprochés pour scinder à cet endroit")
            second = {**self.nouveau_plan(plan["source_id"], point, plan["out_ms"]),
                      "mix": dict(plan["mix"]), "cadre": dict(plan["cadre"])}
            plan["out_ms"] = point
            self.plans.insert(k + 1, second)
            self.reglages["scissions"].append(self.mots[i]["id"])
            return k + 1
        raise InvalidRequest(f"le mot {self.mots[i]['id']} n'est pas monté")

    def scinder_plan(self, avant_mot: int) -> str:
        i = self.rang_mot(avant_mot)
        nombre = len(self.plans)
        k = self._scinder(i)
        if len(self.plans) == nombre:
            raise InvalidRequest(f"{self.plans[k]['id']} commence déjà au mot {avant_mot}")
        return f"{self.plans[k - 1]['id']} scindé avant le mot {avant_mot}."

    def ajouter_pause(self, avant_mot: int, duree_ms: int) -> str:
        if duree_ms == 0:
            return self._retirer_pause(avant_mot)
        if not PAUSE_MIN_MS <= duree_ms <= PAUSE_MAX_MS:  # le validateur de schéma ignore `maximum`
            raise InvalidRequest(f"duree_ms entre {PAUSE_MIN_MS} et {PAUSE_MAX_MS} attendu")
        k = self._scinder(self.rang_mot(avant_mot))
        if avant_mot not in self.reglages["scissions"]:
            self.reglages["scissions"].append(avant_mot)  # le plan qui porte la pause ne refusionne pas
        plan, duree = self.plans[k], self._haut(duree_ms)
        ancienne, plan["pause"] = plan["pause"], duree
        if ancienne == duree:
            raise InvalidRequest(f"il y a déjà une pause de {duree} ms avant le mot {avant_mot}")
        remplace = f" (remplace celle de {ancienne} ms)" if ancienne else ""
        return f"Pause de {duree} ms ajoutée avant le mot {avant_mot}{remplace}."

    def _retirer_pause(self, avant_mot: int) -> str:
        i = self.rang_mot(avant_mot)
        for plan in self.plans:
            if plan["pause"] and self.mots_du_plan(plan)[:1] == [i]:
                retiree, plan["pause"] = plan["pause"], 0
                return f"Pause de {retiree} ms avant le mot {avant_mot} retirée."
        raise InvalidRequest(f"pas de pause avant le mot {avant_mot}")

    def pauses(self) -> dict[str, tuple[int, int]]:
        """(durée, mot qui la suit) de chaque pause, par plan."""
        return {p["id"]: (p["pause"], self.mots[self.mots_du_plan(p)[0]]["id"])
                for p in self.plans if p["pause"] and self.mots_du_plan(p)}

    def pauses_deplacees(self, avant: Mapping[str, tuple[int, int]]) -> str:
        """Une pause suit son plan : dit quand elle disparaît avec lui ou précède un autre mot."""
        apres, phrases = self.pauses(), ""
        for plan, (duree, mot) in avant.items():
            if plan not in apres:
                phrases += f" Pause de {duree} ms avant le mot {mot} retirée avec son plan."
            elif apres[plan][1] != mot:
                phrases += f" La pause de {duree} ms précède maintenant le mot {apres[plan][1]} (au lieu du mot {mot})."
        return phrases

    def _bloc(self, premier: int, dernier: int) -> list[int]:
        """Mots montés de la plage, qui doivent se suivre à l'écoute."""
        plage = set(self.plage(premier, dernier))
        lecture = self.lecture()
        places = [k for k, i in enumerate(lecture) if i in plage]
        if not places:
            raise InvalidRequest("ces mots sont retirés du montage")
        if places[-1] - places[0] != len(places) - 1:
            raise InvalidRequest(f"les mots {premier} à {dernier} ne se suivent pas dans le montage")
        return lecture[places[0]:places[-1] + 1]

    def deplacer_mots(self, premier_mot: int, dernier_mot: int, avant_mot: Optional[int]) -> str:
        bloc = self._bloc(premier_mot, dernier_mot)
        lecture = self.lecture()
        cible = None if avant_mot is None else self.rang_mot(avant_mot)
        if cible is not None and (cible in bloc or cible not in lecture):
            raise InvalidRequest(f"le mot {avant_mot} doit être monté et hors du passage déplacé")
        suite = lecture[lecture.index(bloc[-1]) + 1:]
        if (suite[0] if suite else None) == cible:
            raise InvalidRequest("ce passage est déjà à cette place")
        attendu = [i for i in lecture if i not in bloc]
        place = len(attendu) if cible is None else attendu.index(cible)
        attendu[place:place] = bloc
        self._scinder(bloc[0])
        if suite:
            self._scinder(suite[0])
        if cible is not None:
            self._scinder(cible)
        debut = next(k for k, p in enumerate(self.plans) if bloc[0] in self.mots_du_plan(p))
        fin = next(k for k, p in enumerate(self.plans) if bloc[-1] in self.mots_du_plan(p))
        deplaces, self.plans[debut:fin + 1] = self.plans[debut:fin + 1], []
        place = len(self.plans) if cible is None else next(
            k for k, p in enumerate(self.plans) if cible in self.mots_du_plan(p))
        self.plans[place:place] = deplaces
        if self.lecture() != attendu:
            raise InvalidRequest("ce déplacement ne donnerait pas l'ordre demandé")
        ou = "à la fin" if cible is None else f"avant le mot {avant_mot}"
        return f"Mots {premier_mot} à {dernier_mot} déplacés {ou}."

    def corriger_sous_titre(self, sous_titre_id: int, texte: str) -> str:
        if not self.reglages["actifs"]:
            raise InvalidRequest("les sous-titres sont désactivés")
        cue = next((c for c in self.cues() if any(w["id"] == sous_titre_id for w in c["words"])), None)
        if cue is None:
            raise InvalidRequest(f"aucun sous-titre affiché pour le mot {sous_titre_id}")
        nouveaux = self._mots_saisis(texte)
        if nouveaux == cue["text"].split():
            raise InvalidRequest("le sous-titre a déjà ce texte")
        rangs = [self.rang[w["id"]] for w in cue["words"]]
        abandons = self._remplacer(rangs, nouveaux)
        phrases = [p for p in self.phrases() if set(p) & set(rangs)]
        entiere = [i for p in phrases for i in p]
        alerte = ""
        if set(entiere) - set(rangs):
            ids = [self.mots[i]["id"] for i in entiere]
            alerte = (f" Attention : cette ligne ne couvre qu'une partie de la phrase (mots {ids[0]} à {ids[-1]} : "
                      f"« {' '.join(self.mots[i]['texte'].strip() for i in entiere)} ») ; "
                      "pour corriger à cheval sur plusieurs lignes, utiliser corriger_texte.")
        return f"Sous-titre du mot {sous_titre_id} corrigé." + abandons + alerte

    def corriger_texte(self, premier_mot: int, dernier_mot: int, texte: str) -> str:
        if not self.reglages["actifs"]:
            raise InvalidRequest("les sous-titres sont désactivés")
        bloc = self._bloc(premier_mot, dernier_mot)
        if len({self.mots[i]["source_id"] for i in bloc}) > 1:
            raise InvalidRequest("une correction ne couvre qu'une seule source")
        nouveaux = self._mots_saisis(texte)
        dedans = {self.mots[i]["id"] for i in bloc}
        self.cues()
        for zone in self.reglages["texte"]:
            if tuple(zone["mots"]) not in self.montrees:
                continue  # masquée : `_remplacer` l'abandonne et le dit
            commun = dedans & set(zone["mots"])
            if commun and commun != set(zone["mots"]):
                raise InvalidRequest(f"les mots {zone['mots'][0]} à {zone['mots'][-1]} sont déjà corrigés ensemble "
                                     f"(« {zone['texte']} ») : inclure toute cette zone")
        if nouveaux == " ".join(self._textes(bloc)[0]).split():
            raise InvalidRequest("le texte est déjà celui-là")
        abandons = self._remplacer(bloc, nouveaux)
        return f"Texte des mots {premier_mot} à {dernier_mot} corrigé." + abandons

    def _mots_saisis(self, texte: str) -> list[str]:
        if len(texte) > TEXTE_MAX:
            raise InvalidRequest(f"texte de sous-titre trop long ({TEXTE_MAX} caractères au plus)")
        if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") or ord(c) in _BIDI for c in texte):
            raise InvalidRequest("caractère de contrôle ou marque de direction refusé")
        if not any(unicodedata.category(c)[0] in "LNPS" and ord(c) not in _BLANCS for c in texte):
            raise InvalidRequest("texte de sous-titre vide")
        return texte.split()

    def _remplacer(self, rangs: Sequence[int], nouveaux: Sequence[str]) -> str:
        """Seules les zones qui diffèrent de la transcription sont gardées.

        Une correction déjà masquée par une coupe ou un déplacement, et qui déborde de
        `rangs`, est abandonnée : elle contredirait le nouveau texte. Le résumé le dit.
        """
        anciens = [(t, i) for i in rangs for t in self.mots[i]["texte"].split()]
        touches = {self.mots[i]["id"] for i in rangs}
        zones = [{"mots": [self.mots[i]["id"] for i in mots], "texte": remplace}
                 for mots, remplace in _zones(anciens, nouveaux)]
        anciennes = [z for z in self.reglages["texte"] if touches & set(z["mots"])]
        self.reglages["texte"] = [z for z in self.reglages["texte"] if z not in anciennes] + zones
        self.cues()
        if any(tuple(z["mots"]) not in self.montrees for z in zones):
            raise InvalidRequest("ce texte ne pourrait pas s'afficher ; corriger un passage plus court")
        return "".join(f" Correction « {z['texte']} » (mots {z['mots'][0]} à {z['mots'][-1]}), déjà masquée, abandonnée."
                       for z in anciennes if not set(z["mots"]) <= touches)

    def activer_sous_titres(self, actif: bool) -> str:
        if actif == self.reglages["actifs"]:
            raise InvalidRequest("les sous-titres sont déjà " + ("activés" if actif else "désactivés"))
        self.reglages["actifs"] = actif
        return "Sous-titres " + ("activés." if actif else "désactivés.")

    def volume(self, clip_id: Optional[str], gain_db: float) -> str:
        if not GAIN_MIN_DB <= gain_db <= GAIN_MAX_DB:
            raise InvalidRequest(f"gain_db entre {GAIN_MIN_DB} et {GAIN_MAX_DB} attendu")
        cibles = self.plans if clip_id is None else [self.plans[self.rang_plan(clip_id)]]
        if clip_id is None:
            self.reglages["gain_db"] = gain_db
        for plan in cibles:
            plan["mix"] = {**plan["mix"], "gain_db": gain_db}
        return f"Volume de {clip_id or 'tous les plans'} réglé à {gain_db} dB."

    def cadrer(self, clip_id: Optional[str], x: float, y: float) -> str:
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise InvalidRequest("x et y entre 0 et 1 attendus")
        cibles = self.plans if clip_id is None else [self.plans[self.rang_plan(clip_id)]]
        if clip_id is None:
            self.reglages["cadrage_defaut"] = {"x": x, "y": y}
        for plan in cibles:
            plan["cadre"] = {"x": x, "y": y}
        return f"Cadrage de {clip_id or 'tous les plans'} réglé à x={x}, y={y}."

    def zones_perdues(self, avant: set[tuple[int, ...]]) -> str:
        """Phrase à ajouter au résumé quand une correction ne peut plus s'afficher."""
        self.cues()
        visibles = {self.mots[i]["id"] for i in self.visibles()}
        perdues = [z["texte"] for z in self.reglages["texte"]
                   if tuple(z["mots"]) in avant - self.montrees and visibles & set(z["mots"])]
        return "".join(f" Correction « {t} » entamée ou séparée : texte d'origine repris." for t in perdues)

    def disjoindre(self, avant: Mapping[str, tuple[int, int]]) -> list[str]:
        """Aucune image jouée deux fois : un bord modifié s'arrête au plan voisin."""
        bornes = []
        ordre = sorted(self.plans, key=lambda p: (p["source_id"], p["in_ms"], p["out_ms"]))
        for a, b in zip(ordre, ordre[1:]):
            if a["source_id"] != b["source_id"] or a["out_ms"] <= b["in_ms"]:
                continue
            if a["out_ms"] != avant.get(a["id"], (None, None))[1]:
                a["out_ms"] = b["in_ms"]
                bornes.append(f"{a['id']} borné au plan voisin {b['id']}")
            elif b["in_ms"] != avant.get(b["id"], (None, None))[0]:
                b["in_ms"] = a["out_ms"]
                bornes.append(f"{b['id']} borné au plan voisin {a['id']}")
        return bornes

    def controler(self, lecture: Sequence[int], avant: Mapping[str, tuple[int, int]], ordre_libre: bool) -> None:
        """Refuse tout résultat qui rompt un invariant du montage."""
        obtenue = self.lecture()
        communs = set(lecture) & set(obtenue)
        if len(obtenue) != len(set(obtenue)):
            raise InvalidRequest("un mot serait entendu deux fois")
        if not ordre_libre and [i for i in lecture if i in communs] != [i for i in obtenue if i in communs]:
            raise InvalidRequest("l'ordre de lecture changerait")
        if any(p["out_ms"] <= p["in_ms"] for p in self.plans):
            raise InvalidRequest("un plan serait vide : mots trop rapprochés")
        ordre = sorted(self.plans, key=lambda p: (p["source_id"], p["in_ms"]))
        for a, b in zip(ordre, ordre[1:]):
            modifies = any((p["in_ms"], p["out_ms"]) != avant.get(p["id"]) for p in (a, b))
            if a["source_id"] == b["source_id"] and a["out_ms"] > b["in_ms"] and modifies:
                raise InvalidRequest("une partie de la source serait répétée")
        premiers = {self.mots[self.mots_du_plan(p)[0]]["id"] for p in self.plans if self.mots_du_plan(p)}
        montes = {self.mots[i]["id"] for i in obtenue}
        if set(self.reglages["scissions"]) & montes - premiers:
            raise InvalidRequest("une scission serait perdue")

    def bords(self) -> set[tuple[str, int]]:
        return {(p["source_id"], p[c]) for p in self.plans for c in ("in_ms", "out_ms")}

    def alertes_bords(self, avant: set[tuple[str, int]]) -> str:
        """Dit quand un nouveau bord tombe dans un mot, faute de creux entre deux mots."""
        montes, phrases = self.visibles(), ""
        for source, point in sorted(self.bords() - avant):
            for i, mot in enumerate(self.mots):
                if mot["source_id"] != source or not mot["debut_ms"] < point < mot["fin_ms"]:
                    continue
                ms = min(point - mot["debut_ms"], mot["fin_ms"] - point)
                nom = f"« {mot['texte'].strip()} » (mot {mot['id']})"
                phrases += (f" Pas de creux : le bord entre de {ms} ms dans {nom}." if i in montes
                            else f" Pas de creux : {ms} ms du mot retiré {nom} restent audibles.")
        return phrases

    def alerte_dates(self, operation: Mapping[str, Any]) -> str:
        """Signale les mots mal datés au bord d'un passage coupé ou déplacé."""
        if operation["op"] not in ("supprimer_mots", "retablir_mots", "deplacer_mots"):
            return ""
        a, b = self.rang[operation["premier_mot"]], self.rang[operation["dernier_mot"]]
        douteux = [str(self.mots[i]["id"]) for i in sorted({a - 1, a, b, b + 1})
                   if 0 <= i < len(self.mots) and self.suspect(i)]
        return f" Dates douteuses (mots {', '.join(douteux)}) : vérifier à l'écoute." if douteux else ""

    def _verifier(self, attendus: set[int]) -> None:
        """Refuse une coupe qui, arrondie à l'image, ne donne pas les mots voulus."""
        if not self.plans:
            raise InvalidRequest("le montage serait vide")
        if self.visibles() != attendus:
            raise InvalidRequest("mots trop rapprochés pour couper à cet endroit")

    # --- Document ----------------------------------------------------------

    def ecrire(self, document: dict[str, Any]) -> dict[str, Any]:
        """Reporte plans, mixage et sous-titres dans `document`, puis le valide."""

        def timecode(ms: int) -> str:
            secondes, images = divmod(ms * self.fps // 1000, self.fps)
            return f"{secondes // 3600:02d}:{secondes // 60 % 60:02d}:{secondes % 60:02d}:{images:02d}"

        video, audio, mixage, depart = [], [], [], 0
        for plan in self.plans:
            depart += plan["pause"]
            clip = {"id": plan["id"], "source_id": plan["source_id"], "in_ms": plan["in_ms"],
                    "out_ms": plan["out_ms"], "in_timecode": timecode(plan["in_ms"]),
                    "out_timecode": timecode(plan["out_ms"]), "start_ms": depart}
            if plan["pause"]:
                clip["pause_avant_ms"] = plan["pause"]
            son = "son-" + plan["id"].removeprefix("plan-")
            video.append(clip)
            audio.append({**clip, "id": son})
            mixage.append({**plan["mix"], "clip_id": son})
            depart += plan["out_ms"] - plan["in_ms"]
        actifs = self.reglages["actifs"]
        for piste in document["tracks"]:
            if piste["kind"] == "video":
                piste["clips"] = video
            elif piste["kind"] == "audio":
                piste["clips"] = audio
            elif piste["kind"] == "subtitle":
                piste["cues"] = self.cues() if actifs else []
        document["duration_ms"] = document["output"]["duration_ms"] = depart
        document["audio"]["mix"] = mixage
        document["subtitles"].update(burn_in=actifs, sidecar=actifs)
        document["correction"] = {k: v for k, v in self.reglages.items() if k != "actifs"}
        document["correction"]["cadrage"] = {p["id"]: p["cadre"] for p in self.plans if p["cadre"] != CENTRE}
        assert_valid_edit_document(document)
        return document


def _lire(document: Mapping[str, Any], mots: Sequence[Mapping[str, Any]]) -> _Montage:
    assert_valid_edit_document(document)
    pistes = {p["kind"]: p for p in document["tracks"]}
    if ("correction" not in document or document.get("transitions")
            or sorted(p["kind"] for p in document["tracks"]) != ["audio", "subtitle", "video"]):
        raise InvalidRequest("montage non corrigeable : il ne vient pas de document_initial")
    reglages = copy.deepcopy(dict(document["correction"]))
    cadrage = reglages.pop("cadrage")
    reglages.setdefault("scissions", [])
    reglages["actifs"] = bool(document["subtitles"]["burn_in"])
    montage = _Montage(mots, document["sources"], document["timebase"]["fps"], reglages)
    mixage = {e["clip_id"]: {k: v for k, v in e.items() if k != "clip_id"} for e in document["audio"]["mix"]}
    for clip, son in zip(pistes["video"]["clips"], pistes["audio"]["clips"]):
        montage.plans.append({"id": clip["id"], "source_id": clip["source_id"], "in_ms": clip["in_ms"],
                              "out_ms": clip["out_ms"], "mix": mixage[son["id"]],
                              "cadre": dict(cadrage.get(clip["id"], CENTRE)),
                              "pause": clip.get("pause_avant_ms", 0)})
    return montage


@_sans_surprise
def document_initial(
    mots: Sequence[Mapping[str, Any]],
    sources: Sequence[Mapping[str, Any]],
    pauses: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    production_id: str,
    ratio: str = "16:9",
    fps: int = 25,
    couper_ms: int = 700,
    marge_ms: int = 160,
    titre: Optional[str] = None,
) -> dict[str, Any]:
    """Premier montage : tous les mots, sans les silences d'au moins `couper_ms`.

    `sources` : sources du contrat de montage. `pauses` : silences mesurés
    ``{"source_id", "debut_ms", "fin_ms"}`` (`source_id` facultatif s'il n'y a
    qu'une source) ; sans eux, l'écart entre deux mots fait foi.
    """
    if ratio not in RATIOS:
        raise InvalidRequest(f"ratio {ratio!r} inconnu (attendus : {', '.join(RATIOS)})")
    if marge_ms < 0 or couper_ms < 2 * marge_ms:
        raise InvalidRequest("couper_ms doit valoir au moins deux fois marge_ms")
    reglages = {"couper_ms": couper_ms, "marge_ms": marge_ms, "gain_db": 0.0,
                "prochain_plan": 1, "texte": [], "cadrage_defaut": dict(CENTRE), "scissions": [],
                "actifs": True}
    montage = _Montage(mots, sources, fps, reglages)

    def silence(i: int) -> bool:
        a, b = montage.mots[i - 1], montage.mots[i]
        if pauses is None or a["source_id"] != b["source_id"]:
            return montage.pause_longue(i - 1, i, couper_ms)
        return any(min(p["fin_ms"], b["debut_ms"]) - max(p["debut_ms"], a["fin_ms"]) >= couper_ms
                   for p in pauses if p.get("source_id", a["source_id"]) == a["source_id"])

    debut = 0
    for i in range(1, len(montage.mots) + 1):
        if i == len(montage.mots) or silence(i):
            source, entree = montage.mots[debut]["source_id"], montage.avant(debut)
            if montage.plans and montage.plans[-1]["source_id"] == source:  # marges qui se touchent
                entree = max(entree, montage.plans[-1]["out_ms"])
            montage.plans.append(montage.nouveau_plan(source, entree, montage.apres(i - 1)))
            debut = i
    montage._verifier(set(range(len(montage.mots))))

    largeur, hauteur = RATIOS[ratio]
    document: dict[str, Any] = {
        "schema_version": "edit-document/v1", "production_id": production_id,
        "timebase": {"fps": fps, "unit": "ms"}, "ratio": {"name": ratio, "width": largeur, "height": hauteur},
        "sources": copy.deepcopy(list(sources)),
        "tracks": [{"id": "v", "kind": "video"}, {"id": "a", "kind": "audio"},
                   {"id": "s", "kind": "subtitle", "language": "fr-FR"}],
        "audio": {}, "subtitles": {"primary": "fr-FR", "languages": ["fr-FR"]},
        "provenance": {"sources_sha256": {s["id"]: s["sha256"] for s in sources},
                       "tool": "content_factory.correction"},
        "output": {"container": "mp4", "video_codec": "h264", "audio_codec": "aac",
                   "resolution": {"width": largeur, "height": hauteur}, "fps": fps},
    }
    if titre:
        document["title"] = titre
    return montage.ecrire(document)


def _clips_bout_a_bout(plans: Sequence[Mapping[str, Any]], fps: int) -> tuple[list, list, int]:
    """Plans sans paroles collés dans l'ordre : clips vidéo, clips audio et durée totale."""

    def timecode(ms: int) -> str:
        secondes, images = divmod(ms * fps // 1000, fps)
        return f"{secondes // 3600:02d}:{secondes // 60 % 60:02d}:{secondes % 60:02d}:{images:02d}"

    video, depart = [], 0
    for plan in plans:
        video.append({**plan, "in_timecode": timecode(plan["in_ms"]), "out_timecode": timecode(plan["out_ms"]),
                      "start_ms": depart})
        depart += plan["out_ms"] - plan["in_ms"]
    return video, [{**c, "id": "son-" + c["id"].removeprefix("plan-")} for c in video], depart


def _appliquer_sans_parole(document: Mapping[str, Any],
                           operations: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Comme :func:`appliquer`, pour les plans d'un montage sans paroles : aucun mot à protéger.

    Refuse un résultat qui couperait la voix off davantage qu'avant.
    """
    assert_valid_edit_document(document)
    nouveau = copy.deepcopy(dict(document))
    fps = nouveau["timebase"]["fps"]
    pas = 1000 // fps
    pistes = {p["kind"]: p for p in nouveau["tracks"]}
    plans = [{k: c[k] for k in ("id", "source_id", "in_ms", "out_ms")} for c in pistes["video"]["clips"]]
    resume = []
    for numero, operation in enumerate(operations, 1):
        nom = _verifier_operation(numero, operation)
        try:
            if nom not in SANS_PAROLE:
                raise InvalidRequest("montage sans paroles : aucun mot à corriger")
            clip_id = operation["clip_id"]
            ids = [p["id"] for p in plans]
            if clip_id not in ids:
                raise InvalidRequest(f"plan {clip_id!r} inconnu (plans : {', '.join(ids)})")
            rang = ids.index(clip_id)
            if nom == "raccourcir":
                plan, bord = plans[rang], operation["bord"]
                avant = plan["out_ms"] - plan["in_ms"]
                if bord == "debut":  # à l'image près, en retirant au moins la durée demandée
                    plan["in_ms"] = -(-(plan["in_ms"] + operation["ms"]) // pas) * pas
                else:
                    plan["out_ms"] = (plan["out_ms"] - operation["ms"]) // pas * pas
                if plan["out_ms"] <= plan["in_ms"]:
                    raise InvalidRequest(f"il ne resterait rien de {clip_id} : utiliser supprimer_plan")
                cote = "au début" if bord == "debut" else "à la fin"
                resume.append(f"{clip_id} raccourci {cote} de {avant - plan['out_ms'] + plan['in_ms']} ms.")
            elif nom == "supprimer_plan":
                if len(plans) == 1:
                    raise InvalidRequest("le montage serait vide")
                del plans[rang]
                resume.append(f"{clip_id} supprimé.")
            else:
                position = operation["position"]
                if position > len(plans):
                    raise InvalidRequest(f"position {position} hors du montage ({len(plans)} plans)")
                if position == rang + 1:
                    raise InvalidRequest(f"{clip_id} est déjà à la position {position}")
                plans.insert(position - 1, plans.pop(rang))
                resume.append(f"{clip_id} placé en position {position}.")
        except InvalidRequest as erreur:
            raise InvalidRequest(f"opération {numero} ({nom}) : {erreur}") from None
    pistes["video"]["clips"], pistes["audio"]["clips"], duree = _clips_bout_a_bout(plans, fps)
    if voix_off := nouveau.get("voix_off"):
        fin_voix, ancienne = voix_off["debut_ms"] + voix_off["duree_ms"], nouveau["duration_ms"]
        if max(0, fin_voix - duree) > max(0, fin_voix - ancienne):
            raise InvalidRequest(
                f"la voix off finit à {fin_voix} ms et le montage durerait {duree} ms : elle serait coupée. "
                f"Rien n'est changé. Retirer au plus {max(0, ancienne - fin_voix) // pas * pas} ms, ou revenir "
                "à la version sans voix (revenir_a), corriger, puis reposer la voix")
    nouveau["duration_ms"] = nouveau["output"]["duration_ms"] = duree
    assert_valid_edit_document(nouveau)
    return nouveau, resume


def _verifier_operation(numero: int, operation: Any) -> str:
    """Nom de l'opération, une fois sa forme contrôlée."""
    nom = operation.get("op") if isinstance(operation, Mapping) else None
    if not isinstance(nom, str) or nom not in _OPERATIONS:
        raise InvalidRequest(f"opération {numero} inconnue")
    if not all(isinstance(k, str) and (not isinstance(v, int) or -ENTIER_MAX <= v <= ENTIER_MAX)
               for k, v in operation.items()):
        raise InvalidRequest(f"opération {numero} ({nom}) : champ mal formé ou nombre hors limites")
    if erreurs := validate_instance(operation, _OPERATIONS[nom]):
        raise InvalidRequest(f"opération {numero} ({nom}) : {'; '.join(erreurs)}")
    return nom


@_sans_surprise
def document_sans_parole(
    sources: Sequence[Mapping[str, Any]],
    *,
    production_id: str,
    ratio: str = "16:9",
    fps: int = 25,
    titre: Optional[str] = None,
) -> dict[str, Any]:
    """Montage sans paroles, demandé par l'appelant : chaque source entière (à l'image près), sans sous-titre.

    Il n'a ni mots ni réglages de correction : seuls ses plans se corrigent (:data:`SANS_PAROLE`).
    """
    if ratio not in RATIOS:
        raise InvalidRequest(f"ratio {ratio!r} inconnu (attendus : {', '.join(RATIOS)})")
    pas, plans = 1000 // fps, []
    for rang, source in enumerate(sources, 1):
        fin = source["duration_ms"] // pas * pas
        if not fin:
            raise InvalidRequest(f"source {source['id']} plus courte qu'une image")
        plans.append({"id": f"plan-{rang}", "source_id": source["id"], "in_ms": 0, "out_ms": fin})
    video, audio, depart = _clips_bout_a_bout(plans, fps)
    largeur, hauteur = RATIOS[ratio]
    document: dict[str, Any] = {
        "schema_version": "edit-document/v1", "production_id": production_id, "sans_parole": True,
        "timebase": {"fps": fps, "unit": "ms"}, "duration_ms": depart,
        "ratio": {"name": ratio, "width": largeur, "height": hauteur},
        "sources": copy.deepcopy(list(sources)),
        "tracks": [{"id": "v", "kind": "video", "clips": video},
                   {"id": "a", "kind": "audio", "clips": audio},
                   {"id": "s", "kind": "subtitle", "language": "fr-FR", "cues": []}],
        "audio": {"mix": []}, "subtitles": {"primary": "fr-FR", "burn_in": False, "sidecar": False},
        "provenance": {"sources_sha256": {s["id"]: s["sha256"] for s in sources},
                       "tool": "content_factory.correction"},
        "output": {"container": "mp4", "video_codec": "h264", "audio_codec": "aac",
                   "resolution": {"width": largeur, "height": hauteur}, "fps": fps, "duration_ms": depart},
    }
    if titre:
        document["title"] = titre
    assert_valid_edit_document(document)
    return document


def _zones_ecrites(document: Mapping[str, Any]) -> set[tuple[int, ...]]:
    """Zones corrigées affichées par les sous-titres du document, même écrit par une version antérieure."""
    textes = {w["id"]: w["text"] for p in document["tracks"] if p["kind"] == "subtitle"
              for c in p["cues"] for w in c["words"]}
    return {tuple(z["mots"]) for z in document["correction"]["texte"]
            if all(i in textes for i in z["mots"]) and textes[z["mots"][0]] == z["texte"]
            and not any(textes[i] for i in z["mots"][1:])}


@_sans_surprise
def appliquer(
    document: Mapping[str, Any],
    mots: Sequence[Mapping[str, Any]],
    operations: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Applique les opérations, dans l'ordre, et retourne (nouveau document, résumé).

    Tout ou rien : la première opération impossible lève
    :class:`InvalidRequest` et `document` n'est jamais modifié.
    """
    if not isinstance(operations, (list, tuple)) or not operations:
        raise InvalidRequest("liste d'opérations non vide attendue")
    if document.get("sans_parole"):
        return _appliquer_sans_parole(document, operations)
    montage = _lire(document, mots)
    resume = []
    ecrites = _zones_ecrites(document)
    for numero, operation in enumerate(operations, 1):
        nom = _verifier_operation(numero, operation)
        montage.cues()
        montrees = montage.montrees | (ecrites if numero == 1 else set())
        bords, plans = montage.bords(), {p["id"]: (p["in_ms"], p["out_ms"]) for p in montage.plans}
        lecture, pauses = montage.lecture(), montage.pauses()
        try:
            phrase = getattr(montage, nom)(**{k: v for k, v in operation.items() if k != "op"})
            bornes = montage.disjoindre(plans)
            if nom == "rallonger" and {p["id"]: (p["in_ms"], p["out_ms"]) for p in montage.plans} == plans:
                raise InvalidRequest(f"{operation['clip_id']} bute sur le plan voisin")
            montage.controler(lecture, plans, nom in ("deplacer_plan", "deplacer_mots"))
            if nom == "rallonger":
                phrase += f" {', '.join(bornes)}." if bornes else ""
                (a, b), clip = plans[operation["clip_id"]], montage.plans[montage.rang_plan(operation["clip_id"])]
                ajout = clip["out_ms"] - clip["in_ms"] - (b - a)
                if ajout < operation["ms"]:
                    phrase += (f" {ajout} ms ajoutées sur {operation['ms']} demandées : la suite est déjà montée, "
                               "derrière une scission ou hors de la source.")
        except InvalidRequest as erreur:
            raise InvalidRequest(f"opération {numero} ({nom}) : {erreur}") from None
        crees = [p["id"] for p in montage.plans if p["id"] not in plans]
        phrase += f" Plans créés : {', '.join(crees)}." if crees else ""
        if nom != "ajouter_pause":
            phrase += montage.pauses_deplacees(pauses)
        resume.append(phrase + montage.zones_perdues(montrees) + montage.alertes_bords(bords)
                      + montage.alerte_dates(operation))
    return montage.ecrire(copy.deepcopy(dict(document))), resume


@_sans_surprise
def lire_montage(document: Mapping[str, Any], mots: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Phrases, plans, mots et sous-titres avec leurs identifiants, pour savoir quoi corriger."""
    montage = _lire(document, mots)
    ids = [m["id"] for m in montage.mots]
    depart, plans, plan_du_mot = 0, [], {}
    for plan in montage.plans:
        dedans = montage.mots_du_plan(plan)
        depart += plan["pause"]
        plan_du_mot.update({i: plan["id"] for i in dedans})
        plans.append({"id": plan["id"], "source_id": plan["source_id"], "start_ms": depart,
                      "in_ms": plan["in_ms"], "out_ms": plan["out_ms"], "gain_db": plan["mix"]["gain_db"],
                      **plan["cadre"], "mots": [ids[i] for i in dedans],
                      **({"pause_avant_ms": plan["pause"]} if plan["pause"] else {})})
        depart += plan["out_ms"] - plan["in_ms"]
    cues = montage.cues() if montage.reglages["actifs"] else []
    cue_du_mot = {w["id"]: c["words"][0]["id"] for c in cues for w in c["words"]}
    lecture = montage.lecture()
    textes = dict(zip(lecture, montage._textes(lecture)[0]))
    textes.update({montage.rang[w["id"]]: w["text"] for c in cues for w in c["words"]})
    phrases = [{"texte": " ".join(textes[i] for i in phrase if textes[i]),
                "mots": [ids[i] for i in phrase],
                "plans": list(dict.fromkeys(plan_du_mot[i] for i in phrase)),
                "sous_titres": list(dict.fromkeys(cue_du_mot[ids[i]] for i in phrase if ids[i] in cue_du_mot)),
                "mots_suspects": [ids[i] for i in phrase if montage.suspect(i)]}
               for phrase in montage.phrases()]
    montes = set(lecture)
    return {
        "duree_ms": depart,
        "phrases": phrases,
        "plans": plans,
        "mots": [{"id": m["id"], "texte": m["texte"], "visible": i in montes,
                  "duree_suspecte": montage.suspect(i)} for i, m in enumerate(montage.mots)],
        "sous_titres": [{"id": c["words"][0]["id"], "in_ms": c["in_ms"], "out_ms": c["out_ms"],
                         "texte": c["text"], "mots": [w["id"] for w in c["words"]]} for c in cues],
    }
