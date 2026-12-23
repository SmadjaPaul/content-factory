"""Composition HyperFrames : génération déterministe depuis `edit-document/v1`.

Le moteur (heygen-com/hyperframes) rend une composition HTML/CSS/JS en MP4.
L'adaptateur Content Factory traduit le document de montage en cette
composition : mêmes entrées ⇒ même sortie (empreinte stable), ratios 16:9 et
9:16, titres, lower thirds, sous-titres graphiques, transitions et overlays du
contrat ; refus des valeurs hors contrat (injection CSS, HTML ou JS).
"""

import json
import unittest
from pathlib import Path

from content_factory.canonical import digest
from content_factory.edit import assert_valid_edit_document
from content_factory.errors import InvalidRequest
from content_factory.house_style import HouseStyle, HouseStyleRegistry
from content_factory.hyperframes import (
    RATIOS,
    build_composition,
    compose_scene,
    overlay_kind_class,
    overlay_position_css,
)

FIXTURES = Path(__file__).parent / "fixtures" / "v1"

#: URL signées des sources de la fixture (le document ne contient que des refs).
URLS = {"src-cam-a": "https://media.example.org/objects/src-cam-a.mov",
        "src-bed-musique": "https://media.example.org/objects/src-bed-musique.m4a"}


def fixture(nom: str) -> dict:
    """Charge une fixture de la version v1."""
    return json.loads((FIXTURES / f"{nom}-5min.json").read_text(encoding="utf-8"))


def style_par_defaut() -> HouseStyle:
    """House style neutre, versionné, utilisé par les tests."""
    return HouseStyle(id="hs_test", workspace_id="ws_" + "0" * 32, version=1,
                      name="house-style-de-test", tokens={}, created_at="2026-12-19T08:00:00.000Z")


class TestRatios(unittest.TestCase):
    """Les deux ratios sociaux du POC sont décrits par le contrat."""

    def test_les_ratios_attendus_sont_declares(self):
        self.assertEqual(("16:9", "9:16"), tuple(sorted(RATIOS)))

    def test_un_ratio_inconnu_est_refuse(self):
        document = fixture("edit-document")
        document["ratio"] = {"name": "1:1", "width": 1080, "height": 1080}
        document["output"]["resolution"] = {"width": 1080, "height": 1080}
        with self.assertRaises(InvalidRequest):
            build_composition(document, style_par_defaut(), media_urls=URLS)


class TestPauses(unittest.TestCase):
    def test_un_document_avec_pause_est_refuse_clairement(self):
        document = fixture("edit-document")
        for piste in document["tracks"]:
            for clip in (piste.get("clips") or [])[:1]:
                clip["pause_avant_ms"] = 600
                clip["start_ms"] = 600
                clip["out_ms"] -= 600
                clip.pop("out_timecode", None)
        with self.assertRaisesRegex(InvalidRequest, "pause"):
            build_composition(document, style_par_defaut(), media_urls=URLS)


class TestCompositionDeterministe(unittest.TestCase):
    """La composition est reproductible : c'est la base du rendu reproductible."""

    def test_la_composition_est_valide_pour_la_fixture(self):
        document = fixture("edit-document")
        assert_valid_edit_document(document)
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertTrue(composition.html.lstrip().startswith("<!doctype html>"))
        self.assertIn("<html", composition.html)
        self.assertIn("</html>", composition.html)
        self.assertIn("<style>", composition.html)
        self.assertIn("<script>", composition.html)
        self.assertIn("#stage", composition.css)
        self.assertIn("window.hyperframes", composition.js)

    def test_deux_executions_donnent_la_meme_empreinte(self):
        document = fixture("edit-document")
        premier = build_composition(document, style_par_defaut(), media_urls=URLS)
        second = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertEqual(premier.digest, second.digest)
        self.assertEqual(premier.html, second.html)
        self.assertEqual(premier.js, second.js)

    def test_l_empreinte_change_avec_le_document(self):
        document = fixture("edit-document")
        avant = build_composition(document, style_par_defaut(), media_urls=URLS).digest
        document["title"] = "Autre titre"
        apres = build_composition(document, style_par_defaut(), media_urls=URLS).digest
        self.assertNotEqual(avant, apres)

    def test_le_digest_depend_du_style(self):
        document = fixture("edit-document")
        neutre = build_composition(document, style_par_defaut(), media_urls=URLS).digest
        colore = style_par_defaut()
        colore = HouseStyle(**{**colore.__dict__, "tokens": {"accent": "#ff0000"}})
        self.assertNotEqual(neutre, build_composition(document, colore, media_urls=URLS).digest)

    def test_la_configuration_cli_est_complete(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        config = composition.config
        self.assertEqual(30, config["fps"])
        self.assertEqual(1080, config["width"])
        self.assertEqual(1920, config["height"])
        self.assertEqual(300000, config["duration_ms"])
        self.assertEqual("9:16", config["ratio"])
        self.assertEqual("mp4", config["container"])


class TestElementsDeComposition(unittest.TestCase):
    """Chaque élément du contrat a une traduction HTML déterministe."""

    def test_les_clips_videos_deviennent_des_balises_video(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("<video", composition.html)
        self.assertEqual(3, composition.html.count("<video"))

    def test_les_cues_de_sous_titres_deviennent_des_elements_dedies(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn('data-cue-index="1"', composition.html)
        self.assertIn("Bienvenue dans cet épisode.", composition.html)
        self.assertEqual(3, composition.html.count('class="subtitle"'))

    def test_le_lower_third_est_positionne_en_pourcentages(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn('data-overlay-id="bandeau-invitee"', composition.html)
        self.assertIn("Claire Dupont", composition.html)
        self.assertIn("left: 50%", composition.html)
        self.assertIn("top: 78%", composition.html)

    def test_les_transitions_sont_declarees_pour_le_moteur(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("dissolve", composition.js)
        self.assertIn('data-transition-id="tr-1"', composition.html)
        self.assertIn('data-transition="dissolve"', composition.html)
        self.assertIn("transition-dissolve", composition.css)

    def test_le_titre_de_la_production_est_ajoute(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("Rencontre clients", composition.html)

    def test_un_overlay_hors_contrat_est_refuse(self):
        # Le contrat edit-document/v1 n'a pas de type « chart » ni de champ « data ».
        document = fixture("edit-document")
        document["tracks"].append({
            "id": "o-chart", "kind": "overlay",
            "elements": [{
                "id": "chart-ca", "kind": "chart", "start_ms": 0, "end_ms": 100000,
                "data": {"series": [{"label": "A", "value": 3}]},
            }],
        })
        with self.assertRaises(InvalidRequest):
            build_composition(document, style_par_defaut(), media_urls=URLS)

    def test_un_overlay_texte_du_contrat_est_rendu_et_positionne(self):
        document = fixture("edit-document")
        document["tracks"].append({
            "id": "o-texte", "kind": "overlay",
            "elements": [{"id": "txt-1", "kind": "text", "text": "Chiffre clé",
                          "position": {"x": 0.25, "y": 0.2}, "start_ms": 1000, "end_ms": None}],
        })
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn('class="overlay-text" data-overlay-id="txt-1"', composition.html)
        # end_ms nul : l'overlay court jusqu'à la fin du document.
        self.assertIn('data-start-ms="1000" data-out-ms="300000"', composition.html)
        self.assertRegex(composition.css, r"\.overlay-text, \.overlay-lower-third[^{]*\{ position: absolute;")

    def test_les_valeurs_numeriques_non_typees_sont_refusees(self):
        for chemin, valeur in ((("timebase", "fps"), "30; alert(1)"),
                               (("duration_ms",), "1;alert(1)"),
                               (("tracks", 0, "clips", 0, "start_ms"), '0" onerror="x'),
                               (("audio", "mix", 0, "gain_db"), "0\" onplay=\"x")):
            document = fixture("edit-document")
            cible = document
            for cle in chemin[:-1]:
                cible = cible[cle]
            cible[chemin[-1]] = valeur
            with self.subTest(chemin=chemin), self.assertRaises(InvalidRequest):
                build_composition(document, style_par_defaut(), media_urls=URLS)

    def test_un_nombre_non_fini_est_refuse(self):
        document = fixture("edit-document")
        document["audio"]["mix"][0]["gain_db"] = float("nan")
        with self.assertRaises(InvalidRequest):
            build_composition(document, style_par_defaut(), media_urls=URLS)

    def test_la_transition_est_centree_sur_le_clip_d_arrivee(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        # clip-2 commence à 128000 ms, dissolve de 400 ms : 127800 → 128200.
        self.assertIn('data-start-ms="127800" data-out-ms="128200" data-duration-ms="400"',
                      composition.html)

    def test_le_volume_audio_est_borne_a_un(self):
        document = fixture("edit-document")
        document["audio"]["mix"][0]["gain_db"] = 6.0
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn("audio.volume = Math.min(1, Math.max(0,", composition.js)

    def test_le_fond_musical_couvre_tout_le_document(self):
        document = fixture("edit-document")
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertIn('class="music-bed" data-source-id="src-bed-musique" data-start-ms="0"'
                      ' data-in-ms="0" data-out-ms="300000"', composition.html)

    def test_une_url_de_media_non_http_est_refusee(self):
        document = fixture("edit-document")
        for url in ("javascript:alert(1)", "file:///etc/passwd", "data:video/mp4;base64,AA"):
            with self.subTest(url=url), self.assertRaises(InvalidRequest):
                build_composition(document, style_par_defaut(),
                                  media_urls={**URLS, "src-cam-a": url})

    def test_les_positions_normalisees_sont_converties_en_pourcentages(self):
        self.assertEqual("left: 25%; top: 50%",
                         overlay_position_css({"position": {"x": 0.25, "y": 0.5}}))
        self.assertEqual("left: 25%; top: 10%",
                         overlay_position_css({"position": {"x": 0.25, "y": 0.1}}))

    def test_les_types_d_overlay_ont_une_classe_dediee(self):
        self.assertEqual("overlay-lower-third", overlay_kind_class("lower_third"))
        self.assertEqual("overlay-generic", overlay_kind_class("inconnu"))

    def test_un_media_sans_url_est_signale(self):
        document = fixture("edit-document")
        with self.assertRaises(InvalidRequest):
            build_composition(document, style_par_defaut(), media_urls={})

    def test_la_scene_ne_contient_que_du_html_echappe(self):
        document = fixture("edit-document")
        document["title"] = "<script>alert(1)</script>"
        composition = build_composition(document, style_par_defaut(), media_urls=URLS)
        self.assertNotIn("<script>alert(1)</script>", composition.html)
        self.assertIn("&lt;script&gt;", composition.html)


class TestHouseStyle(unittest.TestCase):
    """Les house styles sont versionnés par workspace."""

    def test_le_style_par_defaut_est_resolu(self):
        registry = HouseStyleRegistry()
        style = HouseStyle(id="hs_1", workspace_id="ws_" + "0" * 32, version=1,
                           name="clair", tokens={"accent": "#00ff00"},
                           created_at="2026-12-19T08:00:00.000Z")
        registry.publish(style)
        self.assertEqual(style.tokens, registry.resolve("ws_" + "0" * 32, "clair").tokens)

    def test_une_nouvelle_version_remplace_l_ancienne(self):
        registry = HouseStyleRegistry()
        workspace = "ws_" + "0" * 32
        registry.publish(HouseStyle(id="hs_1", workspace_id=workspace, version=1, name="clair",
                                    tokens={"accent": "#00ff00"}, created_at="2026-12-19T08:00:00.000Z"))
        registry.publish(HouseStyle(id="hs_2", workspace_id=workspace, version=2, name="clair",
                                    tokens={"accent": "#0000ff"}, created_at="2026-12-19T09:00:00.000Z"))
        resolu = registry.resolve(workspace, "clair")
        self.assertEqual(2, resolu.version)
        self.assertEqual("#0000ff", resolu.tokens["accent"])

    def test_les_workspaces_sont_isoles(self):
        registry = HouseStyleRegistry()
        workspace = "ws_" + "1" * 32
        registry.publish(HouseStyle(id="hs_1", workspace_id=workspace, version=1, name="clair",
                                    tokens={"accent": "#00ff00"},
                                    created_at="2026-12-19T08:00:00.000Z"))
        # Un autre workspace ne voit pas le style : il retombe sur le défaut.
        autre = registry.resolve("ws_" + "2" * 32, "clair")
        self.assertEqual("defaut", autre.name)
        self.assertNotEqual("#00ff00", autre.resolved_tokens()["accent"])

    def test_un_style_inconnu_tombe_sur_le_defaut(self):
        registry = HouseStyleRegistry()
        self.assertEqual("defaut", registry.resolve("ws_" + "0" * 32, "inconnu").name)

    def test_un_jeton_qui_sort_du_css_est_refuse(self):
        registry = HouseStyleRegistry()
        for jetons in ({"accent": "red;}</style><script>alert(1)</script>"},
                       {"font_family": "Inter;}</style><script>alert(1)</script>"},
                       {"title_size": "56px; background: url(x)"},
                       {"safe_margin": "0.06"},
                       {"safe_margin": float("nan")},
                       {"inconnu": "#000"}):
            style = HouseStyle(id="hs_x", workspace_id="ws_" + "0" * 32, version=1, name="pirate",
                               tokens=jetons, created_at="2026-12-19T08:00:00.000Z")
            with self.subTest(jetons=jetons):
                with self.assertRaises(InvalidRequest):
                    registry.publish(style)
                # Défense en profondeur : un style non publié ne passe pas non plus.
                with self.assertRaises(InvalidRequest):
                    build_composition(fixture("edit-document"), style, media_urls=URLS)

    def test_les_jetons_publies_sont_figes(self):
        style = HouseStyle(id="hs_1", workspace_id="ws_" + "0" * 32, version=1, name="clair",
                           tokens={"accent": "#00ff00"}, created_at="2026-12-19T08:00:00.000Z")
        with self.assertRaises(TypeError):
            style.tokens["accent"] = "#ff0000"  # type: ignore[index]

    def test_le_registre_refuse_un_style_d_un_autre_workspace(self):
        registry = HouseStyleRegistry()
        style = HouseStyle(id="hs_1", workspace_id="ws_" + "1" * 32, version=1, name="clair",
                           tokens={}, created_at="2026-12-19T08:00:00.000Z")
        with self.assertRaises(InvalidRequest):
            registry.publish(style, workspace_id="ws_" + "2" * 32)


class TestScene(unittest.TestCase):
    """La scène est l'unité rendue : une composition par ratio et par style."""

    def test_une_scene_par_ratio(self):
        document = fixture("edit-document")
        scenes = compose_scene(document, style_par_defaut(), media_urls=URLS,
                                ratios=("16:9", "9:16"))
        self.assertEqual(2, len(scenes))
        self.assertEqual({"16:9", "9:16"}, {scene.ratio for scene in scenes})

    def test_les_scenes_sont_deterministes(self):
        document = fixture("edit-document")
        première = compose_scene(document, style_par_defaut(), media_urls=URLS, ratios=("9:16",))
        seconde = compose_scene(document, style_par_defaut(), media_urls=URLS, ratios=("9:16",))
        self.assertEqual(première[0].digest, seconde[0].digest)

    def test_le_digest_de_la_scene_emble_son_contenu(self):
        document = fixture("edit-document")
        scène = compose_scene(document, style_par_defaut(), media_urls=URLS, ratios=("9:16",))[0]
        self.assertEqual(digest({"html": scène.html, "css": scène.css, "js": scène.js,
                                  "config": scène.config}), scène.digest)


class TestContratDuMoteur(unittest.TestCase):
    """Attributs sans lesquels HyperFrames ignore le cadre, les médias ou l'horloge."""

    def composition(self, ratio):
        document = json.loads((FIXTURES / "edit-document-5min.json").read_text(encoding="utf-8"))
        return build_composition(document, style_par_defaut(), media_urls=URLS, ratio=ratio)

    def test_la_racine_declare_resolution_et_duree(self):
        for ratio, largeur, hauteur in (("16:9", 1920, 1080), ("9:16", 1080, 1920)):
            with self.subTest(ratio=ratio):
                self.assertIn(f'data-composition-id="main" data-no-timeline data-start="0" data-duration="300"'
                              f' data-width="{largeur}" data-height="{hauteur}"', self.composition(ratio).html)

    def test_les_medias_sont_cales_en_secondes(self):
        page = self.composition("9:16").html
        self.assertRegex(page, r'<video id="video-clip-2"[^>]* data-start="128" data-duration="124.4" data-media-start="1.2"')
        # -1,5 dB et -18 dB, en gain linéaire.
        self.assertRegex(page, r'<audio id="audio-clip-a2"[^>]* data-volume="0.841395" data-fade-in="0.1" data-fade-out="0.2"')
        self.assertRegex(page, r'<audio id="music-bed"[^>]* data-volume="0.125893"')

    def test_l_horloge_du_moteur_pilote_la_composition(self):
        self.assertIn('addEventListener("hf-seek"', self.composition("9:16").js)


if __name__ == "__main__":
    unittest.main()
