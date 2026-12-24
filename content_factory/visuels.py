"""Visuels fixes (PNG) d'après un gabarit unique, pour les publications (PLT-1083).

Rendu par le ffmpeg de l'image (``drawtext``) : aucun navigateur, aucune dépendance, aucun réseau.
Le texte passe par des fichiers lus tels quels (``expansion=none``) : il n'entre jamais dans la
commande ni dans le graphe de filtres. Les lignes sont mesurées dans la police elle-même.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Optional

from .atelier import Atelier, _erreurs_claires, _ouvrir_sous, _sha256
from .errors import ContentFactoryError, DependencyMissing, InvalidRequest, PermissionDenied
from .house_style import HouseStyleRegistry
from .persistance import creer_prive
from .publication import approbation_obligatoire

FORMATS = {"1:1": (1080, 1080), "4:5": (1080, 1350), "9:16": (1080, 1920)}
#: Marges haute et basse ; en 9:16, l'interface des réseaux couvre le haut et le bas.
MARGES_V = {"1:1": (86, 86), "4:5": (86, 86), "9:16": (220, 320)}
MARGE_H = 86
TITRE_MAX, TEXTE_MAX, SIGNATURE_MAX = 120, 400, 60
FICHIERS_MAX = 200  # par espace
PHOTO_OCTETS_MAX = 20 * 1024 * 1024
PHOTO_PIXELS_MAX = 40_000_000
DUREE_MAX_S = 60
#: Réductions essayées dans l'ordre avant de refuser (texte : 44 px, jamais sous 30 px).
ECHELLES = (1.0, 0.92, 0.84, 0.76, 0.68)
_NOM = re.compile(r"visuels/[0-9a-f]{64}\.png")
#: Liberation (paquet ``fonts-liberation`` de l'image) ; sur un Mac de développement, ses équivalents.
_DOSSIERS_POLICES = ("/usr/share/fonts/truetype/liberation", "/usr/share/fonts/truetype/liberation2",
                     "/System/Library/Fonts/Supplemental")
_POLICES = {"titre": ("LiberationSerif-Bold.ttf", "Georgia Bold.ttf"),
            "texte": ("LiberationSans-Regular.ttf", "Arial.ttf")}


def _police(role: str) -> Path:
    for dossier in _DOSSIERS_POLICES:
        for nom in _POLICES[role]:
            if (chemin := Path(dossier, nom)).is_file():
                return chemin
    raise DependencyMissing("police absente (paquet fonts-liberation)")


class Police:
    """Chasses d'un TrueType (tables ``cmap`` format 4, ``hmtx``) : largeur réelle d'une ligne."""

    def __init__(self, chemin: Path) -> None:
        d = chemin.read_bytes()
        tables = {d[i:i + 4]: struct.unpack_from(">I", d, i + 8)[0]
                  for i in range(12, 12 + 16 * struct.unpack_from(">H", d, 4)[0], 16)}
        self.em = struct.unpack_from(">H", d, tables[b"head"] + 18)[0]
        nombre = struct.unpack_from(">H", d, tables[b"hhea"] + 34)[0]
        chasses = [struct.unpack_from(">H", d, tables[b"hmtx"] + 4 * i)[0] for i in range(nombre)]
        cmap = tables[b"cmap"]
        for i in range(struct.unpack_from(">H", d, cmap + 2)[0]):
            plateforme, encodage, decalage = struct.unpack_from(">HHI", d, cmap + 4 + 8 * i)
            sous = cmap + decalage
            if (plateforme, encodage) == (3, 1) and struct.unpack_from(">H", d, sous)[0] == 4:
                break
        else:
            raise DependencyMissing("police sans table Unicode lisible")
        n = struct.unpack_from(">H", d, sous + 6)[0] // 2
        fins = struct.unpack_from(f">{n}H", d, sous + 14)
        debuts = struct.unpack_from(f">{n}H", d, sous + 16 + 2 * n)
        deltas = struct.unpack_from(f">{n}H", d, sous + 16 + 4 * n)
        base = sous + 16 + 6 * n
        renvois = struct.unpack_from(f">{n}H", d, base)
        self.chasse: dict[str, int] = {}
        for i, (debut, fin, delta, renvoi) in enumerate(zip(debuts, fins, deltas, renvois)):
            for code in range(debut, min(fin, 0xFFFE) + 1):
                if renvoi:
                    glyphe = struct.unpack_from(">H", d, base + 2 * i + renvoi + 2 * (code - debut))[0]
                    glyphe = (glyphe + delta) & 0xFFFF if glyphe else 0
                else:
                    glyphe = (code + delta) & 0xFFFF
                if glyphe:
                    self.chasse[chr(code)] = chasses[min(glyphe, nombre - 1)]

    def largeur(self, texte: str, taille: int) -> float:
        return sum(self.chasse.get(c, self.em) for c in texte) * taille / self.em

    def couper(self, texte: str, taille: int, largeur: float) -> Optional[list[str]]:
        """Lignes d'au plus ``largeur`` px ; ``None`` si un mot seul dépasse. Aucun mot n'est coupé."""
        lignes: list[str] = []
        for paragraphe in texte.split("\n"):
            ligne = ""
            for mot in paragraphe.split(" "):
                essai = f"{ligne} {mot}" if ligne else mot
                if self.largeur(essai, taille) <= largeur:
                    ligne = essai
                    continue
                if self.largeur(mot, taille) > largeur:
                    return None
                lignes.append(ligne)
                ligne = mot
            if ligne:
                lignes.append(ligne)
        return lignes


def _texte(valeur: Any, nom: str, maximum: int, police: Police) -> str:
    if not isinstance(valeur, str) or not valeur.strip():
        raise InvalidRequest(f"{nom} : obligatoire")
    if len(valeur) > maximum:
        raise InvalidRequest(f"{nom} trop long : {maximum} caractères au plus")
    propre = unicodedata.normalize("NFC", valeur.replace("\r\n", "\n")).strip()
    # Les espaces insécables (dont la fine) restent : elles ne coupent pas la ligne.
    propre = propre.replace("\u202f", "\u00a0")
    absents = sorted({f"U+{ord(c):04X}" for c in propre if c != "\n"
                      and (unicodedata.category(c).startswith("C") or c not in police.chasse)})
    if absents:
        raise InvalidRequest(f"{nom} : caractères que la police ne sait pas écrire (emojis, tabulations, "
                             f"caractères invisibles) : {', '.join(absents[:8])}. Les retirer.")
    return "\n".join(re.sub(" +", " ", p).strip(" ") for p in propre.split("\n"))


def _composer(titre: str, texte: str, signature: Optional[str], fmt: str, avec_photo: bool,
              polices: dict[str, Police]) -> tuple[int, list[tuple[str, str, int, str, int]], int]:
    """(hauteur de la photo, lignes (police, texte, taille, couleur, ligne de base), y du filet)."""
    largeur, hauteur = FORMATS[fmt]
    haut, bas = MARGES_V[fmt]
    photo_h = round(hauteur * 0.46) // 2 * 2 if avec_photo else 0
    if photo_h:
        haut = photo_h + 50
    disponible = hauteur - bas - haut
    utile = (largeur - 2 * MARGE_H) * 0.97  # réserve pour le crénage et l'arrondi des chasses
    for echelle in ECHELLES:
        blocs: list[tuple[str, list[str], int, str, int]] = []  # police, lignes, taille, couleur, espace après
        for role, contenu, corps, couleur, apres in (
                ("texte", signature, 34, "accent", 28), ("titre", titre, 96, "foreground", 72),
                ("texte", texte, 44, "muted", 0)):
            if contenu:
                taille = round(corps * echelle)
                lignes = polices[role].couper(contenu, taille, utile)
                if lignes is None:
                    break
                blocs.append((role, lignes, taille, couleur, round(apres * echelle)))
        else:
            total = sum(round(t * 1.25) * len(l) + a for _, l, t, _, a in blocs)
            if total > disponible:
                continue
            y = haut + (disponible - total) // 2
            placees, filet = [], 0
            for role, lignes, taille, couleur, apres in blocs:
                for ligne in lignes:
                    placees.append((role, ligne, taille, couleur, y + round(taille * 0.98)))
                    y += round(taille * 1.25)
                if role == "titre":
                    filet = y + apres // 2 - 4
                y += apres
            return photo_h, placees, filet
    raise InvalidRequest(f"texte trop long pour le format {fmt} : il ne tient pas, même réduit. "
                         "Raccourcir le titre ou le texte, ou retirer la photo.")


def _copier_photo(depot: Optional[Path], nom: str, dossier: Path) -> tuple[Path, str]:
    """Copie bornée d'une image du dépôt de la personne ; rend (copie, démultiplexeur ffmpeg)."""
    if depot is None:
        raise PermissionDenied("aucun dossier de dépôt autorisé pour les photos")
    refus = InvalidRequest("photo absente du dossier de dépôt autorisé")
    parties = Path(nom).parts
    if not parties or Path(nom).is_absolute() or ".." in parties or "\0" in nom:
        raise refus
    try:
        descripteur = _ouvrir_sous(depot, parties)  # ne suit aucun lien
    except OSError:
        raise refus from None
    with os.fdopen(descripteur, "rb") as flux:
        if os.fstat(flux.fileno()).st_size > PHOTO_OCTETS_MAX:
            raise InvalidRequest("photo trop grosse (20 Mio au plus)")
        debut = flux.read(8)
        # Le format est imposé d'après le contenu : ffmpeg ne le devine pas (liste, playlist, réseau).
        if debut.startswith(b"\x89PNG\r\n\x1a\n"):
            demux = "png_pipe"
        elif debut.startswith(b"\xff\xd8\xff"):
            demux = "jpeg_pipe"
        else:
            raise InvalidRequest("photo : PNG ou JPEG attendu")
        copie = dossier / "photo"
        with copie.open("wb") as sortie:
            sortie.write(debut)
            shutil.copyfileobj(flux, sortie)
    return copie, demux


def _rendre(dossier: Path, fmt: str, jetons: dict[str, Any], photo: Optional[tuple[Path, str]],
            composition: tuple[int, list[tuple[str, str, int, str, int]], int], ffmpeg: str) -> Path:
    largeur, hauteur = FORMATS[fmt]
    photo_h, lignes, filet = composition
    couleur = {nom: "0x" + jetons[nom].lstrip("#") for nom in ("accent", "background", "foreground", "muted")}
    for role in _POLICES:
        shutil.copyfile(_police(role), dossier / f"{role}.ttf")
    filtres = [f"drawbox=x={MARGE_H}:y={filet}:w=130:h=8:color={couleur['accent']}:t=fill"]
    for rang, (role, ligne, taille, jeton, base) in enumerate(lignes):
        (dossier / f"l{rang}.txt").write_text(ligne, encoding="utf-8")
        filtres.append(f"drawtext=fontfile={role}.ttf:textfile=l{rang}.txt:expansion=none:fontsize={taille}:"
                       f"fontcolor={couleur[jeton]}:x={MARGE_H}:y={base}-ascent")
    commande = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={couleur['background']}:s={largeur}x{hauteur}"]
    chaine = ",".join(filtres)
    if photo:
        chemin, demux = photo
        commande += ["-protocol_whitelist", "file", "-max_pixels", str(PHOTO_PIXELS_MAX),
                     "-f", demux, "-i", chemin.name]
        graphe = (f"[1:v]scale={largeur}:{photo_h}:force_original_aspect_ratio=increase,"
                  f"crop={largeur}:{photo_h}[p];[0:v][p]overlay=0:0:format=rgb,{chaine}")
    else:
        graphe = f"[0:v]{chaine}"
    commande += ["-filter_complex", graphe + ",format=rgb24", "-frames:v", "1", "-threads", "1", "rendu.png"]
    try:
        fait = subprocess.run(commande, cwd=dossier, capture_output=True, timeout=DUREE_MAX_S,
                              env={"PATH": os.environ.get("PATH", ""), "HOME": str(dossier)})
    except FileNotFoundError:
        raise DependencyMissing("ffmpeg absent") from None
    except subprocess.TimeoutExpired:
        raise ContentFactoryError("rendu du visuel trop long") from None
    sortie = dossier / "rendu.png"
    if fait.returncode != 0 or not sortie.is_file():
        if photo:
            raise InvalidRequest("photo illisible ou trop grande (40 mégapixels au plus)")
        raise ContentFactoryError("le rendu du visuel a échoué")
    return sortie


@_erreurs_claires
def creer_visuel(atelier: Atelier, titre: str, texte: str, *, format: str = "1:1",
                 signature: Optional[str] = None, photo: Optional[str] = None,
                 ffmpeg: str = "ffmpeg") -> dict[str, Any]:
    """Un PNG sous ``<workspace>/visuels/``, nommé par son SHA-256."""
    atelier._acces()
    atelier._exiger("media.register")  # même droit qu'ajouter un média à l'espace
    if format not in FORMATS:
        raise InvalidRequest(f"format inconnu (attendus : {', '.join(FORMATS)})")
    polices = {role: Police(_police(role)) for role in _POLICES}
    titre = _texte(titre, "titre", TITRE_MAX, polices["titre"])
    texte = _texte(texte, "texte", TEXTE_MAX, polices["texte"])
    if signature is not None:
        signature = _texte(signature, "signature", SIGNATURE_MAX, polices["texte"])
    composition = _composer(titre, texte, signature, format, photo is not None, polices)
    jetons = HouseStyleRegistry().default_style(atelier.workspace_id).resolved_tokens()
    dossier = atelier.racine / atelier.workspace_id / "visuels"
    with atelier._verrou_lourd():  # un seul travail lourd à la fois, comme les rendus
        # L'attente du verrou peut être longue : droits relus.
        atelier._acces()
        atelier._exiger("media.register")
        if len(list(dossier.glob("*.png"))) >= FICHIERS_MAX:
            raise InvalidRequest(f"{FICHIERS_MAX} visuels déjà gardés dans cet espace")
        with tempfile.TemporaryDirectory(prefix="visuel-") as temporaire:
            travail = Path(temporaire)
            source = None if photo is None else _copier_photo(atelier.depot, photo, travail)
            rendu = _rendre(travail, format, jetons, source, composition, ffmpeg)
            empreinte = _sha256(rendu)
            atelier._acces()
            atelier._exiger("media.register")
            sortie = dossier / f"{empreinte}.png"
            with atelier._provisoire(dossier, ".png") as copie:
                creer_prive(copie)
                shutil.copyfile(rendu, copie)
                os.replace(copie, sortie)
    largeur, hauteur = FORMATS[format]
    return {"fichier": f"visuels/{sortie.name}", "sha256": empreinte, "largeur": largeur, "hauteur": hauteur}


@_erreurs_claires
def deposer_visuel(atelier: Atelier, fichier: str, postmill: Any) -> dict[str, str]:
    """Envoie un visuel de l'espace dans la médiathèque Postmill. Ne publie rien.

    Même droit que le dépôt d'une vidéo. Une approbation porte aujourd'hui sur une publication
    vidéo : si l'espace l'exige, aucun visuel ne sort.
    """
    atelier._acces()
    atelier._exiger("publication.enqueue")
    if approbation_obligatoire(atelier.bus.state, atelier.workspace_id):
        raise InvalidRequest("approbation obligatoire dans cet espace : un visuel ne peut pas encore être "
                             "approuvé, il n'est pas déposé")
    if not isinstance(fichier, str) or not _NOM.fullmatch(fichier):
        raise InvalidRequest("visuel introuvable : « fichier » vient de creer_visuel")
    chemin = atelier.racine / atelier.workspace_id / fichier
    try:
        ordinaire = stat.S_ISREG(chemin.lstat().st_mode)
    except OSError:
        ordinaire = False
    if not ordinaire:
        raise InvalidRequest("visuel introuvable : « fichier » vient de creer_visuel")
    return postmill.deposer(chemin, chemin.name, chemin.stem)
