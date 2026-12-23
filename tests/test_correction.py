"""Correction d'un montage par opérations (PRD-209)."""

import copy
import json
import random
import unittest

from content_factory.correction import appliquer, document_initial, lire_montage, schema
from content_factory.edit import validate_edit_document
from content_factory.errors import InvalidRequest
from content_factory.schema import validate_instance
from tests import test_commandes

PRODUCTION = "prod_" + "0" * 31 + "1"


def source(ident="cam", duree=20_000, numero=1):
    sha = str(numero) * 64
    return {"id": ident, "media_asset_id": "asset_" + str(numero) * 32, "sha256": sha,
            "object_ref": {"bucket": "b", "key": ident}, "duration_ms": duree}


def transcription(phrases, source_id="cam", premier=0):
    """phrases : [(début de la phrase en ms, texte)] ; 300 ms par mot, 100 ms entre deux."""
    mots = []
    for debut, texte in phrases:
        for k, mot in enumerate(texte.split()):
            mots.append({"id": premier + len(mots), "source_id": source_id, "texte": mot,
                         "debut_ms": debut + 400 * k, "fin_ms": debut + 400 * k + 300})
    return mots


# Ids : 0-3 « Bonjour à toutes et… », 4-7, 8-11. Deux silences longs.
MOTS = transcription([(1000, "Bonjour à tous ici."), (5000, "On parle de montage."),
                      (10_000, "Merci et à bientôt.")])


def montage(mots=MOTS, sources=None, **options):
    return document_initial(mots, sources or [source()], production_id=PRODUCTION, **options)


def piste(document, genre):
    return next(p for p in document["tracks"] if p["kind"] == genre)


def bornes(document):
    return [(c["id"], c["in_ms"], c["out_ms"]) for c in piste(document, "video")["clips"]]


def textes(document):
    return [c["text"] for c in piste(document, "subtitle")["cues"]]


def visibles(document, mots):
    return [m["id"] for m in lire_montage(document, mots)["mots"] if m["visible"]]


class Cas(unittest.TestCase):
    def appliquer(self, document, *operations, mots=MOTS):
        original = copy.deepcopy(document)
        nouveau, resume = appliquer(document, mots, list(operations))
        self.assertEqual(original, document, "le document source a été modifié")
        self.assertEqual(len(operations), len(resume))
        self.invariants(nouveau, mots)
        return nouveau

    def refuse(self, document, *operations, mots=MOTS, motif=""):
        original = copy.deepcopy(document)
        with self.assertRaisesRegex(InvalidRequest, motif):
            appliquer(document, mots, list(operations))
        self.assertEqual(original, document)

    def invariants(self, document, mots):
        self.assertEqual([], validate_edit_document(document))
        pas = {25: 40, 50: 20}[document["timebase"]["fps"]]
        cues = piste(document, "subtitle")["cues"]
        source_de = {m["id"]: m["texte"] for m in mots}
        origine = [" ".join(source_de[w["id"]] for w in c["words"]) for c in cues]
        corriges = {i for z in document["correction"]["texte"] for i in z["mots"]}
        for k, cue in enumerate(cues):
            if len(cue["words"]) > 1 and not corriges & {w["id"] for w in cue["words"]}:
                self.assertLessEqual(len(cue["text"]), 42, cue["text"])
            if len(cues) > 1 and cue["out_ms"] - cue["in_ms"] < 700:  # brève : aucune voisine ne pouvait l'accueillir
                for voisine in origine[max(0, k - 1):k] + origine[k + 1:k + 2]:
                    self.assertGreater(len(voisine) + 1 + len(origine[k]), 42, (voisine, origine[k]))
        clips = piste(document, "video")["clips"]
        self.assertEqual(len(clips), len({c["id"] for c in clips}))
        depart = 0
        for clip, son in zip(clips, piste(document, "audio")["clips"]):
            self.assertEqual(depart, clip["start_ms"], "trou ou chevauchement")
            self.assertEqual((clip["in_ms"], clip["out_ms"], depart), (son["in_ms"], son["out_ms"], son["start_ms"]))
            depart += clip["out_ms"] - clip["in_ms"]
            for bord in (clip["in_ms"], clip["out_ms"]):
                for i, mot in enumerate(mots):
                    if mot["source_id"] != clip["source_id"] or not mot["debut_ms"] < bord < mot["fin_ms"]:
                        continue
                    # Toléré seulement si la pause voisine ne contient aucune image.
                    debut = bord - mot["debut_ms"] < mot["fin_ms"] - bord
                    autre = mots[i - 1 if debut else i + 1]
                    bas, haut = (autre["fin_ms"], mot["debut_ms"]) if debut else (mot["fin_ms"], autre["debut_ms"])
                    self.assertGreater(-(-bas // pas) * pas, haut // pas * pas, f"bord {bord} dans {mot}")
                    self.assertLess(min(bord - mot["debut_ms"], mot["fin_ms"] - bord), pas)
        self.assertEqual(depart, document["duration_ms"])
        montes = set(visibles(document, mots))
        lecture = [i for plan in lire_montage(document, mots)["plans"] for i in plan["mots"]]
        self.assertEqual(montes, set(lecture))
        self.assertEqual([s["id"] for s in piste(document, "audio")["clips"]],
                         [e["clip_id"] for e in document["audio"]["mix"]])
        cues = piste(document, "subtitle")["cues"]
        if document["subtitles"]["burn_in"]:
            vus = [w["id"] for c in cues for w in c["words"]]
            self.assertCountEqual(set(vus), vus)
            self.assertEqual(lecture, vus, "sous-titres hors de l'ordre de lecture, ou parole sans sous-titre")
            self.assertTrue(all(c["text"].strip() for c in cues))
        else:
            self.assertEqual([], cues)


class TestMontageInitial(Cas):
    def test_silences_retires_avec_marges(self):
        document = montage()
        self.invariants(document, MOTS)
        self.assertEqual([("plan-1", 840, 2680), ("plan-2", 4840, 6680), ("plan-3", 9840, 11680)], bornes(document))
        self.assertEqual(3 * 1840, document["duration_ms"])
        self.assertEqual(["Bonjour à tous ici.", "On parle de montage.", "Merci et à bientôt."], textes(document))
        self.assertEqual("00:00:00:21", piste(document, "video")["clips"][0]["in_timecode"])

    def test_50_images_et_9_16(self):
        document = montage(fps=50, ratio="9:16")
        self.invariants(document, MOTS)
        self.assertEqual({"width": 1080, "height": 1920}, document["output"]["resolution"])

    def test_lignes_courtes(self):
        mots = transcription([(0, " ".join(["abcdefgh"] * 40))])
        cues = piste(montage(mots, [source(duree=30_000)]), "subtitle")["cues"]
        self.assertGreater(len(cues), 5)
        for cue in cues:
            self.assertLessEqual(len(cue["text"]), 42)
            self.assertLessEqual(cue["out_ms"] - cue["in_ms"], 6000)

    def test_six_secondes_au_plus(self):
        mots = [{"id": i, "source_id": "cam", "texte": "a", "debut_ms": i * 900, "fin_ms": i * 900 + 500}
                for i in range(20)]
        for cue in piste(montage(mots, couper_ms=1000), "subtitle")["cues"]:
            self.assertLessEqual(cue["out_ms"] - cue["in_ms"], 6000)

    def test_les_pauses_mesurees_font_foi(self):
        # Un seul des deux écarts est un silence réel (l'autre : un rire).
        document = montage(pauses=[{"debut_ms": 2500, "fin_ms": 4800}])
        self.assertEqual(2, len(bornes(document)))
        self.assertEqual(1, len(bornes(montage(pauses=[]))))

    def test_deux_sources(self):
        mots = MOTS + transcription([(1000, "Une autre prise.")], "b", premier=100)
        sources = [source(), source("b", numero=2)]
        document = montage(mots, sources)
        self.invariants(document, mots)
        self.assertEqual(["cam", "cam", "cam", "b"], [c["source_id"] for c in piste(document, "video")["clips"]])

    def test_entrees_invalides(self):
        for mots, options in (([], {}), (MOTS[::-1], {}), ([MOTS[0], MOTS[0]], {}),
                              (MOTS, {"ratio": "1:1"}), (MOTS, {"marge_ms": 500}), (MOTS, {"fps": 29.97}),
                              (MOTS, {"fps": 30}), (MOTS, {"fps": 24}), (MOTS, {"couper_ms": "x"}),
                              ([None], {}), ([{**MOTS[0], "id": 10**5000}], {}), ([{**MOTS[0], "source_id": []}], {}),
                              ([{**MOTS[0], "fin_ms": 10**30}], {})):
            with self.assertRaises(InvalidRequest):
                montage(mots, **options)


class TestOperations(Cas):
    def setUp(self):
        self.document = montage()

    def test_supprimer_au_milieu_coupe_le_plan(self):
        nouveau = self.appliquer(self.document, {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 6})
        self.assertEqual([("plan-1", 840, 2680), ("plan-2", 4840, 5400), ("plan-4", 6120, 6680),
                          ("plan-3", 9840, 11680)], bornes(nouveau))
        self.assertEqual(["Bonjour à tous ici.", "On montage.", "Merci et à bientôt."], textes(nouveau))

    def test_retablir_restaure_le_montage(self):
        coupe = self.appliquer(self.document, {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 6})
        rendu = self.appliquer(coupe, {"op": "retablir_mots", "premier_mot": 5, "dernier_mot": 6})
        self.assertEqual(bornes(self.document), bornes(rendu))
        self.assertEqual(textes(self.document), textes(rendu))

    def test_retablir_un_bord_et_un_plan_entier(self):
        for premier, dernier in ((4, 4), (7, 7), (4, 7), (0, 3), (8, 11), (2, 9)):
            coupe = self.appliquer(self.document, {"op": "supprimer_mots", "premier_mot": premier,
                                                   "dernier_mot": dernier})
            rendu = self.appliquer(coupe, {"op": "retablir_mots", "premier_mot": premier, "dernier_mot": dernier})
            self.assertEqual([b[1:] for b in bornes(self.document)], [b[1:] for b in bornes(rendu)])

    def test_rallonger(self):
        silence = self.appliquer(self.document, {"op": "rallonger", "clip_id": "plan-2", "bord": "fin", "ms": 500})
        self.assertEqual(("plan-2", 4840, 7200), bornes(silence)[1])
        self.assertEqual(textes(self.document), textes(silence))
        court = self.appliquer(self.document, {"op": "supprimer_mots", "premier_mot": 7, "dernier_mot": 7})
        long = self.appliquer(court, {"op": "rallonger", "clip_id": "plan-2", "bord": "fin", "ms": 100})
        self.assertIn(7, visibles(long, MOTS))
        debut = self.appliquer(self.document, {"op": "rallonger", "clip_id": "plan-1", "bord": "debut", "ms": 5000})
        self.assertEqual(0, bornes(debut)[0][1])
        self.refuse(debut, {"op": "rallonger", "clip_id": "plan-1", "bord": "debut", "ms": 40})

    def test_raccourcir(self):
        marge = self.appliquer(self.document, {"op": "raccourcir", "clip_id": "plan-2", "bord": "debut", "ms": 100})
        self.assertEqual(("plan-2", 4960, 6680), bornes(marge)[1])
        self.assertEqual(textes(self.document), textes(marge))
        for bord, retire in (("debut", 4), ("fin", 7)):
            mot = self.appliquer(self.document, {"op": "raccourcir", "clip_id": "plan-2", "bord": bord, "ms": 200})
            self.assertEqual(set(range(12)) - {retire}, set(visibles(mot, MOTS)))
            self.assertEqual(bornes(self.document)[0], bornes(mot)[0])
        self.refuse(self.document, {"op": "raccourcir", "clip_id": "plan-2", "bord": "fin", "ms": 5000},
                    motif="supprimer_plan")

    def test_supprimer_et_deplacer_un_plan(self):
        nouveau = self.appliquer(self.document, {"op": "supprimer_plan", "clip_id": "plan-2"},
                                 {"op": "deplacer_plan", "clip_id": "plan-3", "position": 1})
        self.assertEqual([bornes(self.document)[2], bornes(self.document)[0]], bornes(nouveau))
        self.assertEqual(["Merci et à bientôt.", "Bonjour à tous ici."], textes(nouveau))

    def test_corriger_un_sous_titre_et_le_conserver(self):
        corrige = self.appliquer(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 4,
                                                 "texte": "On parle du montage vidéo."})
        self.assertEqual(bornes(self.document), bornes(corrige))
        self.assertEqual(["Bonjour à tous ici.", "On parle du montage vidéo.", "Merci et à bientôt."], textes(corrige))
        suite = self.appliquer(corrige, {"op": "supprimer_plan", "clip_id": "plan-1"},
                               {"op": "deplacer_plan", "clip_id": "plan-3", "position": 1},
                               {"op": "activer_sous_titres", "actif": False})
        self.assertEqual([], textes(suite))
        suite = self.appliquer(suite, {"op": "activer_sous_titres", "actif": True})
        self.assertEqual(["Merci et à bientôt.", "On parle du montage vidéo."], textes(suite))
        # Retirer un mot retire sa part ; le rétablir la ramène.
        coupe = self.appliquer(corrige, {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 5})
        self.assertEqual("On du montage vidéo.", textes(coupe)[1])
        rendu = self.appliquer(coupe, {"op": "retablir_mots", "premier_mot": 5, "dernier_mot": 5})
        self.assertEqual(textes(corrige), textes(rendu))

    def test_corrections_successives(self):
        for texte in ("Salut.", "Un deux trois quatre cinq six sept.", "Bonjour à tous ici."):
            self.document = self.appliquer(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0,
                                                           "texte": texte})
            self.assertEqual(texte, textes(self.document)[0])

    def test_volume(self):
        un = self.appliquer(self.document, {"op": "volume", "clip_id": "plan-2", "gain_db": -6})
        self.assertEqual([0, -6, 0], [e["gain_db"] for e in un["audio"]["mix"]])
        tous = self.appliquer(un, {"op": "volume", "clip_id": None, "gain_db": 3},
                              {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 5})
        self.assertEqual([3] * 4, [e["gain_db"] for e in tous["audio"]["mix"]])
        self.assertEqual(bornes(self.document), bornes(un))

    def test_demandes_impossibles(self):
        for operation in (
            {"op": "inconnue"}, {"op": "supprimer_mots", "premier_mot": 1},
            {"op": "supprimer_mots", "premier_mot": 3, "dernier_mot": 1},
            {"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 99},
            {"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 11},
            {"op": "retablir_mots", "premier_mot": 0, "dernier_mot": 1},
            {"op": "supprimer_plan", "clip_id": "plan-9"},
            {"op": "deplacer_plan", "clip_id": "plan-1", "position": 1},
            {"op": "deplacer_plan", "clip_id": "plan-1", "position": 4},
            {"op": "rallonger", "clip_id": "plan-1", "bord": "milieu", "ms": 10},
            {"op": "raccourcir", "clip_id": "plan-1", "bord": "fin", "ms": 0},
            {"op": "corriger_sous_titre", "sous_titre_id": 0, "texte": "   "},
            {"op": "activer_sous_titres", "actif": True},
            {"op": "volume", "clip_id": None, "gain_db": 100},
        ):
            with self.subTest(operation=operation):
                self.refuse(self.document, operation)
        self.refuse(self.document)

    def test_dernier_plan_conserve(self):
        self.refuse(self.document, *({"op": "supprimer_plan", "clip_id": f"plan-{n}"} for n in (1, 2, 3)),
                    motif="vide")

    def test_tout_ou_rien(self):
        self.refuse(self.document, {"op": "supprimer_plan", "clip_id": "plan-1"},
                    {"op": "supprimer_plan", "clip_id": "plan-1"}, motif="opération 2")

    def test_ids_jamais_reutilises(self):
        document = self.appliquer(self.document, {"op": "supprimer_plan", "clip_id": "plan-3"})
        document = self.appliquer(document, {"op": "retablir_mots", "premier_mot": 8, "dernier_mot": 11})
        self.assertEqual("plan-4", bornes(document)[-1][0])

    def test_montage_exterieur_refuse(self):
        del self.document["correction"]
        self.refuse(self.document, {"op": "supprimer_plan", "clip_id": "plan-1"}, motif="document_initial")

    def test_schema_et_lecture(self):
        operations = [{"op": "volume", "clip_id": None, "gain_db": -3}]
        self.assertEqual([], validate_instance({"operations": operations}, schema))
        self.assertNotEqual([], validate_instance({"operations": [{"op": "volume"}]}, schema))
        json.dumps(schema)
        lu = lire_montage(self.document, MOTS)
        self.assertEqual([4, 5, 6, 7], lu["plans"][1]["mots"])
        self.assertEqual([0, 4, 8], [c["id"] for c in lu["sous_titres"]])


class TestRelecture(Cas):
    def setUp(self):
        self.document = montage()

    def test_mot_porteur_coupe_la_parole_reste_sous_titree(self):
        corrige = self.appliquer(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0, "texte": "Salut."})
        nouveau, resume = appliquer(corrige, MOTS, [{"op": "supprimer_mots", "premier_mot": 0, "dernier_mot": 0}])
        self.invariants(nouveau, MOTS)
        self.assertEqual("à tous ici.", textes(nouveau)[0])
        self.assertIn("Salut.", resume[0])
        self.appliquer(nouveau, {"op": "corriger_sous_titre", "sous_titre_id": 1, "texte": "à tous"})
        rendu = self.appliquer(nouveau, {"op": "retablir_mots", "premier_mot": 0, "dernier_mot": 0})
        self.assertEqual("Salut.", textes(rendu)[0])

    def test_suppression_de_texte_garde_un_porteur(self):
        corrige = self.appliquer(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0,
                                                 "texte": "à tous ici."})
        coupe = self.appliquer(corrige, {"op": "supprimer_mots", "premier_mot": 1, "dernier_mot": 3})
        self.assertEqual("Bonjour", textes(coupe)[0])

    def test_retablir_garde_les_reglages_de_chaque_plan(self):
        for operation in ({"op": "volume", "clip_id": "plan-4", "gain_db": -20},
                          {"op": "cadrer", "clip_id": "plan-4", "x": 0.2, "y": 0.5}):
            coupe = self.appliquer(self.document, {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 5},
                                   operation)
            rendu = self.appliquer(coupe, {"op": "retablir_mots", "premier_mot": 5, "dernier_mot": 5})
            plans = lire_montage(rendu, MOTS)["plans"]
            self.assertEqual(["plan-1", "plan-2", "plan-4", "plan-3"], [p["id"] for p in plans])
            self.assertEqual(plans[1]["out_ms"], plans[2]["in_ms"])
            self.assertEqual(lire_montage(coupe, MOTS)["plans"][2]["gain_db"], plans[2]["gain_db"])
            self.assertEqual(lire_montage(coupe, MOTS)["plans"][2]["x"], plans[2]["x"])

    def test_cadrer(self):
        un = self.appliquer(self.document, {"op": "cadrer", "clip_id": "plan-2", "x": 0.2, "y": 0.5})
        self.assertEqual({"plan-2": {"x": 0.2, "y": 0.5}}, un["correction"]["cadrage"])
        coupe = self.appliquer(un, {"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 5},
                               {"op": "deplacer_plan", "clip_id": "plan-4", "position": 1})
        self.assertEqual({"plan-2", "plan-4"}, set(coupe["correction"]["cadrage"]))
        self.assertEqual([0.2, 0.5, 0.2, 0.5], [p["x"] for p in lire_montage(coupe, MOTS)["plans"]])
        tous = self.appliquer(coupe, {"op": "cadrer", "clip_id": None, "x": 1, "y": 0},
                              {"op": "supprimer_plan", "clip_id": "plan-1"},
                              {"op": "retablir_mots", "premier_mot": 0, "dernier_mot": 3})
        self.assertTrue(all((p["x"], p["y"]) == (1, 0) for p in lire_montage(tous, MOTS)["plans"]))

    def test_donnees_hostiles(self):
        enorme = 10**5000
        for operation in (
            {"op": []}, {"op": {}}, {"op": 1}, None, {enorme: 1, "op": "volume"},
            {"op": "supprimer_mots", "premier_mot": enorme, "dernier_mot": 1},
            {"op": "supprimer_mots", "premier_mot": True, "dernier_mot": True},
            {"op": "rallonger", "clip_id": "plan-1", "bord": "fin", "ms": 10**30},
            {"op": "deplacer_plan", "clip_id": "plan-1", "position": enorme},
            {"op": "volume", "clip_id": None, "gain_db": float("nan")},
            {"op": "volume", "clip_id": None, "gain_db": enorme},
            {"op": "cadrer", "clip_id": None, "x": 1.5, "y": 0},
            {"op": "cadrer", "clip_id": None, "x": float("nan"), "y": 0},
        ):
            self.refuse(self.document, operation)
        for operations in (5, "x", {"op": "volume"}, None):
            with self.assertRaises(InvalidRequest):
                appliquer(self.document, MOTS, operations)
        for document in (None, {}, {**self.document, "correction": {}}, {**self.document, "tracks": 3}):
            with self.assertRaises(InvalidRequest):
                lire_montage(document, MOTS)

    def test_sous_titre_bref_prend_la_place_libre(self):
        mots = transcription([(1000, "Oui."), (5000, "On parle de montage.")])
        cues = piste(montage(mots), "subtitle")["cues"]
        self.assertEqual(["Oui.", "On parle de montage."], [c["text"] for c in cues])
        self.assertGreaterEqual(cues[0]["out_ms"] - cues[0]["in_ms"], 700)
        self.assertLessEqual(cues[0]["out_ms"], cues[1]["in_ms"])

    def test_sous_titre_bref_sans_place_rejoint_sa_voisine(self):
        mots = transcription([(1000, "On parle de montage."), (2600, "Oui."), (3200, "Merci et à bientôt.")])
        document = montage(mots)
        self.invariants(document, mots)
        self.assertEqual(["On parle de montage. Oui.", "Merci et à bientôt."], textes(document))
        # Une correction à cheval sur les deux lignes regroupées s'affiche.
        corrige = self.appliquer(document, {"op": "corriger_sous_titre", "sous_titre_id": 0,
                                            "texte": "On parle de vidéo, oui."}, mots=mots)
        self.assertEqual("On parle de vidéo, oui.", textes(corrige)[0])

    def test_sous_titre_bref_reste_seul_plutot_que_depasser_la_ligne(self):
        longue = "Extraordinairement, extraordinairement."  # 39 caractères
        mots = transcription([(1000, longue), (1800, "Vraiment."), (2100, longue)])
        document = montage(mots)
        self.invariants(document, mots)
        self.assertEqual([longue, "Vraiment.", longue], textes(document))

    def test_texte_invisible_refuse(self):
        for texte in ("\u200b", "\u200b \u200c\u2060\ufeff", "\u3164"):
            self.refuse(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0, "texte": texte},
                        motif="vide")

    def test_texte_de_sous_titre_borne(self):
        for texte in ("a" * 201, "a\x00b", "a\x1b[31m", "a\nb", "a \u202e b", "a\u200fb", "a\ud800", "a\u2028b"):
            self.refuse(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0, "texte": texte})
        self.appliquer(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0, "texte": "a" * 200})


# « les Jeux palais | américains. » : le nom est à cheval sur deux lignes.
JEUX = transcription([(1000, "Pas pour ces Jeux-ci, les Jeux palais américains."),
                      (6000, "Merci beaucoup à vous.")])


class TestParPhrases(Cas):
    def setUp(self):
        self.document = montage(JEUX)

    def appliquer_resume(self, document, *operations, mots=JEUX):
        nouveau, resume = appliquer(document, mots, list(operations))
        self.invariants(nouveau, mots)
        return nouveau, resume

    def test_corriger_a_cheval_sur_deux_lignes(self):
        self.assertEqual("américains.", textes(self.document)[1])
        operation = {"op": "corriger_texte", "premier_mot": 5, "dernier_mot": 7, "texte": "Jeux panaméricains."}
        nouveau, _ = self.appliquer_resume(self.document, operation)
        self.assertEqual("Pas pour ces Jeux-ci, les Jeux panaméricains.", " ".join(textes(nouveau)[:-1]))
        self.assertTrue(all(len(t) <= 42 for t in textes(nouveau)))
        self.assertEqual(textes(self.document)[-1], textes(nouveau)[-1])
        coupe, resume = self.appliquer_resume(nouveau, {"op": "supprimer_mots", "premier_mot": 7, "dernier_mot": 7})
        self.assertIn("palais", " ".join(textes(coupe)))
        self.assertIn("entamée", resume[0])
        rendu, _ = self.appliquer_resume(coupe, {"op": "retablir_mots", "premier_mot": 7, "dernier_mot": 7})
        self.assertEqual(textes(nouveau), textes(rendu))
        deplace, _ = self.appliquer_resume(nouveau, {"op": "deplacer_mots", "premier_mot": 8, "dernier_mot": 11,
                                                     "avant_mot": 0})
        self.assertEqual(textes(nouveau)[-1:] + textes(nouveau)[:-1], textes(deplace))

    def test_une_zone_deja_corrigee_se_corrige_en_entier(self):
        nouveau = self.appliquer(self.document, {"op": "corriger_texte", "premier_mot": 6, "dernier_mot": 7,
                                                 "texte": "panaméricains."}, mots=JEUX)
        self.refuse(nouveau, {"op": "corriger_texte", "premier_mot": 7, "dernier_mot": 8, "texte": "x"},
                    mots=JEUX, motif="toute cette zone")
        rendu = self.appliquer(nouveau, {"op": "corriger_texte", "premier_mot": 6, "dernier_mot": 7,
                                         "texte": "palais américains."}, mots=JEUX)
        self.assertEqual(textes(self.document), textes(rendu))

    def test_ligne_partielle_signalee(self):
        _, resume = self.appliquer_resume(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 0,
                                                          "texte": "Pas pour les jeux."})
        self.assertIn("corriger_texte", resume[0])
        _, resume = self.appliquer_resume(self.document, {"op": "corriger_sous_titre", "sous_titre_id": 8,
                                                          "texte": "Merci à vous."})
        self.assertNotIn("Attention", resume[0])

    def test_scinder_sans_changement_audible_et_sans_refusion(self):
        scinde, resume = self.appliquer_resume(self.document, {"op": "scinder_plan", "avant_mot": 9})
        self.assertIn("Plans créés : plan-3", resume[0])
        self.assertEqual(TestAleatoire.sons(self.document), TestAleatoire.sons(scinde))
        self.assertEqual(textes(self.document), textes(scinde))
        for premier, dernier in ((9, 9), (8, 8), (8, 10)):
            coupe, _ = self.appliquer_resume(scinde, {"op": "supprimer_mots", "premier_mot": premier,
                                                      "dernier_mot": dernier})
            rendu, _ = self.appliquer_resume(coupe, {"op": "retablir_mots", "premier_mot": premier,
                                                     "dernier_mot": dernier})
            self.assertEqual([b[1:] for b in bornes(scinde)], [b[1:] for b in bornes(rendu)])
        self.refuse(scinde, {"op": "scinder_plan", "avant_mot": 9}, mots=JEUX, motif="commence déjà")
        self.appliquer(scinde, {"op": "cadrer", "clip_id": "plan-3", "x": 0, "y": 0.5}, mots=JEUX)

    def test_deplacer_des_mots(self):
        nouveau, resume = self.appliquer_resume(self.document, {"op": "deplacer_mots", "premier_mot": 10,
                                                                "dernier_mot": 11, "avant_mot": 8})
        phrases = lire_montage(nouveau, JEUX)["phrases"]
        self.assertEqual(["à vous.", "Merci beaucoup"], [p["texte"] for p in phrases[-2:]])
        self.assertIn("Plans créés", resume[0])
        for operation, motif in (
            ({"op": "deplacer_mots", "premier_mot": 1, "dernier_mot": 2, "avant_mot": 2}, "hors du passage"),
            ({"op": "deplacer_mots", "premier_mot": 1, "dernier_mot": 2, "avant_mot": 3}, "déjà à cette place"),
        ):
            self.refuse(self.document, operation, mots=JEUX, motif=motif)
        self.refuse(nouveau, {"op": "corriger_texte", "premier_mot": 9, "dernier_mot": 10, "texte": "x"},
                    mots=JEUX, motif="ne se suivent pas")

    def test_lire_par_phrases(self):
        mots = copy.deepcopy(JEUX)
        mots[9]["fin_ms"] = mots[9]["debut_ms"] + 60
        lu = lire_montage(montage(mots), mots)
        self.assertEqual([list(range(8)), [8, 9, 10, 11]], [p["mots"] for p in lu["phrases"]])
        self.assertEqual([0, 7], lu["phrases"][0]["sous_titres"])
        self.assertEqual(["plan-2"], lu["phrases"][1]["plans"])
        self.assertEqual([9], lu["phrases"][1]["mots_suspects"])
        self.assertTrue(lu["mots"][9]["duree_suspecte"])

    def test_pas_de_creux_le_mot_conserve_reste_entier(self):
        mots = [{"id": i, "source_id": "cam", "texte": t, "debut_ms": a, "fin_ms": b}
                for i, (t, a, b) in enumerate((("un", 1010, 1405), ("deux", 1405, 1815), ("trois", 1815, 2230)))]
        nouveau, resume = self.appliquer_resume(montage(mots), {"op": "supprimer_mots", "premier_mot": 1,
                                                                "dernier_mot": 1}, mots=mots)
        (_, _, sortie), (_, entree, _) = bornes(nouveau)
        self.assertGreaterEqual(sortie, 1405)
        self.assertLessEqual(entree, 1815)
        self.assertIn("Pas de creux", resume[0])
        self.assertIn("mot retiré", resume[0])


class TestDepot(unittest.TestCase):
    def test_chaque_document_se_depose_en_version(self):
        bus = test_commandes.TestCommandes()
        bus.setUp()
        production = bus.production()
        bus.avancer(production, "ingest", "analysis", "edit")
        document = document_initial(MOTS, [source()], production_id=production)
        corrige, _ = appliquer(document, MOTS, [{"op": "supprimer_mots", "premier_mot": 5, "dernier_mot": 6}])
        for bus.document in (document, corrige):
            bus.version(production)
            bus.avancer(production, "review", "edit")
        self.assertEqual([1, 2], [v["version"] for v in bus.state.all("EditVersion")])


class TestAleatoire(Cas):
    def test_enchainements_a_graine_fixe(self):
        hasard = random.Random(209)
        for fps in (25, 50):
            mots, instant = [], 500
            for i in range(80):
                duree = hasard.randint(120, 600)
                texte = hasard.choice(["oui", "montage", "vidéo,", "alors.", "extraordinairement"])
                mots.append({"id": i * 2, "source_id": "cam", "texte": texte,
                             "debut_ms": instant, "fin_ms": instant + duree})
                instant += duree + hasard.choice([0, 0, 15, 60, 200, 450, 900, 2500])
            document = montage(mots, [source(duree=instant + 1000)], fps=fps)
            self.invariants(document, mots)
            faites = dict.fromkeys(
                (o["properties"]["op"]["enum"][0] for o in schema["properties"]["operations"]["items"]["oneOf"]), 0)
            for _ in range(700):
                lu = lire_montage(document, mots)
                plan = hasard.choice(lu["plans"])["id"]
                i = hasard.randrange(80)
                j = min(79, i + hasard.randrange(6))
                nom = hasard.choice(list(faites))
                champs = {
                    "supprimer_mots": {"premier_mot": i * 2, "dernier_mot": j * 2},
                    "retablir_mots": {"premier_mot": i * 2, "dernier_mot": min(79, i + 15) * 2},
                    "rallonger": {"clip_id": plan, "bord": hasard.choice(["debut", "fin"]),
                                  "ms": hasard.randint(1, 3000)},
                    "raccourcir": {"clip_id": plan, "bord": hasard.choice(["debut", "fin"]),
                                   "ms": hasard.randint(1, 1500)},
                    "supprimer_plan": {"clip_id": plan},
                    "deplacer_plan": {"clip_id": plan, "position": hasard.randint(1, len(lu["plans"]))},
                    "corriger_sous_titre": {"sous_titre_id": i * 2,
                                            "texte": " ".join(["mot"] * hasard.randint(1, 8))},
                    "activer_sous_titres": {"actif": hasard.random() < 0.8},
                    "volume": {"clip_id": hasard.choice([plan, None]), "gain_db": hasard.randint(-20, 6)},
                    "cadrer": {"clip_id": hasard.choice([plan, None]), "x": hasard.choice([0, 0.5, 1]), "y": 0.5},
                    "corriger_texte": {"premier_mot": i * 2, "dernier_mot": j * 2,
                                       "texte": " ".join(["sic"] * hasard.randint(1, 6))},
                    "scinder_plan": {"avant_mot": i * 2},
                    "deplacer_mots": {"premier_mot": i * 2, "dernier_mot": j * 2,
                                      "avant_mot": hasard.choice([None, hasard.randrange(80) * 2])},
                }[nom]
                original = copy.deepcopy(document)
                try:
                    nouveau, _ = appliquer(document, mots, [{"op": nom, **champs}])
                except InvalidRequest:
                    self.assertEqual(original, document)
                    continue
                self.assertEqual(original, document)
                self.invariants(nouveau, mots)
                self.seul_le_demande_change(document, nouveau, mots, nom, champs)
                faites[nom] += 1
                document = nouveau
            self.assertTrue(all(faites.values()), faites)
            self.assertGreater(sum(faites.values()), 250, faites)

    @staticmethod
    def sons(document):
        """Plages de source montées, les plans jointifs réunis."""
        plages = []
        for debut, fin in sorted((c["in_ms"], c["out_ms"]) for c in piste(document, "video")["clips"]):
            if plages and plages[-1][1] == debut:
                plages[-1][1] = fin
            else:
                plages.append([debut, fin])
        return plages

    def seul_le_demande_change(self, avant, apres, mots, nom, champs):
        vus_avant, vus_apres = set(visibles(avant, mots)), set(visibles(apres, mots))
        if nom in ("supprimer_mots", "retablir_mots"):
            plage = set(range(champs["premier_mot"], champs["dernier_mot"] + 1, 2))
            self.assertEqual(vus_avant - plage if nom.startswith("supp") else vus_avant | plage, vus_apres)
        elif nom in ("deplacer_plan", "volume", "cadrer", "activer_sous_titres", "corriger_sous_titre"):
            self.assertEqual(vus_avant, vus_apres)
            self.assertEqual(sorted(bornes(avant)), sorted(bornes(apres)))
        elif nom in ("scinder_plan", "deplacer_mots"):
            self.assertEqual(vus_avant, vus_apres)
            self.assertEqual(avant["duration_ms"], apres["duration_ms"])
            self.assertEqual(self.sons(avant), self.sons(apres), "le son monté a changé")
        elif nom == "corriger_texte":
            self.assertEqual(bornes(avant), bornes(apres))
        else:
            autres = [b for b in bornes(avant) if b[0] != champs["clip_id"]]
            self.assertEqual(autres, [b for b in bornes(apres) if b[0] != champs["clip_id"]])
        textes_avant, textes_apres = avant["correction"]["texte"], apres["correction"]["texte"]
        if nom not in ("corriger_sous_titre", "corriger_texte"):
            self.assertEqual(textes_avant, textes_apres)


if __name__ == "__main__":
    unittest.main()
