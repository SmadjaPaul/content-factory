"""Visuels fixes (PLT-1083). Les rendus réels tournent avec le ffmpeg et les polices du poste ;
dans l'image, ``CF_VISUELS_EXIGES=1`` interdit de les ignorer."""
import hashlib
import http.server
import os
import subprocess
import threading
import unittest

from content_factory import visuels
from content_factory.errors import ContentFactoryError, InvalidRequest, PermissionDenied
from content_factory.house_style import DEFAULT_TOKENS
from content_factory.identity import HumanPrincipal
from content_factory.postmill import Postmill
from tests.test_atelier import Cas, creer_espace, ouvrir
from tests.test_postmill import CLE, Route


def _pret() -> bool:
    try:
        for role in visuels._POLICES:
            visuels._police(role)
        filtres = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    except (ContentFactoryError, OSError):
        return False
    return " drawtext " in filtres


PRET = _pret() or os.environ.get("CF_VISUELS_EXIGES") == "1"
FOND = bytes.fromhex(DEFAULT_TOKENS["background"][1:])
TITRE, TEXTE = "Portes ouvertes à l'atelier", "Samedi de 10 h à 18 h.\nEntrée libre : venez voir les coulisses."


@unittest.skipUnless(PRET, "ffmpeg avec drawtext ou polices absents")
class Visuels(Cas):
    def creer(self, titre=TITRE, texte=TEXTE, **options):
        resultat = visuels.creer_visuel(self.alice, titre, texte, **options)
        resultat["chemin"] = self.alice.racine / self.ws / resultat["fichier"]
        return resultat

    def pixels(self, chemin):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(chemin), "-f", "rawvideo", "-pix_fmt", "rgb24",
                               "-"], capture_output=True, check=True).stdout

    def dans_les_marges(self, resultat, fmt):
        """Sans photo : du texte, et rien que le fond hors de la zone utile."""
        largeur, hauteur = visuels.FORMATS[fmt]
        haut, bas = visuels.MARGES_V[fmt]
        brut = self.pixels(resultat["chemin"])
        self.assertEqual(len(brut), largeur * hauteur * 3)
        fond, bord, dessines = brut[:3], visuels.MARGE_H - 8, 0
        self.assertLessEqual(max(abs(a - b) for a, b in zip(fond, FOND)), 3)
        for y in range(hauteur):
            ligne = brut[y * largeur * 3:(y + 1) * largeur * 3]
            zones = ((0, bord), (largeur - bord, largeur)) if haut <= y < hauteur - bas else ((0, largeur),)
            for debut, fin in zones:
                self.assertEqual(ligne[debut * 3:fin * 3], fond * (fin - debut), f"{fmt} : encre en marge, y={y}")
            dessines += ligne != fond * largeur
        self.assertGreater(dessines, 150, "texte absent")

    def test_dimensions_et_marges_des_trois_formats(self):
        for fmt, (largeur, hauteur) in visuels.FORMATS.items():
            with self.subTest(fmt):
                r = self.creer(format=fmt, signature="Compagnie du Tilleul")
                donnees = r["chemin"].read_bytes()
                self.assertEqual((int.from_bytes(donnees[16:20], "big"), int.from_bytes(donnees[20:24], "big")),
                                 (largeur, hauteur))
                self.assertEqual(r["sha256"], hashlib.sha256(donnees).hexdigest())
                self.dans_les_marges(r, fmt)

    def test_texte_long_reduit_puis_refuse_jamais_coupe(self):
        for fmt in visuels.FORMATS:  # chasses les plus larges : la mesure doit tenir dans les marges
            with self.subTest(fmt):
                self.dans_les_marges(self.creer("WWWWW MMMMM " * 3, "WWW MMM @@@ " * 10, format=fmt), fmt)
        polices = {role: visuels.Police(visuels._police(role)) for role in visuels._POLICES}
        long = ("mot " * 80).strip()
        _, lignes, _ = visuels._composer(TITRE, long, None, "1:1", False, polices)
        self.assertEqual(" ".join(ligne[1] for ligne in lignes if ligne[3] == "muted"), long)
        for titre, texte in ((TITRE, "a\n" * 150 + "a"), ("W" * 100, TEXTE), (TITRE, "x" * 401)):
            with self.assertRaisesRegex(InvalidRequest, "trop long"):
                self.creer(titre, texte)

    def test_texte_hostile_ecrit_tel_quel(self):
        hostile = r"""'; :fontfile=x,[a] %{n} \ </style><svg/> $(id)"""
        self.dans_les_marges(self.creer(hostile, hostile), "1:1")
        # Une expansion de drawtext rendrait ces deux textes identiques (même année).
        self.assertNotEqual(self.creer("%{localtime:%Y}", TEXTE)["sha256"],
                            self.creer("%{gmtime:%Y}", TEXTE)["sha256"])
        for mauvais in ("salut \U0001F600", "a\x00b", "abc\u202edef", "   "):
            with self.assertRaises(InvalidRequest):
                self.creer(mauvais, TEXTE)

    def test_photo_du_depot_seulement(self):
        depot = self.tmp / "depot"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=640x480", "-frames:v", "1",
                        str(depot / "photo.jpg")], check=True)
        brut = self.pixels(self.creer(photo="photo.jpg", format="4:5")["chemin"])
        self.assertGreater(brut[0], 200)  # photo en haut
        self.assertLess(brut[-3], 40)  # fond en bas
        (self.tmp / "dehors.jpg").write_bytes((depot / "photo.jpg").read_bytes())
        (depot / "lien.jpg").symlink_to(self.tmp / "dehors.jpg")
        (depot / "liste.jpg").write_text("ffconcat version 1.0\nfile http://example.invalid/a\n")
        for nom in ("../dehors.jpg", str(self.tmp / "dehors.jpg"), "lien.jpg", "liste.jpg", "absente.png"):
            with self.subTest(nom), self.assertRaises(InvalidRequest):
                self.creer(photo=nom)

    def test_depot_meme_empreinte_et_autre_espace_refuse(self):
        r = self.creer()
        serveur = http.server.HTTPServer(("127.0.0.1", 0), Route)
        serveur.recus, serveur.statut = [], 201
        threading.Thread(target=serveur.serve_forever, daemon=True).start()
        self.addCleanup(serveur.server_close)
        self.addCleanup(serveur.shutdown)
        postmill = Postmill(f"http://127.0.0.1:{serveur.server_port}", CLE, delai_s=10)

        racine = self.tmp / "racine"
        autre = creer_espace(racine, "Autre", "user_bob")
        bob = ouvrir(self.tmp, HumanPrincipal("user_bob"), workspace_id=autre)
        self.addCleanup(bob.fermer)
        with self.assertRaisesRegex(InvalidRequest, "introuvable"):
            visuels.deposer_visuel(bob, r["fichier"], postmill)
        for nom in ("visuels/../visuels/" + r["fichier"][8:], str(r["chemin"])):
            with self.assertRaisesRegex(InvalidRequest, "introuvable"):
                visuels.deposer_visuel(self.alice, nom, postmill)
        bob.workspace_id = self.ws  # viser l'espace d'une autre personne
        with self.assertRaises(PermissionDenied):
            visuels.creer_visuel(bob, TITRE, TEXTE)
        with self.assertRaises(PermissionDenied):
            visuels.deposer_visuel(bob, r["fichier"], postmill)
        self.assertEqual(serveur.recus, [])

        visuels.deposer_visuel(self.alice, r["fichier"], postmill)
        _, entetes, corps = serveur.recus[0]
        self.assertEqual(entetes["Idempotency-Key"], f"cf-{r['sha256']}")
        self.assertIn(b"Content-Type: image/png\r\n\r\n" + r["chemin"].read_bytes() + b"\r\n", corps)

        self.alice.bus.state.put("Workspace", dict(self.alice.bus.state.get("Workspace", self.ws),
                                                   approbation_publication="obligatoire"))
        with self.assertRaisesRegex(InvalidRequest, "approbation obligatoire"):
            visuels.deposer_visuel(self.alice, r["fichier"], postmill)
        self.assertEqual(len(serveur.recus), 1)

    def test_par_le_serveur_mcp(self):
        try:
            import anyio
            from content_factory.mcp_serveur import Serveur
        except ImportError:
            self.skipTest("extra « mcp » non installé")
        serveur = Serveur(lambda: ouvrir(self.tmp, HumanPrincipal("alice"), workspace_id=self.ws))

        async def progres(*_, **__):
            pass

        r = anyio.run(serveur.appeler, "creer_visuel", {"titre": TITRE, "texte": TEXTE, "format": "9:16"}, progres)
        self.assertEqual((r["largeur"], r["hauteur"]), (1080, 1920))
        self.assertNotIn(str(self.tmp), str(r))
        limite = Serveur(serveur.fabrique, production="prod_x")
        self.assertFalse({"creer_visuel", "deposer_visuel"} & set(limite.outils()))


if __name__ == "__main__":
    unittest.main()
