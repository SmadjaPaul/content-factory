"""Adaptateur HyperFrames : du document de montage à la composition HTML/CSS/JS.

HyperFrames (`heygen-com/hyperframes`) rend une **composition HTML/CSS/JS**
en MP4, de façon déterministe, avec son CLI (`preview`, `check`, `snapshot`,
`render`). Ce module joue le rôle d'adaptateur du contrat `edit-document/v1` :

* chaque piste du document devient des éléments DOM pilotés par une timeline
  déterministe (le temps d'une image est ``floor(temps × fps)``) ;
* les positions normalisées (0..1) deviennent des pourcentages CSS ;
* les sous-titres, lower thirds, titres et overlays du contrat (texte, logo,
  forme, image) deviennent des éléments HTML ; le document est validé contre
  le schéma avant toute insertion (les graphiques attendent une évolution du
  contrat, PRD-208) ;
* les transitions déclarées deviennent des classes CSS et des clefs de
  timeline.

**Déterminisme** : la composition ne dépend que du document, du house style et
des URL de média fournies. Deux exécutions donnent le même HTML, le même JS et
donc la même empreinte : c'est la condition d'un rendu reproductible.

**Périmètre** : le moteur open source et son CLI seulement. Les fonctionnalités
Studio/cloud (avatar, avatarslip, Hyperframes Cloud, quotas HeyGen) ne sont pas
utilisées : le POC n'a pas droit à un quota cloud pour le rendu. Voir
``docs/moteur-rendu.md``.
"""

from __future__ import annotations

import html
import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from .canonical import digest
from .edit import validate_edit_document
from .errors import InvalidRequest
from .house_style import DEFAULT_TOKENS, HouseStyle, validate_tokens
from .schema import load_schema, validate_instance

#: Ratios sociaux gérés par le POC (large et vertical).
RATIOS: dict[str, tuple[int, int]] = {"16:9": (1920, 1080), "9:16": (1080, 1920)}

#: Identifiant de la composition racine lue par HyperFrames.
COMPOSITION_ID = "main"

#: Types d'overlays du contrat `edit-document/v1` traduits en classes CSS.
#: Le contrat n'autorise que ces cinq types ; les graphiques demanderont une
#: évolution du contrat (PRD-208).
OVERLAY_CLASSES: dict[str, str] = {
    "text": "overlay-text",
    "lower_third": "overlay-lower-third",
    "logo": "overlay-logo",
    "shape": "overlay-shape",
    "image": "overlay-image",
}

#: Schémas d'URL de média acceptés (jamais `javascript:`, `file:`, `data:`).
MEDIA_URL_SCHEMES = ("https", "http")

#: Transitions du contrat traduites en classes CSS.
TRANSITION_CLASSES: dict[str, str] = {
    "cut": "transition-cut",
    "dissolve": "transition-dissolve",
    "fade": "transition-fade",
    "wipe": "transition-wipe",
    "dip_to_black": "transition-dip-to-black",
    "zoom": "transition-zoom",
}


@dataclass(frozen=True)
class Composition:
    """Une composition prête à être rendue : HTML, CSS, JS et configuration CLI."""

    html: str
    css: str
    js: str
    config: Mapping[str, Any]
    ratio: str
    style_version: int
    digest: str

    def to_dict(self) -> dict[str, Any]:
        """Forme sérialisable de la composition."""
        return {"html": self.html, "css": self.css, "js": self.js,
                "config": dict(self.config), "ratio": self.ratio,
                "style_version": self.style_version, "digest": self.digest}


@dataclass(frozen=True)
class Scene:
    """Une composition pour un ratio donné."""

    ratio: str
    composition: Composition
    digest: str

    @property
    def html(self) -> str:
        return self.composition.html

    @property
    def css(self) -> str:
        return self.composition.css

    @property
    def js(self) -> str:
        return self.composition.js

    @property
    def config(self) -> Mapping[str, Any]:
        return self.composition.config


# --- Helpers ----------------------------------------------------------------


def _int(value: Any, champ: str, default: int = 0) -> int:
    """Entier typé pour le JS et les attributs ; refuse tout le reste."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequest(f"{champ} : entier attendu")
    return value


def _number(value: Any, champ: str, default: float = 0.0) -> float:
    """Nombre fini typé (refuse booléens, chaînes, NaN et infinis)."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidRequest(f"{champ} : nombre fini attendu")
    return float(value)


def _percent(value: Any, fallback: float = 0.0) -> str:
    """Convertit une position normalisée (0..1) en pourcentage CSS."""
    try:
        nombre = float(value)
    except (TypeError, ValueError):
        nombre = fallback
    if not math.isfinite(nombre):
        nombre = fallback
    nombre = min(max(nombre, 0.0), 1.0)
    return f"{round(nombre * 100, 3):g}%"


def overlay_position_css(element: Mapping[str, Any]) -> str:
    """Position normalisée d'un overlay → déclarations CSS (`left`, `top`)."""
    position = element.get("position") or {}
    return f"left: {_percent(position.get('x'))}; top: {_percent(position.get('y'))}"


def overlay_kind_class(kind: Any) -> str:
    """Type d'overlay du contrat → classe CSS dédiée."""
    return OVERLAY_CLASSES.get(str(kind or ""), "overlay-generic")


def _escape(text: Any) -> str:
    """Échappe le texte inséré dans le HTML (une composition n'exécute rien)."""
    return html.escape(str(text if text is not None else ""), quote=True)


def _clip_length(clip: Mapping[str, Any]) -> int:
    """Durée du clip sur la timeline (prise en compte de la vitesse)."""
    ratio = _number(clip.get("speed"), "clip.speed", 1.0) or 1.0
    duree = _int(clip.get("out_ms"), "clip.out_ms") - _int(clip.get("in_ms"), "clip.in_ms")
    return int(round(duree / max(ratio, 1e-6)))


def _clip_starts(document: Mapping[str, Any]) -> dict[str, int]:
    """Position de chaque clip sur la timeline (``start_ms``, 0 par défaut)."""
    departs: dict[str, int] = {}
    for track in document.get("tracks") or []:
        for clip in track.get("clips") or []:
            departs[str(clip.get("id"))] = _int(clip.get("start_ms"), "clip.start_ms")
    return departs


def _transition_between(transition: Mapping[str, Any], starts: Mapping[str, int]) -> Mapping[str, Any]:
    """Normalise une transition déclarée.

    Le contrat ne porte pas de ``start_ms`` pour une transition : elle est
    centrée sur le début du clip d'arrivée (``to_clip``).
    """
    duree = _int(transition.get("duration_ms"), "transition.duration_ms")
    arrivee = starts.get(str(transition.get("to_clip")))
    if arrivee is None:
        raise InvalidRequest(f"transition {transition.get('id')!r} : clip d'arrivée inconnu")
    depart = max(arrivee - duree // 2, 0)
    return {"id": transition.get("id"), "type": transition.get("type"),
            "from_clip": transition.get("from_clip"), "to_clip": transition.get("to_clip"),
            "start_ms": depart, "end_ms": depart + duree, "duration_ms": duree}


# --- Construction ------------------------------------------------------------


def _resolve_ratio(document: Mapping[str, Any], ratio: Optional[str]) -> tuple[str, int, int]:
    """Détermine le nom et la résolution du ratio demandé."""
    nom = ratio or (document.get("ratio") or {}).get("name")
    if nom not in RATIOS:
        raise InvalidRequest(f"ratio {nom!r} hors contrat (attendus : {sorted(RATIOS)})")
    largeur, hauteur = RATIOS[nom]
    return nom, largeur, hauteur


def _used_source_ids(document: Mapping[str, Any]) -> list[str]:
    """Sources réellement utilisées par le document (clips actifs et fond musical)."""
    utilisees: list[str] = []
    for track in document.get("tracks") or []:
        for clip in track.get("clips") or []:
            if clip.get("enabled") is False:
                continue
            identifiant = str(clip.get("source_id"))
            if identifiant not in utilisees:
                utilisees.append(identifiant)
    bed = (document.get("audio") or {}).get("music_bed") or {}
    if bed.get("source_id") and str(bed["source_id"]) not in utilisees:
        utilisees.append(str(bed["source_id"]))
    return utilisees


def _media_urls(document: Mapping[str, Any], media_urls: Mapping[str, str]) -> dict[str, str]:
    """Résout les URL des sources utilisées ; une source sans URL est un refus.

    Le document ne contient que des références : l'URL signée est fournie par
    l'appelant au moment du rendu.
    """
    resolues: dict[str, str] = {}
    manquantes: list[str] = []
    for identifiant in _used_source_ids(document):
        url = media_urls.get(identifiant)
        if url:
            schema = urlsplit(str(url)).scheme.lower()
            if schema not in MEDIA_URL_SCHEMES:
                raise InvalidRequest(f"source {identifiant} : schéma d'URL {schema!r} refusé")
            resolues[identifiant] = str(url)
        else:
            manquantes.append(identifiant)
    if manquantes:
        raise InvalidRequest(f"sources sans URL de média : {', '.join(manquantes)}")
    return resolues


def _secondes(ms: float) -> str:
    """Durée en secondes, unité des attributs de temps d'HyperFrames."""
    return f"{ms / 1000:.6f}".rstrip("0").rstrip(".")


def _engine_media(start_ms: int, in_ms: int, duree_ms: int, *, speed: float = 1.0,
                  gain_db: Optional[float] = None, fade_in_ms: int = 0, fade_out_ms: int = 0) -> str:
    """Attributs lus par HyperFrames : c'est lui qui cale et mixe les médias.

    Sans ``data-start``, le moteur ne pilote pas le média. ``data-volume``
    est un gain linéaire, plafonné par le moteur à +12 dB.
    """
    attributs = (f" data-start=\"{_secondes(start_ms)}\" data-duration=\"{_secondes(duree_ms)}\""
                 f" data-media-start=\"{_secondes(in_ms)}\"")
    if speed != 1.0:
        attributs += f" data-playback-rate=\"{speed}\""
    if gain_db is not None:
        attributs += f" data-volume=\"{round(min(3.98, 10 ** (gain_db / 20)), 6)}\""
    if fade_in_ms:
        attributs += f" data-fade-in=\"{_secondes(fade_in_ms)}\""
    if fade_out_ms:
        attributs += f" data-fade-out=\"{_secondes(fade_out_ms)}\""
    return attributs


def _build_video_elements(document: Mapping[str, Any], urls: Mapping[str, str]) -> list[str]:
    """Éléments `<video>` de la piste vidéo (un par clip)."""
    elements: list[str] = []
    for track in document.get("tracks") or []:
        if track.get("kind") != "video":
            continue
        for clip in track.get("clips") or []:
            if clip.get("enabled") is False:
                continue
            source_id = str(clip.get("source_id"))
            url = urls.get(source_id)
            if not url:
                raise InvalidRequest(f"source {source_id!r} : URL de média absente pour le rendu")
            vitesse = _number(clip.get("speed"), "clip.speed", 1.0) or 1.0
            moteur = _engine_media(_int(clip.get("start_ms"), "clip.start_ms"),
                                   _int(clip.get("in_ms"), "clip.in_ms"), _clip_length(clip), speed=vitesse)
            elements.append(
                "      <video id=\"video-{clip}\" class=\"clip\" data-clip-id=\"{clip}\" data-source-id=\"{source}\""
                " data-start-ms=\"{start}\" data-in-ms=\"{in_ms}\" data-out-ms=\"{out_ms}\""
                " data-duration-ms=\"{duration}\" data-speed=\"{speed}\"{moteur}"
                " src=\"{url}\" muted playsinline preload=\"auto\"></video>".format(
                    clip=_escape(clip.get("id")), source=_escape(source_id),
                    start=_int(clip.get("start_ms"), "clip.start_ms"),
                    in_ms=_int(clip.get("in_ms"), "clip.in_ms"),
                    out_ms=_int(clip.get("out_ms"), "clip.out_ms"), duration=_clip_length(clip),
                    speed=vitesse, moteur=moteur, url=_escape(url)))
    return elements


def _build_audio_elements(document: Mapping[str, Any], urls: Mapping[str, str]) -> list[str]:
    """Éléments `<audio>` de la piste audio, avec le gain du mixage."""
    mixage = document.get("audio") or {}
    gains = {entree.get("clip_id"): entree for entree in mixage.get("mix") or []}
    elements: list[str] = []
    for track in document.get("tracks") or []:
        if track.get("kind") != "audio":
            continue
        for clip in track.get("clips") or []:
            if clip.get("enabled") is False:
                continue
            source_id = str(clip.get("source_id"))
            url = urls.get(source_id)
            if not url:
                raise InvalidRequest(f"source {source_id!r} : URL de média absente pour le rendu")
            entree = gains.get(clip.get("id")) or {}
            gain_db = _number(entree.get("gain_db"), "mix.gain_db")
            entree_ms, sortie_ms = _int(clip.get("in_ms"), "clip.in_ms"), _int(clip.get("out_ms"), "clip.out_ms")
            fondus = (_int(entree.get("fade_in_ms"), "mix.fade_in_ms"),
                      _int(entree.get("fade_out_ms"), "mix.fade_out_ms"))
            vitesse = _number(clip.get("speed"), "clip.speed", 1.0) or 1.0
            moteur = _engine_media(_int(clip.get("start_ms"), "clip.start_ms"), entree_ms, _clip_length(clip),
                                   speed=vitesse, gain_db=gain_db, fade_in_ms=fondus[0], fade_out_ms=fondus[1])
            elements.append(
                "      <audio id=\"audio-{clip}\" class=\"mix\" data-clip-id=\"{clip}\" data-source-id=\"{source}\""
                " data-start-ms=\"{start}\" data-in-ms=\"{in_ms}\" data-out-ms=\"{out_ms}\""
                " data-gain-db=\"{gain}\" data-fade-in-ms=\"{fade_in}\" data-fade-out-ms=\"{fade_out}\"{moteur}"
                " src=\"{url}\" preload=\"auto\"></audio>".format(
                    clip=_escape(clip.get("id")), source=_escape(source_id),
                    start=_int(clip.get("start_ms"), "clip.start_ms"),
                    in_ms=entree_ms, out_ms=sortie_ms, gain=gain_db,
                    fade_in=fondus[0], fade_out=fondus[1], moteur=moteur, url=_escape(url)))
    bed = mixage.get("music_bed") or {}
    if bed.get("source_id"):
        bed_url = urls.get(str(bed["source_id"]))
        if bed_url:
            fin = _int(document.get("duration_ms"), "duration_ms")
            gain_bed = _number(bed.get("gain_db"), "music_bed.gain_db")
            elements.append(
                "      <audio id=\"music-bed\" class=\"music-bed\" data-source-id=\"{source}\""
                " data-start-ms=\"0\" data-in-ms=\"0\" data-out-ms=\"{fin}\""
                " data-gain-db=\"{gain}\" data-ducking=\"{ducking}\"{moteur}"
                " src=\"{url}\" preload=\"auto\"></audio>".format(
                    source=_escape(bed["source_id"]),
                    fin=fin, gain=gain_bed, moteur=_engine_media(0, 0, fin, gain_db=gain_bed),
                    ducking="true" if bed.get("ducking") else "false", url=_escape(bed_url)))
    return elements


def _build_subtitle_elements(document: Mapping[str, Any]) -> list[str]:
    """Éléments de sous-titre graphique (gravés) : un par cue."""
    elements: list[str] = []
    for track in document.get("tracks") or []:
        if track.get("kind") != "subtitle":
            continue
        for cue in track.get("cues") or []:
            elements.append(
                "      <div class=\"subtitle\" data-cue-index=\"{index}\""
                " data-start-ms=\"{start}\" data-out-ms=\"{end}\" lang=\"{lang}\">{texte}</div>".format(
                    index=_int(cue.get("index"), "cue.index"), start=_int(cue.get("in_ms"), "cue.in_ms"),
                    end=_int(cue.get("out_ms"), "cue.out_ms"), lang=_escape(track.get("language") or "fr-FR"),
                    texte=_escape(cue.get("text"))))
    return elements


def _build_overlay_elements(document: Mapping[str, Any]) -> list[str]:
    """Éléments d'overlay du contrat : texte, lower third, logo, forme, image."""
    duree = _int(document.get("duration_ms"), "duration_ms")
    elements: list[str] = []
    for track in document.get("tracks") or []:
        if track.get("kind") != "overlay":
            continue
        for element in track.get("elements") or []:
            kind = str(element.get("kind") or "")
            classe = OVERLAY_CLASSES.get(kind, "overlay-generic")
            position = overlay_position_css(element)
            attributs = (
                f"data-overlay-id=\"{_escape(element.get('id'))}\""
                f" data-overlay-kind=\"{_escape(kind)}\""
                f" data-start-ms=\"{_int(element.get('start_ms'), 'overlay.start_ms')}\""
                f" data-out-ms=\"{_int(element.get('end_ms'), 'overlay.end_ms', duree)}\""
                f" style=\"{_escape(position)}\"")
            contenu = element.get("text") or ""
            elements.append(
                f"      <div class=\"{classe}\" {attributs}>{_escape(contenu)}</div>")
    return elements


def _build_title_element(document: Mapping[str, Any]) -> list[str]:
    """Titre de la production : overlay de tête, présent sur tout le document."""
    titre = document.get("title")
    if not titre:
        return []
    return [f"      <div class=\"overlay-title overlay-document-title\">{_escape(titre)}</div>"]


def _build_transition_elements(document: Mapping[str, Any]) -> list[str]:
    """Marqueurs de transition : la classe CSS porte le type de transition."""
    departs = _clip_starts(document)
    elements: list[str] = []
    for transition in document.get("transitions") or []:
        normalise = _transition_between(transition, departs)
        classe = TRANSITION_CLASSES.get(str(normalise.get("type")), "transition-cut")
        elements.append(
            "      <div class=\"transition-marker {classe}\" data-transition-id=\"{id}\""
            " data-transition=\"{type}\" data-from-clip=\"{avant}\" data-to-clip=\"{apres}\""
            " data-start-ms=\"{depart}\" data-out-ms=\"{fin}\" data-duration-ms=\"{duree}\"></div>".format(
                classe=classe, id=_escape(normalise.get("id")), type=_escape(normalise.get("type")),
                avant=_escape(normalise.get("from_clip")), apres=_escape(normalise.get("to_clip")),
                depart=normalise["start_ms"], fin=normalise["end_ms"], duree=normalise["duration_ms"]))
    return elements


def _build_css(tokens: Mapping[str, Any], largeur: int, hauteur: int) -> str:
    """Feuille de style de la composition (déterministe, sans ressource externe).

    Les jetons sont revalidés ici (liste blanche) : aucune valeur ne peut
    sortir de sa déclaration CSS ni fermer la balise ``<style>``.
    """
    tokens = {**DEFAULT_TOKENS, **validate_tokens(tokens)}
    marge = round(float(tokens["safe_margin"]) * 100, 3)
    return f"""/* Composition Content Factory — house style */
:root {{
  --accent: {tokens.get("accent", "#1f6feb")};
  --background: {tokens.get("background", "#0b0f19")};
  --foreground: {tokens.get("foreground", "#f7f9fc")};
  --muted: {tokens.get("muted", "#9aa7b8")};
  --safe-margin: {marge}%;
  --title-size: {int(tokens.get("title_size", 56))}px;
  --subtitle-size: {int(tokens.get("subtitle_size", 34))}px;
  --lower-third-size: {int(tokens.get("lower_third_size", 30))}px;
}}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; background: var(--background); }}
body {{
  width: {largeur}px;
  height: {hauteur}px;
  overflow: hidden;
  color: var(--foreground);
  font-family: {tokens.get("font_family", "sans-serif")};
}}
#stage {{ position: relative; width: {largeur}px; height: {hauteur}px; background: var(--background); }}
#stage video {{
  position: absolute; inset: 0; width: 100%; height: 100%;
  object-fit: cover; opacity: 0; visibility: hidden;
}}
#stage video.is-active {{ opacity: 1; visibility: visible; }}
.subtitle {{
  position: absolute; left: var(--safe-margin); right: var(--safe-margin);
  bottom: calc(var(--safe-margin) + 6%); text-align: center;
  font-size: var(--subtitle-size); font-weight: 600; line-height: 1.25;
  text-shadow: 0 2px 8px rgba(0, 0, 0, 0.75);
}}
.overlay-title {{
  position: absolute; left: var(--safe-margin); top: var(--safe-margin);
  font-size: var(--title-size); font-weight: 800; letter-spacing: -0.01em;
  max-width: 84%; text-shadow: 0 2px 10px rgba(0, 0, 0, 0.7);
}}
.overlay-document-title {{ top: calc(var(--safe-margin) + 1%); }}
.overlay-lower-third {{
  max-width: 86%; padding: 12px 22px; border-radius: 12px;
  background: rgba(11, 15, 25, 0.82); border-left: 6px solid var(--accent);
  font-size: var(--lower-third-size); font-weight: 600;
}}
.overlay-text {{ font-size: var(--lower-third-size); font-weight: 600; }}
/* Éléments posés en pourcentage : positionnés et centrés sur leur ancrage. */
.overlay-text, .overlay-lower-third, .overlay-logo, .overlay-shape, .overlay-image,
.overlay-generic {{ position: absolute; transform: translate(-50%, -50%); }}
/* Éléments visibles seulement pendant leur plage de temps. */
.subtitle, .overlay-text, .overlay-lower-third, .overlay-logo, .overlay-shape,
.overlay-image, .overlay-generic {{ display: none; }}
.subtitle.is-active, .overlay-text.is-active, .overlay-lower-third.is-active,
.overlay-logo.is-active, .overlay-shape.is-active, .overlay-image.is-active,
.overlay-generic.is-active {{ display: block; }}
.transition-marker {{ display: none; }}
.transition-dissolve {{ transition: opacity 400ms ease; }}
.transition-fade {{ transition: opacity 400ms ease; }}
.transition-wipe {{ transition: clip-path 400ms ease; }}
.transition-zoom {{ transition: transform 400ms ease; }}
.transition-dip-to-black {{ transition: opacity 400ms ease; }}
"""


def _build_js(document: Mapping[str, Any], fps: float) -> str:
    """Pilotage déterministe de la composition (timeline en millisecondes).

    Le moteur HyperFrames capture les images de cette page : le script se
    contente donc d'un état synchronisé sur l'image courante
    (``floor(temps × fps)``), sans animation non déterministe.
    """
    duree = _int(document.get("duration_ms"), "duration_ms")
    fps = _number(fps, "timebase.fps", 30.0)
    types = sorted({str((transition or {}).get("type") or "cut")
                    for transition in document.get("transitions") or []})
    # Aucune séquence « </ » ne doit pouvoir fermer la balise <script>.
    types_js = json.dumps(types, ensure_ascii=False).replace("</", "<\\/")
    return f"""/* Pilotage de la composition — Content Factory */
(function () {{
  "use strict";
  var FPS = {fps};
  var DURATION_MS = {duree};
  var stage = document.getElementById("stage");
  var all = function (selector) {{ return Array.prototype.slice.call(stage.querySelectorAll(selector)); }};
  var videos = all("video");
  var audios = all("audio");
  var windows = all("[data-start-ms]");
  // Types de transition du contrat, appliqués par le moteur.
  var TRANSITIONS = {types_js};

  function frameAt(timeMs) {{
    return Math.floor((timeMs / 1000) * FPS);
  }}

  function syncMedia(el, timeMs, speed) {{
    // Positionne le média sur la timeline ; l'écart toléré évite les
    // recalculs d'une image à l'autre.
    var start = Number(el.dataset.startMs);
    var inMs = Number(el.dataset.inMs);
    var local = (timeMs - start) * speed + inMs;
    if (Math.abs(el.currentTime * 1000 - local) > 40) {{ el.currentTime = local / 1000; }}
  }}

  function seek(timeMs) {{
    videos.forEach(function (video) {{
      var speed = Number(video.dataset.speed) || 1;
      var visible = timeMs >= Number(video.dataset.startMs) &&
                    timeMs < Number(video.dataset.startMs) + Number(video.dataset.durationMs);
      if (visible) {{
        syncMedia(video, timeMs, speed);
        video.classList.add("is-active");
        video.playbackRate = speed;
      }} else {{
        video.classList.remove("is-active");
        video.pause();
      }}
    }});
    audios.forEach(function (audio) {{
      var visible = timeMs >= Number(audio.dataset.startMs) &&
                    timeMs < Number(audio.dataset.startMs) +
                            (Number(audio.dataset.outMs) - Number(audio.dataset.inMs));
      if (visible) {{
        syncMedia(audio, timeMs, 1);
        // HTMLMediaElement.volume est borné à [0, 1] : un gain positif est
        // plafonné à 0 dB (l'amplification relève du mixage FFmpeg).
        audio.volume = Math.min(1, Math.max(0, Math.pow(10, Number(audio.dataset.gainDb || 0) / 20)));
        audio.classList.add("is-active");
      }} else {{
        audio.classList.remove("is-active");
        audio.pause();
      }}
    }});
    // Sous-titres, overlays et transitions partagent la même fenêtre de temps.
    windows.forEach(function (el) {{
      if (el.tagName === "VIDEO" || el.tagName === "AUDIO") {{ return; }}
      var on = timeMs >= Number(el.dataset.startMs) && timeMs < Number(el.dataset.outMs);
      if (el.classList.contains("transition-marker")) {{
        el.style.display = on ? "block" : "none";
      }} else {{
        el.classList.toggle("is-active", on);
      }}
    }});
  }}

  window.hyperframes = {{
    fps: FPS,
    durationMs: DURATION_MS,
    frames: Math.round((DURATION_MS / 1000) * FPS),
    transitions: TRANSITIONS,
    frameAt: frameAt,
    seek: seek,
    render: function (timeMs) {{ seek(timeMs); }}
  }};
  // Horloge du moteur : ``detail.time`` est en secondes ; HyperFrames attend
  // la fin de cet appel avant de capturer l'image.
  window.addEventListener("hf-seek", function (event) {{ seek(event.detail.time * 1000); }});
  seek(0);
}})();
"""



def _config(document: Mapping[str, Any], ratio: str, largeur: int, hauteur: int) -> dict[str, Any]:
    """Configuration CLI du moteur (résolution, cadence, durée, conteneur)."""
    output = document.get("output") or {}
    return {
        "ratio": ratio,
        "width": largeur,
        "height": hauteur,
        "fps": _number((document.get("timebase") or {}).get("fps"), "timebase.fps", 30.0),
        "duration_ms": _int(document.get("duration_ms"), "duration_ms"),
        "container": output.get("container", "mp4"),
        "video_codec": output.get("video_codec", "h264"),
        "audio_codec": output.get("audio_codec", "aac"),
        "video_bitrate_kbps": output.get("video_bitrate_kbps"),
        "audio_bitrate_kbps": output.get("audio_bitrate_kbps"),
        "audio_sample_rate": 48_000,
    }


def build_composition(
    document: Mapping[str, Any],
    style: HouseStyle,
    *,
    media_urls: Mapping[str, str],
    ratio: Optional[str] = None,
) -> Composition:
    """Construit la composition HyperFrames correspondant au document de montage.

    ``media_urls`` associe l'identifiant d'une source à l'URL signée de son
    objet dans le stockage : le document ne contient que des références, jamais
    les octets.
    """
    if not isinstance(document, Mapping) or document.get("schema_version") != "edit-document/v1":
        version = document.get("schema_version") if isinstance(document, Mapping) else None
        raise InvalidRequest(f"schema_version {version!r} : "
                             "version de document de montage non prise en charge")
    # Contrat complet (types, énumérations, champs inconnus) avant toute
    # insertion d'une valeur dans le HTML, le CSS ou le JS.
    # Le schéma d'abord : les invariants métier supposent des types conformes.
    anomalies = validate_instance(document, load_schema("edit-document.schema.json"))
    if not anomalies:
        anomalies = validate_edit_document(document)
    if anomalies:
        raise InvalidRequest("document de montage non conforme : " + "; ".join(anomalies[:5]))
    # Rien n'est rendu pendant une pause : mieux vaut refuser que laisser un trou.
    if any(clip.get("pause_avant_ms") for piste in document["tracks"] for clip in piste.get("clips") or []):
        raise InvalidRequest("les pauses (pause_avant_ms) ne sont pas prises en charge par HyperFrames")
    nom, largeur, hauteur = _resolve_ratio(document, ratio)
    urls = _media_urls(document, media_urls)
    tokens = style.resolved_tokens()

    corps: list[str] = []
    corps += _build_video_elements(document, urls)
    corps += _build_audio_elements(document, urls)
    corps += _build_subtitle_elements(document)
    corps += _build_overlay_elements(document)
    corps += _build_title_element(document)
    corps += _build_transition_elements(document)

    fps = _number((document.get("timebase") or {}).get("fps"), "timebase.fps", 30.0)
    css = _build_css(tokens, largeur, hauteur)
    js = _build_js(document, fps)
    config = _config(document, nom, largeur, hauteur)

    document_html = "\n".join([
        "<!doctype html>",
        "<html lang=\"fr\">",
        "<head>",
        "  <meta charset=\"utf-8\">",
        f"  <title>{_escape(document.get('title') or 'Composition')}</title>",
        "  <style>",
        css,
        "  </style>",
        "</head>",
        "<body>",
        f"  <div id=\"stage\" data-composition-id=\"{COMPOSITION_ID}\" data-no-timeline data-start=\"0\""
        f" data-duration=\"{_secondes(config['duration_ms'])}\""
        f" data-width=\"{largeur}\" data-height=\"{hauteur}\">",
        *corps,
        "  </div>",
        "  <script>",
        js,
        "  </script>",
        "</body>",
        "</html>",
    ])

    empreinte = digest({"html": document_html, "css": css, "js": js, "config": config})
    return Composition(html=document_html, css=css, js=js, config=config, ratio=nom,
                       style_version=style.version, digest=empreinte)


def compose_scene(
    document: Mapping[str, Any],
    style: HouseStyle,
    *,
    media_urls: Mapping[str, str],
    ratios: tuple[str, ...] = ("9:16",),
) -> list[Scene]:
    """Construit une composition par ratio (16:9 et 9:16 pour le POC)."""
    scenes: list[Scene] = []
    for ratio in ratios:
        composition = build_composition(document, style, media_urls=media_urls, ratio=ratio)
        scenes.append(Scene(ratio=ratio, composition=composition, digest=composition.digest))
    return scenes
