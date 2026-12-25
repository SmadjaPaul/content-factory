"""Adaptateur MakeMyClip (MIT) en sous-processus (PRD-210).

`rendre` traduit un `edit-document/v1` en `composition.json` : MakeMyClip n'est
utilisé que pour enregistrer les médias et exporter. Chaque appel travaille dans
un dossier jetable. Aucun shell. Outils désignés par variables d'environnement :
voir docs/moteur-montage.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

from ..correction import GAIN_MAX_DB, GAIN_MIN_DB
from ..edit import assert_valid_edit_document
from ..errors import ContentFactoryError, DependencyMissing, InvalidRequest
from ..sous_titres_voix import caractere_refuse
from ..hyperframes import RATIOS
from . import audio, inventions
from .aligneur import Aligneur, FuseAlign, appliquer
from .base import ErreurMoteur

#: Placement des sous-titres par hauteur d'image : (corps, marge latérale, ligne de
#: base de la dernière ligne), en proportion. En vertical, le bas de l'écran est
#: occupé par l'interface des réseaux sociaux : le texte reste vers les 3/4.
_SOUS_TITRES_VERTICAL = (1 / 30, 0.08, 0.75)
_SOUS_TITRES_HORIZONTAL = (1 / 20, 0.10, 0.90)
_LIGNES_MAX = 3
_FREQUENCE_SORTIE = 48_000
_FONDU_COUPE_S = 0.008  # comme MakeMyClip à chaque coupe franche
_ENCODAGE_IMAGE = ("-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p")  # comme MakeMyClip
_OCTETS_PAR_PIXEL = 0.15  # mesuré : ~0,11 par intermédiaire sans perte (1,9 Go pour 325 s en 1080p25)
MODELE_WHISPER = "ggml-large-v3-turbo-q5_0.bin"
MODELE_VAD = "ggml-silero-v6.2.0.bin"
_POLICE = {"fontFamily": "Arial", "fontWeight": 700}
_FIT = ("contain", "cover", "blur")
_journal = logging.getLogger(__name__)


@contextmanager
def _erreurs_disque() -> Iterator[None]:
    """Disque plein, copie ou déplacement impossible : une erreur métier, pas une trace."""
    try:
        yield
    except OSError as echec:
        raise ErreurMoteur(f"écriture ou lecture impossible : {echec}") from None


def _publier(source: Path, sortie: Path) -> None:
    """Écrit `sortie` d'un seul coup : elle est entière ou inchangée."""
    sortie.parent.mkdir(parents=True, exist_ok=True)
    descripteur, nom = tempfile.mkstemp(prefix=".", suffix=".partiel", dir=sortie.parent)
    os.close(descripteur)
    try:
        shutil.move(source, nom)  # copie si le dossier de travail est sur un autre disque
        os.replace(nom, sortie)
    finally:
        Path(nom).unlink(missing_ok=True)


@contextmanager
def _arret_sur_sigterm() -> Iterator[None]:
    """SIGTERM devient une exception, pour que le groupe lancé soit arrêté.

    Seulement dans le fil principal et si personne n'a déjà son propre gestionnaire.
    """
    if (threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL):
        yield
        return

    def arreter(*_: Any) -> None:
        raise SystemExit(128 + signal.SIGTERM)

    signal.signal(signal.SIGTERM, arreter)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


class MakeMyClip:
    def __init__(self, environnement: Optional[Mapping[str, str]] = None, *, delai_s: float = 3600) -> None:
        self.env = dict(os.environ if environnement is None else environnement)
        self.env.pop("POSTMILL_API_KEY", None)  # ni node, ni ffmpeg, ni whisper n'en ont besoin
        self.delai_s = delai_s
        #: Origine des dates de la dernière transcription : ``{"dates", "raison"?}``.
        self.datage: dict[str, str] = {"dates": "whisper"}
        #: Textes retirés de la dernière transcription : ``{"texte", "debut_ms", "fin_ms"}``.
        self.ecartes: list[dict[str, Any]] = []
        #: La détection de voix a manqué : la dernière transcription n'a pas été contrôlée.
        self.voix_non_controlee = False

    # --- Outils ------------------------------------------------------------

    def _outil(self, variable: str, defaut: str) -> str:
        choix = self.env.get(variable) or defaut
        chemin = shutil.which(choix, path=self.env.get("PATH"))
        if chemin is None:
            raise DependencyMissing(f"outil introuvable : {choix!r} (variable {variable})")
        return chemin

    def _fichier(self, variable: str, defaut: str = "") -> str:
        chemin = self.env.get(variable) or defaut
        if not chemin or not Path(chemin).is_file():
            raise DependencyMissing(f"fichier introuvable : {chemin or '(non défini)'} (variable {variable})")
        return chemin

    def _lancer(self, commande: list[str], *, cwd: Optional[Path] = None, verrou: bool = False,
                env: Optional[Mapping[str, str]] = None, journal: bool = False) -> bytes:
        nom = Path(commande[0]).name
        if verrou and self.env.get("CF_VERROU"):
            commande = [self._fichier("CF_VERROU"), *commande]
        with _arret_sur_sigterm():
            try:
                processus = subprocess.Popen(commande, cwd=cwd, env=dict(env or self.env), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            except OSError as echec:
                raise ErreurMoteur(f"{nom} : lancement impossible ({echec})") from None
            try:
                sortie, erreur = processus.communicate(timeout=self.delai_s)
            except subprocess.TimeoutExpired:
                raise ErreurMoteur(f"{nom} : délai de {self.delai_s:g} s dépassé") from None
            finally:
                # Toujours tout le groupe : un petit-fils peut survivre à son parent.
                try:
                    os.killpg(processus.pid, signal.SIGKILL)
                except OSError:  # groupe déjà vide
                    pass
                processus.communicate()
        if processus.returncode:
            detail = (erreur or sortie).decode("utf-8", "replace").strip()[-1500:]
            raise ErreurMoteur(f"{nom} a échoué (code {processus.returncode}) : {detail}")
        return erreur if journal else sortie

    @contextmanager
    def _jetable(self, dossier: Path, prefixe: str) -> Iterator[Path]:
        # SIGTERM reste intercepté entre deux sous-processus : le dossier est toujours retiré.
        with _erreurs_disque(), _arret_sur_sigterm():
            Path(dossier).mkdir(parents=True, exist_ok=True)
            travail = Path(tempfile.mkdtemp(prefix=prefixe, dir=Path(dossier).resolve()))
            try:
                yield travail
            finally:
                shutil.rmtree(travail, ignore_errors=True)

    # --- Son ---------------------------------------------------------------

    def _pcm(self, media: Path, sortie: str, *format_sortie: str) -> bytes:
        media = Path(media).resolve()
        if not media.is_file():
            raise InvalidRequest(f"média introuvable : {media}")
        return self._lancer([self._outil("MAKEMYCLIP_FFMPEG_PATH", "ffmpeg"), "-v", "error", "-nostdin", "-y",
                             "-i", str(media), "-vn", "-ac", "1", "-ar", str(audio.FREQUENCE),
                             *format_sortie, sortie])

    def _energies(self, media: Path) -> list[float]:
        return audio.energies(self._pcm(media, "-", "-f", "s16le"))

    def pauses(self, media: Path, minimum_ms: int = 200) -> list[dict[str, int]]:
        return [{"debut_ms": a, "fin_ms": b} for a, b in audio.silences(self._energies(media), minimum_ms)]

    def parole_non_transcrite(self, media: Path, mots: list[dict[str, Any]]) -> list[dict[str, int]]:
        """Zones audibles sans mot (« euh »…) : à ne pas traiter comme des pauses."""
        return audio.parole_non_transcrite(mots, self._energies(media))

    def transcrire(self, media: Path, dossier: Path, *, source_id: str = "src-1",
                   langue: str = "fr", premier_id: int = 0) -> list[dict[str, Any]]:
        """Mots d'une source, numérotés à partir de `premier_id`.

        Les ids ne sont uniques que dans un appel : avec plusieurs sources,
        l'appelant passe `premier_id` ou renumérote (comme l'atelier).
        """
        # Pas de VAD (donc pas MAKEMYCLIP_WHISPER_PATH, qui l'ajoute) : il décale les dates des mots.
        whisper = self._outil("CF_WHISPER_PATH", "whisper-cli")
        modele = self._fichier("MAKEMYCLIP_WHISPER_MODEL",
                               f"{self.env.get('CF_OUTILS', '')}/modeles/{MODELE_WHISPER}")
        pcm = self._pcm(media, "-", "-f", "s16le")
        niveaux = audio.energies(pcm)
        morceaux = audio.troncons(niveaux)
        self.datage = {"dates": "whisper"}
        self.ecartes = []
        self.voix_non_controlee = False
        if not morceaux:
            return []
        par_ms = audio.FREQUENCE // 1000 * 2  # octets
        mots: list[dict[str, Any]] = []
        with self._jetable(dossier, "transcription-") as travail:
            fichiers = [travail / f"{rang}.wav" for rang in range(len(morceaux))]
            for fichier, (debut, fin) in zip(fichiers, morceaux):
                with wave.open(str(fichier), "wb") as son:
                    son.setparams((1, 2, audio.FREQUENCE, 0, "NONE", ""))
                    son.writeframes(pcm[debut * par_ms:fin * par_ms])
            # Un seul processus pour tous les morceaux : le modèle n'est chargé qu'une fois.
            self._lancer([whisper, "-m", modele, "-l", langue, "-ml", "1", "-sow", "-oj", "-np",
                          *map(str, fichiers)], verrou=True)
            for fichier, (debut, fin) in zip(fichiers, morceaux):
                try:
                    brut = json.loads(Path(f"{fichier}.json").read_bytes().decode("utf-8", "replace"))
                except (OSError, ValueError) as erreur:
                    raise ErreurMoteur(f"transcription illisible : {erreur}") from None
                entendus = mots_de_whisper(brut)
                if entendus:
                    voix = self._voix(fichier)
                    self.voix_non_controlee |= voix is None
                    entendus, ecarte = inventions.trier(entendus, voix)
                    if ecarte:
                        self.ecartes.append({"texte": ecarte, "debut_ms": debut, "fin_ms": fin})
                for mot in entendus:
                    depart = min(debut + mot["debut_ms"], fin - audio.PAS_MS)
                    mots.append({**mot, "debut_ms": depart,
                                 "fin_ms": max(depart + audio.PAS_MS, min(debut + mot["fin_ms"], fin))})
        mots = self._aligner(pcm, audio.recaler(mots, niveaux), dossier, niveaux)
        return [{"id": i, "source_id": source_id, **mot} for i, mot in enumerate(mots, premier_id)]

    def _voix(self, son: Path) -> Optional[bool]:
        """Y a-t-il une voix dans ce WAV ? ``None`` sans détecteur : rien ne sera retiré."""
        modele = self.env.get("CF_VAD_MODELE") or str(Path(self.env.get("MAKEMYCLIP_WHISPER_MODEL") or
                                                           f"{self.env.get('CF_OUTILS', '')}/modeles/{MODELE_WHISPER}")
                                                      .with_name(MODELE_VAD))
        try:
            if not Path(modele).is_file():
                raise DependencyMissing(f"fichier introuvable : {modele} (variable CF_VAD_MODELE)")
            sortie = self._lancer([self._outil("CF_VAD_PATH", "whisper-vad-speech-segments"), "-vm", modele,
                                   "-vt", str(inventions.SEUIL_VOIX), "-np", "-f", str(son)], verrou=True)
        except (DependencyMissing, ErreurMoteur) as echec:
            _journal.warning("détection de voix impossible, aucun texte écarté : %s", echec)
            return None
        voix = inventions.voix_detectee(sortie.decode("utf-8", "replace"))
        if voix is None:
            _journal.warning("détection de voix : sortie illisible, aucun texte écarté")
        return voix

    def _aligneur(self) -> Optional[Aligneur]:
        """FuseAlign s'il est désigné ; `None` (dates Whisper) sans rien dire s'il ne l'est pas."""
        if not (self.env.get("CF_FUSEALIGN") or self.env.get("CF_FUSEALIGN_MODELE")):
            return None
        return FuseAlign(self._outil("CF_FUSEALIGN", "fusealign-cli"), self._fichier("CF_FUSEALIGN_MODELE"),
                         self._lancer)

    def _aligner(self, pcm: bytes, mots: list[dict[str, Any]], dossier: Path,
                 niveaux: Sequence[float] = ()) -> list[dict[str, Any]]:
        """Dates revues par l'aligneur, sinon dates Whisper ; `datage` dit lesquelles et pourquoi."""
        self.datage = {"dates": "whisper"}
        if not mots:
            return mots
        try:
            aligneur = self._aligneur()
            if aligneur is None:
                self.datage["raison"] = "aucun aligneur configuré (CF_FUSEALIGN, CF_FUSEALIGN_MODELE)"
                return mots
            with self._jetable(dossier, "alignement-") as travail:
                son = travail / "source.wav"
                with wave.open(str(son), "wb") as fichier:
                    fichier.setparams((1, 2, audio.FREQUENCE, 0, "NONE", ""))
                    fichier.writeframes(pcm)
                places = aligneur.placer(son, mots, travail)
            silences = audio.silences(niveaux, 200) if niveaux else []
            dates = appliquer(mots, places, len(pcm) // 2 * 1000 // audio.FREQUENCE, silences)
        except (DependencyMissing, ErreurMoteur) as echec:
            _journal.warning("alignement impossible, dates Whisper conservées : %s", echec)
            self.datage["raison"] = ("aligneur introuvable (CF_FUSEALIGN, CF_FUSEALIGN_MODELE)"
                                     if isinstance(echec, DependencyMissing) else "l'alignement a échoué")
            return mots
        self.datage = {"dates": "fusealign"}
        return dates

    # --- Rendu -------------------------------------------------------------

    def rendre(self, document: Mapping[str, Any], medias: Mapping[str, Path], ratio: str, sortie: Path,
               dossier: Path, *, cadrage: Optional[Mapping[str, Any]] = None) -> Path:
        """Exporte `document` en MP4. `cadrage` : ``{"fit": "cover"|"contain"|"blur", "x", "y"}``."""
        composition = traduire(document, ratio, cadrage)
        fichiers = _verifier_medias(document, medias, composition)
        node, cli = self._outil("CF_NODE", "node"), self._fichier(
            "CF_MAKEMYCLIP_CLI", f"{self.env.get('CF_OUTILS', '')}/makemyclip/dist/cli.js")
        ffmpeg = self._outil("MAKEMYCLIP_FFMPEG_PATH", "ffmpeg")
        sortie = Path(sortie)
        if sortie.is_dir():
            raise InvalidRequest(f"la sortie est un dossier : {sortie}")
        if sortie.exists() and any(Path(m).exists() and os.path.samefile(sortie, m) for m in medias.values()):
            raise InvalidRequest("la sortie désigne un des médias : il serait écrasé")
        sortie = sortie.resolve()
        groupes = lots(composition)
        with self._jetable(dossier, "rendu-") as travail:
            _verifier_espace(composition, groupes, travail)
            env = {**self.env, "MAKEMYCLIP_FFMPEG_PATH": ffmpeg,
                   "PATH": f"{Path(ffmpeg).parent}{os.pathsep}{self.env.get('PATH', '')}"}

            fichiers = {**fichiers, **self._figer(ffmpeg, travail, composition, fichiers)}
            groupes = lots(composition)

            def exporter(partie: dict[str, Any], destination: Path) -> None:
                """Un projet MakeMyClip jetable : ses fichiers intermédiaires partent avec lui."""
                with self._jetable(travail, "lot-") as projet:
                    self._exporter([node, cli], env, projet, partie, fichiers, destination)

            provisoire = travail / "export.mp4"
            if len(groupes) == 1:
                brut = travail / "lot.mp4"
                exporter(composition, brut)
                n = _nombre_images(composition, composition["fps"])
                self._completer(ffmpeg, brut, provisoire, n, composition["fps"], son=True)
            else:
                self._assembler(ffmpeg, travail, composition, groupes, exporter, provisoire)
            voix_off = document.get("voix_off")
            # Après la fin du montage (coupé depuis), la voix n'est pas entendue.
            if voix_off and voix_off["debut_ms"] < document["duration_ms"]:
                mixe = travail / "voix.mp4"
                self._poser_voix(ffmpeg, provisoire, _voix_de(medias, voix_off), voix_off,
                                 document["duration_ms"], composition["loudness"]["targetLufs"], mixe)
                provisoire = mixe
            _publier(provisoire, sortie)
        return sortie

    def _poser_voix(self, ffmpeg: str, video: Path, voix: Path, reglage: Mapping[str, Any], duree_ms: int,
                    cible: float, destination: Path) -> None:
        """Ajoute la voix au son du montage déjà exporté : image copiée, durée inchangée.

        La voix est normalisée à la même cible que le montage ; le son du montage baisse pendant elle.
        """
        debut, fin = reglage["debut_ms"], reglage["debut_ms"] + reglage["duree_ms"]
        total = round(duree_ms * _FREQUENCE_SORTIE / 1000)
        stereo = f"aresample={_FREQUENCE_SORTIE},aformat=channel_layouts=stereo"
        graphe = (f"[1:a:0]{stereo},loudnorm=I={cible}:TP=-1.5:LRA=11,aresample={_FREQUENCE_SORTIE},"
                  f"adelay={debut}:all=1,apad,atrim=end_sample={total}")
        if self._a_du_son(ffmpeg, video):
            graphe += (f"[voix];[0:a:0]{stereo},volume={reglage['volume_origine_db']}dB:"
                       f"enable='between(t,{debut / 1000:.3f},{fin / 1000:.3f})'[fond];"
                       # La voix s'ajoute au son : le limiteur évite la saturation, sans remonter le niveau.
                       "[fond][voix]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.84:level=false:latency=1,"
                       f"atrim=end_sample={total}")
        self._lancer([ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(video), "-i", str(voix),
                      "-filter_complex", graphe + "[a]", "-map", "0:v:0", "-map", "[a]", "-c:v", "copy",
                      "-c:a", "aac", "-b:a", "192k", "-ar", str(_FREQUENCE_SORTIE),
                      "-movflags", "+faststart", str(destination)], verrou=True)

    def _figer(self, ffmpeg: str, travail: Path, composition: Mapping[str, Any],
               fichiers: Mapping[str, Path]) -> dict[str, Path]:
        """Un petit média par pause : première image du plan suivant, fond sonore de la pièce.

        Le fond est un silence mesuré de la même source, le plus proche du plan, répété ;
        sans silence mesuré, la pause est muette.
        """
        fps, silences, prepares = composition["fps"], {}, {}
        for clip in composition["tracks"][0]["clips"]:
            if not clip.pop("pause", False):
                continue
            source, instant, duree = clip["source_id"], clip["sourceInSec"], _duree_ms(clip)
            if source not in silences:  # une source sans piste son donne une pause muette
                silences[source] = ([(s["debut_ms"], s["fin_ms"]) for s in self.pauses(fichiers[source])]
                                    if self._a_du_son(ffmpeg, fichiers[source]) else [])
            fond = _fond(silences[source], round(instant * 1000))
            echantillons = round(duree * _FREQUENCE_SORTIE / 1000)
            if fond:
                entree = ["-ss", f"{fond[0] / 1000:.3f}", "-t", f"{(fond[1] - fond[0]) / 1000:.3f}",
                          "-i", str(fichiers[source])]
                son = (f"[1:a:0]aresample={_FREQUENCE_SORTIE},aformat=channel_layouts=stereo,"
                       f"aloop=loop=-1:size={(fond[1] - fond[0]) * _FREQUENCE_SORTIE // 1000},")
            else:
                entree, son = [], f"anullsrc=r={_FREQUENCE_SORTIE}:cl=stereo,"
            nom = f"pause-{len(prepares)}"
            fichier = travail / f"{nom}.mp4"
            graphe = (f"[0:v:0]trim=end_frame=1,scale=trunc(iw/2)*2:trunc(ih/2)*2,"  # yuv420p : côtés pairs
                      f"tpad=stop_mode=clone:stop_duration={duree / 1000:.3f},fps={fps}[v];"
                      f"{son}atrim=end_sample={echantillons}[a]")
            self._lancer([ffmpeg, "-v", "error", "-nostdin", "-y", "-ss", f"{instant:.3f}",
                          "-i", str(fichiers[source]), *entree, "-filter_complex", graphe,
                          "-map", "[v]", "-map", "[a]", "-frames:v", str(round(duree * fps / 1000)),
                          "-c:v", "libx264", "-preset", "fast", "-crf", "12", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "192k", str(fichier)], verrou=True)
            clip.update(source_id=nom, sourceInSec=0.0, sourceOutSec=duree / 1000)
            prepares[nom] = fichier
        return prepares

    def _a_du_son(self, ffmpeg: str, media: Path) -> bool:
        return bool(self._lancer([str(Path(ffmpeg).with_name("ffprobe")), "-v", "error", "-select_streams", "a",
                                  "-show_entries", "stream=index", "-of", "csv=p=0", str(media)]).strip())

    def _exporter(self, outil: list[str], env: Mapping[str, str], projet: Path, composition: Mapping[str, Any],
                  fichiers: Mapping[str, Path], destination: Path) -> None:
        env = {**env, "MAKEMYCLIP_WORKSPACE": str(projet)}
        composition = json.loads(json.dumps(composition))  # copie : les `mediaId` y sont écrits

        def clip(*arguments: str, verrou: bool = False) -> bytes:
            return self._lancer([*outil, "timeline", *arguments], cwd=projet, env=env, verrou=verrou)

        clip("new", "--width", str(composition["width"]), "--height", str(composition["height"]),
             "--fps", str(composition["fps"]))
        # `add-media` enregistre le média (session.json) et donne son identifiant.
        utiles = dict.fromkeys(c["source_id"] for c in composition["tracks"][0]["clips"])
        ids = {source: json.loads(clip("add-media", str(fichiers[source])))["mediaId"] for source in utiles}
        chemin = projet / "composition.json"
        base = json.loads(chemin.read_text("utf-8"))
        for element in composition["tracks"][0]["clips"]:
            element.pop("suite", None)
            element["mediaId"] = ids[element.pop("source_id")]
        chemin.write_text(json.dumps({**base, **composition}, ensure_ascii=False), "utf-8")
        clip("export", str(destination), verrou=True)
        if not destination.is_file() or not destination.stat().st_size:
            raise ErreurMoteur("MakeMyClip n'a produit aucun fichier")

    def _assembler(self, ffmpeg: str, travail: Path, composition: Mapping[str, Any],
                   groupes: list[dict[str, Any]], exporter: Any, destination: Path) -> None:
        """Exporte lot par lot puis assemble : image copiée, son réuni en PCM et encodé une seule fois.

        MakeMyClip réencode tout le montage à chaque plan ajouté : sans lots, le temps
        et le disque croissent avec le carré du nombre de plans.
        """
        fps = composition["fps"]
        base = [ffmpeg, "-v", "error", "-nostdin", "-y"]
        brut = ["-f", "s16le", "-ar", str(_FREQUENCE_SORTIE), "-ac", "2"]
        images, liste = 0, []
        with (travail / "son.pcm").open("wb") as son:
            for rang, partie in enumerate(groupes):
                lot, image, pcm = (travail / f"{rang}{suffixe}" for suffixe in (".mp4", ".image.mp4", ".pcm"))
                exporter(partie, lot)
                n = _nombre_images(partie, fps)
                images += n
                echantillons = round(n * _FREQUENCE_SORTIE / fps)
                # Longueur exacte (l'AAC ajoute une amorce et un reste), et le même
                # court fondu qu'à toute coupe franche entre deux lots.
                filtres = ["apad", f"atrim=end_sample={echantillons}"]
                # Pas de fondu à l'intérieur d'un même plan découpé : le son y est continu.
                if rang and not partie["tracks"][0]["clips"][0].get("suite"):
                    filtres.append(f"afade=t=in:st=0:d={_FONDU_COUPE_S}")
                if rang < len(groupes) - 1 and not groupes[rang + 1]["tracks"][0]["clips"][0].get("suite"):
                    filtres.append(f"afade=t=out:st={n / fps - _FONDU_COUPE_S:.6f}:d={_FONDU_COUPE_S}")
                self._lancer([*base, "-i", str(lot), "-map", "0:a:0", "-af", ",".join(filtres), *brut, str(pcm)])
                with pcm.open("rb") as morceau:
                    shutil.copyfileobj(morceau, son)
                # Image seule : la durée du son décalerait sinon le lot suivant.
                self._completer(ffmpeg, lot, image, n, fps, rang=rang + 1)
                lot.unlink()
                pcm.unlink()
                liste.append(f"file '{image.name}'\n")
        (travail / "images.txt").write_text("".join(liste), "utf-8")
        cible = composition["loudness"]["targetLufs"]
        filtre = self._loudnorm(ffmpeg, travail, brut, cible)
        if filtre:  # `loudnorm` rend des blocs de 100 ms : on revient à la longueur exacte
            total = round(images * _FREQUENCE_SORTIE / fps)
            filtre[1] += f",aresample={_FREQUENCE_SORTIE},atrim=end_sample={total},asetpts=N/SR/TB"
        self._lancer([*base, "-f", "concat", "-i", "images.txt", *brut, "-i", "son.pcm",
                      "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", *filtre,
                      "-c:a", "aac", "-b:a", "192k", "-ar", str(_FREQUENCE_SORTIE),
                      "-movflags", "+faststart", str(destination)], cwd=travail, verrou=True)
        if (rendues := self._images(ffmpeg, destination)) != images:
            raise ErreurMoteur(f"assemblage incomplet : {rendues} images au lieu de {images}")

    def _completer(self, ffmpeg: str, lot: Path, destination: Path, n: int, fps: float, *,
                   son: bool = False, rang: int = 1) -> None:
        """Écrit dans `destination` les `n` images attendues d'un export (avec son son si `son`).

        MakeMyClip peut rendre une image de moins (recherche dans une source à 29,97 i/s) : l'image
        est alors réencodée, la voisine répétée. Tout autre écart est refusé.
        """
        rendues = self._images(ffmpeg, lot)
        if rendues not in (n - 1, n):  # seul écart connu : une image au début
            raise ErreurMoteur(f"lot {rang} incomplet : {rendues} images au lieu de {n}")
        if rendues == n and son:
            os.replace(lot, destination)
            return
        reencodage = ["-vf", f"fps={fps}:start_time=0,tpad=stop_mode=clone:stop_duration=1",
                      "-frames:v", str(n), *_ENCODAGE_IMAGE]
        pistes = ["-map", "0:v:0", *(["-map", "0:a:0", "-c:a", "copy", "-movflags", "+faststart"] if son else [])]
        self._lancer([ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(lot), *pistes,
                      *(["-c", "copy"] if rendues == n else reencodage), str(destination)], verrou=rendues != n)

    def _images(self, ffmpeg: str, media: Path) -> int:
        sonde = self._lancer([str(Path(ffmpeg).with_name("ffprobe")), "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(media)])
        try:
            return int(sonde.strip())
        except ValueError:
            raise ErreurMoteur(f"nombre d'images illisible : {media.name}") from None

    def _loudnorm(self, ffmpeg: str, travail: Path, brut: list[str], cible: float) -> list[str]:
        """Filtre `loudnorm` en deux passes, avec les réglages de MakeMyClip, sur tout le son."""
        reglage = f"loudnorm=I={cible}:TP=-1.5:LRA=11"
        rapport = self._lancer([ffmpeg, "-hide_banner", "-nostats", "-nostdin", *brut, "-i", "son.pcm",
                                "-af", f"{reglage}:print_format=json", "-f", "null", "-"],
                               cwd=travail, journal=True)
        bloc = next((b for b in re.findall(rb"\{[^{}]*\}", rapport) if b'"input_i"' in b), None)
        if bloc is None:
            raise ErreurMoteur("mesure du volume illisible")
        m = {cle: float(valeur) for cle, valeur in json.loads(bloc).items() if cle != "normalization_type"}
        if not all(math.isfinite(m[c]) for c in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")):
            return []  # silence : rien à normaliser
        fort = m["input_i"] > 0 or m["input_thresh"] > 0 or m["input_tp"] > 99
        return ["-af", f"{reglage}:measured_I={min(m['input_i'], 0)}:measured_TP={min(m['input_tp'], 99)}"
                       f":measured_LRA={m['input_lra']}:measured_thresh={min(m['input_thresh'], 0)}"
                       f":offset={m['target_offset']}:linear={'false' if fort else 'true'}"]


def _voix_de(medias: Mapping[str, Path], reglage: Mapping[str, Any]) -> Path:
    """Le fichier de la voix off, désigné par ``medias["voix_off"]``, à l'empreinte du document."""
    chemin = Path(medias["voix_off"]) if "voix_off" in medias else None
    if chemin is None or not chemin.is_file():
        raise InvalidRequest("aucun fichier pour la voix off")
    with chemin.open("rb") as flux:
        if hashlib.file_digest(flux, "sha256").hexdigest() != reglage["sha256"]:
            raise InvalidRequest("voix off : le fichier ne correspond pas à l'empreinte")
    return chemin.resolve()


def _fond(silences: Sequence[tuple[int, int]], instant_ms: int) -> Optional[tuple[int, int]]:
    """Le silence mesuré le plus proche de `instant_ms`, rogné de 20 ms (1 s au plus)."""
    rognes = [(a + 20, min(b - 20, a + 1020)) for a, b in silences if b - a >= 140]
    return min(rognes, key=lambda s: max(s[0] - instant_ms, instant_ms - s[1], 0), default=None)


def _duree_ms(clip: Mapping[str, Any]) -> int:
    return round((clip["sourceOutSec"] - clip["sourceInSec"]) * 1000)


def _nombre_images(composition: Mapping[str, Any], fps: float) -> int:
    return round(sum(_duree_ms(c) for c in composition["tracks"][0]["clips"]) * fps / 1000)


def _troncons_de_plan(clip: Mapping[str, Any], fps: float, duree_max_ms: int) -> list[dict[str, Any]]:
    """Un plan trop long devient des tronçons contigus, égaux à une image près."""
    total = _duree_ms(clip)
    if total <= duree_max_ms:
        return [dict(clip)]
    nombre = math.ceil(total / duree_max_ms)
    images = round(total * fps / 1000)
    bornes = [round(round(images * k / nombre) * 1000 / fps) for k in range(nombre)] + [total]
    depart, entree = round(clip["startSec"] * 1000), round(clip["sourceInSec"] * 1000)
    fondus = {"fadeIn": 0, "fadeOut": nombre - 1}
    if any(e["durationSec"] * 1000 > min(b - a for a, b in zip(bornes, bornes[1:]))
           for e in clip["effects"] if e["type"] in fondus):
        raise InvalidRequest("fondu trop long pour un plan de cette durée")
    return [{**clip, "id": f"{clip['id']}_{k}", "suite": k > 0, "startSec": (depart + a) / 1000,
             "sourceInSec": (entree + a) / 1000, "sourceOutSec": (entree + b) / 1000,
             "effects": [e for e in clip["effects"] if fondus.get(e["type"], k) == k]}
            for k, (a, b) in enumerate(zip(bornes, bornes[1:]))]


def lots(composition: Mapping[str, Any], plans_max: int = 6, duree_max_ms: int = 60_000) -> list[dict[str, Any]]:
    """Découpe une composition en petits montages indépendants, temps repartant de zéro.

    Les sous-titres à cheval sur deux lots sont partagés ; la normalisation du
    volume est retirée des lots : elle se fait une fois, sur l'ensemble.
    """
    image, *textes = composition["tracks"]
    groupes: list[list[dict[str, Any]]] = [[]]
    for clip in (t for c in image["clips"] for t in _troncons_de_plan(c, composition["fps"], duree_max_ms)):
        courant = groupes[-1]
        if courant and (len(courant) >= plans_max
                        or sum(map(_duree_ms, courant)) + _duree_ms(clip) > duree_max_ms):
            groupes.append(courant := [])
        courant.append(clip)
    if len(groupes) == 1:
        return [dict(composition)]
    parties, depart = [], 0
    for plans in groupes:
        fin = depart + sum(map(_duree_ms, plans))
        clips, instant = [], 0
        for clip in plans:
            clips.append({**clip, "startSec": instant / 1000})
            instant += _duree_ms(clip)
        pistes = [{**image, "clips": clips}]
        for piste in textes:
            dedans = []
            for texte in piste["clips"]:
                a = round(texte["startSec"] * 1000)
                b = min(a + round(texte["durationSec"] * 1000), fin)
                a = max(a, depart)
                if b > a:
                    dedans.append({**texte, "startSec": (a - depart) / 1000, "durationSec": (b - a) / 1000})
            if dedans:
                pistes.append({**piste, "clips": dedans})
        parties.append({**composition, "tracks": pistes, "loudness": None})
        depart = fin
    return parties


def _verifier_espace(composition: Mapping[str, Any], groupes: list[dict[str, Any]], dossier: Path) -> None:
    """Refuse de commencer un rendu que le disque ne pourra pas finir."""
    durees = [sum(map(_duree_ms, g["tracks"][0]["clips"])) / 1000 for g in groupes]
    pixels_par_s = composition["width"] * composition["height"] * composition["fps"]
    # Intermédiaires sans perte du plus gros lot (plans, puis deux replis), puis
    # les lots gardés, le son PCM et le fichier final.
    besoin = int(pixels_par_s * _OCTETS_PAR_PIXEL * max(durees) * 3 + sum(durees) * 2_500_000 + 200_000_000)
    libre = shutil.disk_usage(dossier).free
    if libre < besoin:
        raise ErreurMoteur(f"espace disque insuffisant : environ {besoin / 1e9:.1f} Go nécessaires, "
                           f"{libre / 1e9:.1f} Go libres sur le disque de {dossier}")


def mots_de_whisper(brut: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Mots de la sortie `-oj -ml 1 -sow` ; la ponctuation seule rejoint le mot d'avant."""
    mots: list[dict[str, Any]] = []
    for segment in brut.get("transcription") or []:
        texte = str(segment.get("text", "")).strip()
        debut, fin = segment["offsets"]["from"], segment["offsets"]["to"]
        if not texte or re.fullmatch(r"\[.*\]|\(.*\)|\*.*\*|♪+", texte):
            continue  # annotations (« [Musique] ») : ce ne sont pas des mots
        if re.fullmatch(r"[-–—]+", texte):
            continue  # tiret de changement de locuteur : ne doit pas finir en sous-titre
        if not re.search(r"\w", texte):
            if mots:
                mots[-1]["texte"] += texte if texte in ".,…" else f" {texte}"
            continue
        mots.append({"texte": texte, "debut_ms": debut, "fin_ms": max(fin, debut + audio.PAS_MS)})
    return mots


def traduire(document: Mapping[str, Any], ratio: str,
             cadrage: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Document validé → composition MakeMyClip (le média est encore désigné par `source_id`).

    Lève :class:`InvalidRequest` pour tout ce qui ne serait pas rendu fidèlement.
    """
    if not isinstance(document, Mapping):
        raise InvalidRequest("document de montage attendu")
    try:
        assert_valid_edit_document(document)
        return _composition(document, ratio, cadrage)
    except ContentFactoryError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as echec:
        raise InvalidRequest(f"document ou réglage non conforme : {type(echec).__name__} {echec}") from None


def _composition(document: Mapping[str, Any], ratio: str, cadrage: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    if ratio not in RATIOS:
        raise InvalidRequest(f"ratio {ratio!r} non pris en charge (attendus : {', '.join(RATIOS)})")
    pistes: dict[str, list[Mapping[str, Any]]] = {}
    for piste in document["tracks"]:
        pistes.setdefault(piste["kind"], []).append(piste)
    if len(pistes.get("video", [])) != 1:
        raise InvalidRequest("il faut exactement une piste vidéo")
    if document.get("transitions"):
        raise InvalidRequest("les transitions ne sont pas prises en charge")
    if any(p.get("elements") for p in pistes.get("overlay", [])):
        raise InvalidRequest("les incrustations (overlay) ne sont pas prises en charge")
    melange = document.get("audio") or {}
    if melange.get("music_bed"):
        raise InvalidRequest("la musique de fond n'est pas prise en charge")

    def actifs(piste: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        return sorted((c for c in piste.get("clips") or [] if c.get("enabled", True)),
                      key=lambda c: c.get("start_ms", 0))

    plans = actifs(pistes["video"][0])
    if not plans:
        raise InvalidRequest("aucun plan vidéo à rendre")
    attendu = 0
    for plan in plans:
        if plan.get("speed", 1.0) != 1.0:
            raise InvalidRequest(f"clip {plan['id']} : les changements de vitesse ne sont pas pris en charge")
        debut = plan.get("start_ms", 0)
        attendu += plan.get("pause_avant_ms", 0)
        if debut != attendu:
            nature = "trou" if debut > attendu else "chevauchement"
            raise InvalidRequest(f"{nature} avant le clip {plan['id']} : début à {debut} ms, attendu {attendu} ms")
        attendu += plan["out_ms"] - plan["in_ms"]
    if attendu != document["duration_ms"]:
        raise InvalidRequest(f"trou en fin de montage : les plans durent {attendu} ms, "
                             f"le document {document['duration_ms']} ms")

    # Une piste audio n'est acceptée que comme miroir des plans : son son est celui du plan.
    def place(c: Mapping[str, Any]) -> tuple[Any, ...]:
        return c["source_id"], c["in_ms"], c["out_ms"], c.get("start_ms", 0)

    reglages = {e["clip_id"]: e for e in melange.get("mix") or []}
    par_place = {place(p): reglages.get(p["id"], {}) for p in plans}
    for son in (c for piste in pistes.get("audio", []) for c in actifs(piste)):
        if place(son) not in par_place:
            raise InvalidRequest(f"clip audio {son['id']} : un son décalé de son image n'est pas pris en charge")
        if son["id"] in reglages:
            par_place[place(son)] = reglages[son["id"]]

    largeur, hauteur = RATIOS[ratio]
    if cadrage is not None and not isinstance(cadrage, Mapping):
        raise InvalidRequest("cadrage attendu : {\"fit\", \"x\", \"y\"}")
    cadrage = cadrage or {}
    fit = cadrage.get("fit") or ("cover" if hauteur > largeur else "contain")
    x, y = cadrage.get("x", 0.5), cadrage.get("y", 0.5)
    if fit not in _FIT or not all(_entre(v, 0, 1) for v in (x, y)):
        raise InvalidRequest(f"cadrage invalide : fit parmi {_FIT}, x et y entre 0 et 1")

    par_plan = (document.get("correction") or {}).get("cadrage") or {}
    clips = []
    for rang, plan in enumerate(plans, 1):
        element: dict[str, Any] = {
            "kind": "media", "id": f"clip_{rang:08x}", "source_id": plan["source_id"],
            "startSec": plan.get("start_ms", 0) / 1000, "sourceInSec": plan["in_ms"] / 1000,
            "sourceOutSec": plan["out_ms"] / 1000, "effects": _effets(par_place[place(plan)]),
        }
        # Le cadrage porté par le document (par plan) prime sur celui de l'appel.
        choisi = par_plan.get(plan["id"]) or {}
        px, py = choisi.get("x", x), choisi.get("y", y)
        if not (_entre(px, 0, 1) and _entre(py, 0, 1)):
            raise InvalidRequest(f"clip {plan['id']} : cadrage x et y entre 0 et 1 attendus")
        if fit == "cover" and (px, py) != (0.5, 0.5):
            element["transform"] = {"x": px, "y": py}
        if pause := plan.get("pause_avant_ms", 0):  # fichier préparé par `rendre` : voir `_figer`
            clips.append({**element, "id": f"pause_{rang:08x}", "pause": True,
                          "startSec": (plan["start_ms"] - pause) / 1000,
                          "sourceOutSec": (plan["in_ms"] + pause) / 1000,
                          "effects": [e for e in element["effects"] if e["type"] not in ("fadeIn", "fadeOut")]})
        clips.append(element)

    pistes_rendu = [{"id": "v0", "kind": "video", "muted": False, "transitions": [], "clips": clips}]
    parole: list[Mapping[str, Any]] = []
    if (document.get("subtitles") or {}).get("burn_in", True):
        langue = (document.get("subtitles") or {}).get("primary")
        for piste in pistes.get("subtitle", []):
            if langue and piste.get("language") not in (None, langue):
                continue
            parole += piste.get("cues") or []
    textes = []
    for cue in _avec_la_voix(parole, document):
        textes += _sous_titre(cue, largeur, hauteur, len(textes))
    if textes:
        pistes_rendu.append({"id": "captions", "kind": "video", "muted": False, "transitions": [], "clips": textes})

    cible = melange.get("loudness_lufs")
    if cible is not None and not _entre(cible, -30, -9):
        raise InvalidRequest("loudness_lufs entre -30 et -9 attendu")
    return {"width": largeur, "height": hauteur, "fps": document["timebase"]["fps"], "fit": fit,
            "loudness": {"targetLufs": -14 if cible is None else cible}, "tracks": pistes_rendu}


def _avec_la_voix(parole: list[Mapping[str, Any]], document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Les sous-titres de la parole, et ceux de la voix off s'ils sont demandés.

    Tant que ceux de la voix sont à l'écran (du premier au dernier), la parole n'est pas sous-titrée :
    deux textes ne se superposent pas. Ceux de la voix sont gravés même si ``burn_in`` est faux.
    """
    voix = document.get("voix_off") or {}
    decalage, fin = voix.get("debut_ms", 0), document["duration_ms"]
    dits = [{"index": f"voix {n}", "in_ms": decalage + c["in_ms"], "out_ms": min(decalage + c["out_ms"], fin),
             "text": c["text"]} for n, c in enumerate(voix.get("sous_titres") or [], 1)
            if decalage + c["in_ms"] < fin]
    if not dits:
        return parole
    pris, rendu = (dits[0]["in_ms"], dits[-1]["out_ms"]), []
    for cue in parole:
        for debut, sortie in ((cue["in_ms"], min(cue["out_ms"], pris[0])),
                              (max(cue["in_ms"], pris[1]), cue["out_ms"])):
            if sortie - debut >= 100:  # un reste plus bref ne se lit pas
                rendu.append({**cue, "in_ms": debut, "out_ms": sortie})
    return sorted([*rendu, *dits], key=lambda c: c["in_ms"])


def _entre(valeur: Any, bas: float, haut: float) -> bool:
    return (isinstance(valeur, (int, float)) and not isinstance(valeur, bool)
            and math.isfinite(valeur) and bas <= valeur <= haut)


def _effets(reglage: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not _entre(reglage.get("gain_db", 0.0), GAIN_MIN_DB, GAIN_MAX_DB):
        raise InvalidRequest(f"gain_db entre {GAIN_MIN_DB} et {GAIN_MAX_DB} attendu")
    effets: list[dict[str, Any]] = []
    gain = 0.0 if reglage.get("muted") else 10 ** (reglage.get("gain_db", 0.0) / 20)
    while gain > 2:  # un effet MakeMyClip est borné à x2 (+6 dB) : on les empile
        effets.append({"type": "volume", "gain": 2})
        gain /= 2
    if abs(gain - 1) > 1e-9:
        effets.append({"type": "volume", "gain": round(gain, 6)})
    for champ, nom in (("fade_in_ms", "fadeIn"), ("fade_out_ms", "fadeOut")):
        if reglage.get(champ):
            effets.append({"type": nom, "durationSec": reglage[champ] / 1000})
    return effets


def _largeur_em(texte: str) -> float:
    """Largeur estimée en cadratins (Arial gras), volontairement un peu large."""
    return sum(0.3 if c in " .,;:!|'’iIjl" else 0.95 if c in "mwMW@%—" else 0.75 if c.isupper() else 0.62
               for c in texte)


def _morceaux(mots: list[str], maximum_em: float) -> Iterator[str]:
    """Un mot plus large qu'une ligne est réparti sur plusieurs."""
    for mot in mots:
        while len(mot) > 1 and _largeur_em(mot) > maximum_em:
            n = len(mot) - 1
            while n > 1 and _largeur_em(mot[:n]) > maximum_em:
                n -= 1
            yield mot[:n]
            mot = mot[n:]
        yield mot


def _lignes(texte: str, maximum_em: float) -> list[str]:
    lignes: list[str] = []
    for mot in _morceaux(texte.split(), maximum_em):
        if lignes and _largeur_em(f"{lignes[-1]} {mot}") <= maximum_em:
            lignes[-1] += f" {mot}"
        else:
            lignes.append(mot)
    return lignes


def _sous_titre(cue: Mapping[str, Any], largeur: int, hauteur: int, deja: int) -> list[dict[str, Any]]:
    """Un clip texte par ligne (chacune centrée), aux temps exacts du sous-titre."""
    corps, marge, base = _SOUS_TITRES_VERTICAL if hauteur > largeur else _SOUS_TITRES_HORIZONTAL
    taille = plancher = round(hauteur * corps)
    plancher = round(plancher * 0.6)
    utile = largeur * (1 - 2 * marge)
    texte = cue["text"]
    if caractere_refuse(texte):
        raise InvalidRequest(f"sous-titre {cue['index']} : caractère de contrôle ou marque de direction refusé")
    while True:  # un sous-titre long rapetisse, puis prend plus de lignes
        lignes = _lignes(texte, utile / taille)
        if len(lignes) <= _LIGNES_MAX or taille <= plancher:
            break
        taille = max(plancher, taille - 2)
    if len(lignes) * taille * 1.45 > hauteur * base:
        raise InvalidRequest(f"sous-titre {cue['index']} trop long pour tenir à l'écran")
    return [{
        "kind": "text", "id": f"clip_t{deja + n:07x}", "startSec": cue["in_ms"] / 1000,
        "durationSec": (cue["out_ms"] - cue["in_ms"]) / 1000, "effects": [], "text": ligne,
        "style": {"fontSize": taille, "color": "white", "background": "black@0.6", "padding": round(taille * 0.18),
                  "anchor": "bottom-center", **_POLICE,
                  "baselineY": round(hauteur * base - (len(lignes) - 1 - n) * taille * 1.45)},
    } for n, ligne in enumerate(lignes)]


def _verifier_medias(document: Mapping[str, Any], medias: Mapping[str, Path],
                     composition: Mapping[str, Any]) -> dict[str, Path]:
    """Chaque source utilisée a un fichier dont l'empreinte est celle du document."""
    empreintes = {s["id"]: s["sha256"] for s in document["sources"]}
    fichiers: dict[str, Path] = {}
    for source in dict.fromkeys(c["source_id"] for c in composition["tracks"][0]["clips"]):
        chemin = Path(medias[source]).resolve() if source in medias else None
        if chemin is None or not chemin.is_file():
            raise InvalidRequest(f"aucun fichier pour la source {source}")
        with chemin.open("rb") as flux:
            if hashlib.file_digest(flux, "sha256").hexdigest() != empreintes[source]:
                raise InvalidRequest(f"source {source} : le fichier {chemin.name} ne correspond pas à l'empreinte")
        fichiers[source] = chemin
    return fichiers
