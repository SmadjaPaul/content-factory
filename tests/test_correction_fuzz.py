"""Fuzz des corrections sur les dates de mots réelles (PRD-209).

L'oracle ne relit pas l'état interne du moteur : il calcule lui-même l'ordre
demandé et compare avec le document produit. La suite joue un petit nombre de
graines ; `python3 -m tests.test_correction_fuzz 2400` en joue davantage, sur
tous les cœurs.
"""

import copy
import random
import re
import sys
import unittest
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

from content_factory.correction import _OPERATIONS, appliquer, document_initial, lire_montage
from content_factory.edit import validate_edit_document
from content_factory.errors import InvalidRequest
from tests.test_correction import PRODUCTION, REEL, piste, source

GRAINES, PAS = 40, 25


class Ecart(AssertionError):
    pass


def extrait(hasard, nombre):
    """Mots réels, d'une ou deux sources, ids non contigus ; montage à 25 ou 50 images/s."""
    depart, pas = hasard.randrange(len(REEL["mots"]) - nombre + 1), hasard.choice([1, 3])
    coupe = hasard.choice([nombre, nombre // 2])
    mots = [{"id": 2 + pas * k, "source_id": "src-1" if k < coupe else "src-2", "texte": t, "debut_ms": a, "fin_ms": b}
            for k, (t, a, b) in enumerate(REEL["mots"][depart:depart + nombre])]
    sources = [source(f"src-{n}", REEL["duree_ms"], n) for n in (1, 2)]
    pauses = [{"source_id": s["id"], "debut_ms": a, "fin_ms": b} for s in sources for a, b in REEL["pauses"]]
    return mots, document_initial(mots, sources, hasard.choice([pauses, None]), production_id=PRODUCTION,
                                  fps=hasard.choice([25, 50]))


def exige(condition, message):
    if not condition:
        raise Ecart(message)


class Vue:
    """Ce qu'un document fait voir et entendre."""

    def __init__(self, document, mots):
        lu = lire_montage(document, mots)
        self.document, self.mots = document, mots
        self.plans = [(p["id"], p["in_ms"], p["out_ms"], p["mots"], p["source_id"]) for p in lu["plans"]]
        self.source = {m["id"]: m["source_id"] for m in mots}
        self.reglages = {i: (p["gain_db"], p["x"], p["y"]) for p in lu["plans"] for i in p["mots"]}
        self.actifs = document["subtitles"]["burn_in"]
        self.zones = {tuple(z["mots"]): z["texte"] for z in document["correction"]["texte"]}
        self.cues = piste(document, "subtitle")["cues"]
        self.textes = {w["id"]: w["text"] for c in self.cues for w in c["words"]}
        # L'ordre entendu est recalculé depuis les seules bornes des clips.
        self.ordre = [m["id"] for c in piste(document, "video")["clips"] for m in mots
                      if c["source_id"] == m["source_id"] and c["in_ms"] <= (m["debut_ms"] + m["fin_ms"]) / 2 < c["out_ms"]]

    def pauses(self):
        return sum(c.get("pause_avant_ms", 0) for c in piste(self.document, "video")["clips"])

    def dit(self, ids):
        return " ".join(self.textes[i] for i in ids if self.textes[i])

    def sons(self):
        plages = []
        for clef, debut, fin in sorted((p[4], *p[1:3]) for p in self.plans):
            if plages and plages[-1][0] == clef and plages[-1][2] == debut:
                plages[-1][2] = fin
            else:
                plages.append([clef, debut, fin])
        return plages

    def controler(self):
        exige(not validate_edit_document(self.document), "document invalide")
        exige(len(self.ordre) == len(set(self.ordre)), "mot doublé")
        exige(self.ordre == [i for p in self.plans for i in p[3]], "lecture différente du son monté")
        bornes = sorted((p[4], *p[1:3]) for p in self.plans)
        exige(all(a < b for _, a, b in bornes), "plan vide")
        exige(all(a[0] != b[0] or a[2] <= b[1] for a, b in zip(bornes, bornes[1:])), "intervalle de la source répété")
        depart = 0
        for clip, son in zip(piste(self.document, "video")["clips"], piste(self.document, "audio")["clips"]):
            exige(clip.get("pause_avant_ms") == son.get("pause_avant_ms"), "pause différente entre image et son")
            depart += clip.get("pause_avant_ms", 0)
            exige(clip["start_ms"] == son["start_ms"] == depart, "trou ou chevauchement")
            exige((clip["in_ms"], clip["out_ms"]) == (son["in_ms"], son["out_ms"]), "son décalé de l'image")
            depart += clip["out_ms"] - clip["in_ms"]
        exige(depart == self.document["duration_ms"], "durée fausse")
        fin = 0
        for cue in self.cues:
            exige(fin <= cue["in_ms"] < cue["out_ms"] <= depart, "sous-titres qui se chevauchent")
            exige(cue["text"].strip() and cue["text"] == " ".join(w["text"] for w in cue["words"] if w["text"]),
                  "texte affiché différent des mots")
            fin = cue["out_ms"]
        if not self.actifs:
            return
        exige([w["id"] for c in self.cues for w in c["words"]] == self.ordre, "sous-titres hors de l'ordre")
        for zone, texte in self.zones.items():
            if zone in {tuple(self.ordre[k:k + len(zone)]) for k in range(len(self.ordre))}:
                exige(self.dit(zone) == texte, f"texte corrigé ignoré : {texte}")


def sans_pause(avant, apres, operation, posee):
    """Le même montage, scindé au même mot mais sans ce temps, donne les mêmes lignes aux mêmes instants."""
    mot, base = operation["avant_mot"], avant.document
    for op in ({"op": "ajouter_pause", "avant_mot": mot, "duree_ms": 0}, {"op": "scinder_plan", "avant_mot": mot}):
        try:
            base = appliquer(base, avant.mots, [op])[0]
        except InvalidRequest:  # pas de pause à retirer, ou un plan commence déjà là
            pass
    base = Vue(base, avant.mots)
    instant = next(c["start_ms"] for c in piste(base.document, "video")["clips"]
                   if c["id"] == next(p[0] for p in base.plans if p[3] and p[3][0] == mot))
    exige([(c["text"], [w["id"] for w in c["words"]]) for c in base.cues]
          == [(c["text"], [w["id"] for w in c["words"]]) for c in apres.cues], "sous-titres changés")
    rang = base.ordre.index(mot)
    suite = set(base.ordre[rang:])
    for a, b in zip(base.cues, apres.cues):
        ids = {w["id"] for w in a["words"]}
        entree, sortie = a["in_ms"], a["out_ms"]
        if ids <= suite:
            entree, sortie = max(entree, instant) + posee, sortie + posee
        elif ids & suite:  # à cheval : la ligne couvre la pause
            sortie += posee
        else:
            sortie = min(sortie, instant)
        exige((b["in_ms"], b["out_ms"]) == (entree, sortie),
              f"sous-titre mal décalé : {(b['in_ms'], b['out_ms'])} au lieu de {(entree, sortie)}")


def comparer(avant, apres, operation, resume):
    """L'effet obtenu est l'effet demandé, et rien d'autre."""
    nom, ordre, obtenu = operation["op"], avant.ordre, apres.ordre
    plage = set(range(operation.get("premier_mot", 0), operation.get("dernier_mot", -1) + 1)) & set(avant.source)
    bloc = [i for i in ordre if i in plage]
    if nom == "supprimer_mots":
        exige(obtenu == [i for i in ordre if i not in plage], "suppression : ordre ou mots faux")
    elif nom == "supprimer_plan":
        exige(obtenu == [i for p in avant.plans if p[0] != operation["clip_id"] for i in p[3]], "plan mal supprimé")
    elif nom == "retablir_mots":
        exige(set(obtenu) == set(ordre) | plage, "rétablissement : mot perdu ou en trop")
        exige([i for i in obtenu if i in ordre] == ordre, "rétablissement : ordre changé")
        exige(ordre != sorted(ordre) or obtenu == sorted(obtenu), "rétablissement : mots remis au mauvais endroit")
    elif nom == "deplacer_mots":
        reste = [i for i in ordre if i not in plage]
        k = len(reste) if operation["avant_mot"] is None else reste.index(operation["avant_mot"])
        exige(obtenu == reste[:k] + bloc + reste[k:], "déplacement : ordre faux")
        exige(avant.sons() == apres.sons(), "déplacement : son changé")
    elif nom == "deplacer_plan":
        plans = [p for p in avant.plans if p[0] != operation["clip_id"]]
        plans.insert(operation["position"] - 1, next(p for p in avant.plans if p[0] == operation["clip_id"]))
        exige(apres.plans == plans, "plan mal déplacé")
    elif nom in ("rallonger", "raccourcir"):
        ici, la = ({p[0]: p for p in v.plans} for v in (avant, apres))
        a, b = ici.pop(operation["clip_id"]), la.pop(operation["clip_id"])
        exige(ici == la and [p[0] for p in avant.plans] == [p[0] for p in apres.plans], "un autre plan a changé")
        fixe, bouge = (2, 1) if operation["bord"] == "debut" else (1, 2)
        exige(a[fixe] == b[fixe] and a[bouge] != b[bouge], "mauvais bord")
        exige((b[2] - b[1] > a[2] - a[1]) == (nom == "rallonger"), "mauvais sens")
        court, long = sorted((a[3], b[3]), key=len)
        exige(court == (long[-len(court):] if fixe == 2 else long[:len(court)]), "mots du plan faux")
    else:
        exige(obtenu == ordre, f"{nom} : ordre changé")
        exige(avant.sons() == apres.sons(), f"{nom} : son changé")
        if nom not in ("scinder_plan", "ajouter_pause"):
            exige([p[:3] for p in avant.plans] == [p[:3] for p in apres.plans], f"{nom} : plans changés")
    perdu = avant.pauses() - apres.pauses()
    if nom == "ajouter_pause" and operation["duree_ms"] == 0:
        exige(perdu > 0 and apres.document["duration_ms"] == avant.document["duration_ms"] - perdu, "retrait faux")
    elif nom == "ajouter_pause":
        clip = next(p for p in apres.plans if p[3] and p[3][0] == operation["avant_mot"])
        posee = next(c["pause_avant_ms"] for c in piste(apres.document, "video")["clips"] if c["id"] == clip[0])
        exige(operation["duree_ms"] <= posee < operation["duree_ms"] + 40, "durée de pause fausse")
        exige(apres.document["duration_ms"] - avant.document["duration_ms"] == -perdu, "durée non décalée d'autant")
        sans_pause(avant, apres, operation, posee)
    elif nom in ("supprimer_mots", "supprimer_plan"):
        dites = sum(map(int, re.findall(r"Pause de (\d+) ms avant le mot \d+ retirée", resume)))
        exige(perdu == dites, "pause perdue sans message")
    else:
        exige(perdu == 0, f"{nom} : pause perdue")
    if nom not in ("volume", "cadrer"):
        exige(all(apres.reglages[i] == avant.reglages[i] for i in obtenu if i in avant.reglages), "réglages changés")
    # Textes : chaque changement est demandé, dit, ou ramène une correction.
    if not (avant.actifs and apres.actifs):
        return
    cibles = set()
    if nom == "corriger_texte":
        cibles = set(bloc)
        exige(apres.dit(bloc).split() == operation["texte"].split(), "texte demandé non affiché")
    elif nom == "corriger_sous_titre":
        ligne = next([w["id"] for w in c["words"]] for c in avant.cues
                     if operation["sous_titre_id"] in {w["id"] for w in c["words"]})
        cibles = set(ligne)
        exige(apres.dit(ligne).split() == operation["texte"].split(), "sous-titre demandé non affiché")
    revenus = {i for z, t in apres.zones.items() if avant.zones.get(z) == t
               and all(k in apres.textes for k in z) and apres.dit(z) == t for i in z}
    dites = {i for z, t in avant.zones.items() if f"Correction « {t} »" in resume for i in z}
    for i in set(ordre) & set(obtenu) - cibles - revenus - dites:
        exige(avant.textes[i] == apres.textes[i], f"texte du mot {i} changé sans message")
    for zone, texte in avant.zones.items():
        if zone not in apres.zones and not set(zone) <= cibles:
            exige(set(zone) <= dites, f"correction « {texte} » abandonnée sans message")


def refus_abusif(vue, operation):
    """Corriger des mots montés qui se suivent doit marcher, sauf zone affichée prise en partie."""
    if operation["op"] != "corriger_texte" or not vue.actifs:
        return False
    plage = range(operation["premier_mot"], operation["dernier_mot"] + 1)
    places = [k for k, i in enumerate(vue.ordre) if i in plage]
    if not places or places[-1] - places[0] != len(places) - 1:
        return False
    bloc = {vue.ordre[k] for k in places}
    montrees = {z for z in vue.zones if z in {tuple(vue.ordre[k:k + len(z)]) for k in range(len(vue.ordre))}}
    return (len({vue.source[i] for i in bloc}) == 1 and vue.dit([vue.ordre[k] for k in places]) != operation["texte"]
            and all(not bloc & set(z) or set(z) <= bloc for z in montrees))


def operation(hasard, vue):
    ids, total = [m["id"] for m in vue.mots], len(vue.mots)
    plan = hasard.choice(vue.plans)[0]
    i = hasard.randrange(total)
    j = min(total - 1, i + hasard.choice([0, 0, 1, 2, 4, 9]))
    if hasard.random() < 0.4 and vue.document["correction"]["scissions"]:  # près d'une scission
        i = max(0, ids.index(hasard.choice(vue.document["correction"]["scissions"])) - hasard.randrange(3))
        j = min(total - 1, i + hasard.randrange(5))
    fin = ids[min(total - 1, j + hasard.choice([0, 3, 30]))]
    i, j = ids[i], ids[j]
    bord = {"clip_id": plan, "bord": hasard.choice(["debut", "fin"])}
    tous = hasard.choice([plan, plan, None])
    texte = " ".join(hasard.choice(["mot", "corrigé", "très", "a-b", "anticonstitutionnellement"])
                     for _ in range(hasard.choice([1, 2, 3, 6, 9])))
    champs = {
        "supprimer_mots": {"premier_mot": i, "dernier_mot": j},
        "retablir_mots": {"premier_mot": i, "dernier_mot": fin},
        "rallonger": {**bord, "ms": hasard.choice([1, 40, 300, 1500, 8000])},
        "raccourcir": {**bord, "ms": hasard.choice([1, 40, 300, 1500])},
        "supprimer_plan": {"clip_id": plan},
        "deplacer_plan": {"clip_id": plan, "position": hasard.randint(1, len(vue.plans))},
        "corriger_sous_titre": {"sous_titre_id": i, "texte": texte},
        "corriger_texte": {"premier_mot": i, "dernier_mot": j, "texte": texte},
        "scinder_plan": {"avant_mot": i},
        "ajouter_pause": {"avant_mot": i, "duree_ms": hasard.choice([0, 100, 130, 600, 2000])},
        "deplacer_mots": {"premier_mot": i, "dernier_mot": j,
                          "avant_mot": hasard.choice([None, hasard.choice(ids), hasard.choice(ids)])},
        "activer_sous_titres": {"actif": not vue.actifs},
        "volume": {"clip_id": tous, "gain_db": hasard.randint(-20, 6)},
        "cadrer": {"clip_id": tous, "x": hasard.choice([0, 0.3, 1]), "y": 0.5},
    }
    nom = hasard.choice([n for n in champs if n != "activer_sous_titres"] * 3 + ["activer_sous_titres"])
    if not vue.actifs and hasard.random() < 0.5:
        nom = "activer_sous_titres"
    return {"op": nom, **champs[nom]}


def sequence(graine, pas=PAS, nombre=None):
    """Joue une séquence sur un extrait de `nombre` mots ; compte les opérations faites et refusées."""
    hasard = random.Random(graine)
    nombre = nombre or hasard.choice([12, 30, 60])
    mots, document = extrait(hasard, nombre)
    vue, bilan, journal, scindes = Vue(document, mots), Counter(), [], set()
    vue.controler()
    for _ in range(pas):
        op = operation(hasard, vue)
        journal.append(op)
        original = copy.deepcopy(vue.document)
        try:
            nouveau, resume = appliquer(vue.document, mots, [op])
        except InvalidRequest as erreur:
            exige("mal formée" not in str(erreur), f"graine {graine} : {erreur}\n{journal}")
            exige(original == vue.document, "document source modifié")
            exige(not refus_abusif(vue, op), f"graine {graine} : refus abusif {erreur}\n{journal}")
            bilan[op["op"], "refus"] += 1
            journal.pop()
            continue
        try:
            exige(original == vue.document, "document source modifié")
            suite = Vue(nouveau, mots)
            suite.controler()
            comparer(vue, suite, op, resume[0])
            scindes |= {op["avant_mot"]} if op["op"] == "scinder_plan" else set()
            perdues = scindes & set(suite.ordre) - {p[3][0] for p in suite.plans if p[3]}
            exige(not perdues, f"scission demandée puis refusionnée : {perdues}")
        except Ecart as ecart:
            raise Ecart(f"graine {graine} : {ecart}\nrésumé : {resume[0]}\nopérations : {journal}") from None
        bilan[op["op"], "fait"] += 1
        vue = suite
    if journal:  # les mêmes opérations en un seul appel donnent le même document
        exige(appliquer(document, mots, journal)[0] == vue.document, f"graine {graine} : lot différent\n{journal}")
    return bilan


def essai(graine):
    try:
        return sequence(graine), None
    except Exception as erreur:  # noqa: BLE001 - toute panne est un échec du fuzz
        return Counter(), f"{type(erreur).__name__} {erreur}"


class TestFuzzReel(unittest.TestCase):
    def test_sequences_a_graine_fixe(self):
        bilan = Counter()
        for graine in range(GRAINES):
            bilan += sequence(graine)
        self.assertEqual(set(_OPERATIONS), {nom for nom, issue in bilan if issue == "fait"})

    def test_transcription_entiere(self):
        self.assertTrue(sequence(1, 12, len(REEL["mots"])))


if __name__ == "__main__":
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 2400
    premiere = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
    with ProcessPoolExecutor() as groupe:
        issues = list(groupe.map(essai, range(premiere, premiere + total), chunksize=8))
    comptes = sum((b for b, _ in issues), Counter())
    echecs = [e for _, e in issues if e]
    print(f"{total} séquences, {len(echecs)} échec(s)")
    for nom in sorted(_OPERATIONS):
        print(f"  {nom} : {comptes[nom, 'fait']} faites, {comptes[nom, 'refus']} refusées")
    print("\n\n".join(echecs[:5]))
    sys.exit(bool(echecs))
