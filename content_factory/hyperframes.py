"""Adaptateur HyperFrames : du document de montage à la composition HTML/CSS/JS.

HyperFrames (`heygen-com/hyperframes`) rend une **composition HTML/CSS/JS**
en MP4, de façon déterministe, avec son CLI (`preview`, `check`, `snapshot`,
`render`). Ce module joue le rôle d'adaptateur du contrat `edit-document/v1` :

* chaque piste du document devient des éléments DOM pilotés par une timeline
  déterministe (le temps d'une image est ``floor(temps × fps)``) ;
* les positions normalisées (0..1) deviennent des pourcentages CSS ;
* les sous-titres, lower thirds, titres, overlays et graphiques deviennent des
  éléments HTML (les graphiques en SVG inline, sans dépendance externe) ;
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
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .canonical import digest
from .errors import InvalidRequest
from .house_style import HouseStyle

#: Ratios sociaux gérés par le POC (large et vertical).
RATIOS: dict[str, tuple[int, int]] = {"16:9": (1920, 1080), "9:16": (1080, 1920)}

#: Types d'overlays traduits en classes CSS dédiées.
OVERLAY_CLASSES: dict[str, str] = {
    "title": "overlay-title",
    "lower_third": "overlay-lower-third",
    "subtitle": "overlay-subtitle",
    "chart": "overlay-chart",
    "logo": "overlay-logo",
}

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


def _ms_to_s(milliseconds: Any) -> float:
    """Convertit des millisecondes en secondes (arrondi à l'image)."""
    try:
        return round(float(milliseconds) / 1000.0, 3)
    except (TypeError, ValueError):
        return 0.0


def _percent(value: Any, fallback: float = 0.0) -> str:
    """Convertit une position normalisée (0..1) en pourcentage CSS."""
    try:
        nombre = float(value)
    except (TypeError, ValueError):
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
    try:
        ratio = float(clip.get("speed") or 1.0)
    except (TypeError, ValueError):
        ratio = 1.0
    return int(round((clip.get("out_ms", 0) - clip.get("in_ms", 0)) / max(ratio, 1e-6)))


def _transition_between(transition: Mapping[str, Any]) -> Mapping[str, Any]:
    """Normalise une transition déclarée (durée par défaut : une image)."""
    return {"id": transition.get("id"), "type": transition.get("type"),
            "from_clip": transition.get("from_clip"), "to_clip": transition.get("to_clip"),
            "start_ms": transition.get("start_ms", 0),
            "duration_ms": transition.get("duration_ms", 0)}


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
            resolues[identifiant] = str(url)
        else:
            manquantes.append(identifiant)
    if manquantes:
        raise InvalidRequest(f"sources sans URL de média : {', '.join(manquantes)}")
    return resolues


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
            elements.append(
                "      <video class=\"clip\" data-clip-id=\"{clip}\" data-source-id=\"{source}\""
                " data-start-ms=\"{start}\" data-in-ms=\"{in_ms}\" data-out-ms=\"{out_ms}\""
                " data-duration-ms=\"{duration}\" data-speed=\"{speed}\""
                " src=\"{url}\" muted playsinline preload=\"auto\"></video>".format(
                    clip=_escape(clip.get("id")), source=_escape(source_id),
                    start=clip.get("start_ms", 0), in_ms=clip.get("in_ms", 0),
                    out_ms=clip.get("out_ms", 0), duration=_clip_length(clip),
                    speed=clip.get("speed") or 1.0, url=_escape(url)))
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
            gain_db = entree.get("gain_db", 0.0)
            elements.append(
                "      <audio class=\"mix\" data-clip-id=\"{clip}\" data-source-id=\"{source}\""
                " data-start-ms=\"{start}\" data-in-ms=\"{in_ms}\" data-out-ms=\"{out_ms}\""
                " data-gain-db=\"{gain}\" data-fade-in-ms=\"{fade_in}\" data-fade-out-ms=\"{fade_out}\""
                " src=\"{url}\" preload=\"auto\"></audio>".format(
                    clip=_escape(clip.get("id")), source=_escape(source_id),
                    start=clip.get("start_ms", 0), in_ms=clip.get("in_ms", 0),
                    out_ms=clip.get("out_ms", 0), gain=gain_db,
                    fade_in=entree.get("fade_in_ms", 0), fade_out=entree.get("fade_out_ms", 0),
                    url=_escape(url)))
    bed = mixage.get("music_bed") or {}
    if bed.get("source_id"):
        bed_url = urls.get(str(bed["source_id"]))
        if bed_url:
            elements.append(
                "      <audio class=\"music-bed\" data-source-id=\"{source}\""
                " data-start-ms=\"0\" data-gain-db=\"{gain}\" data-ducking=\"{ducking}\""
                " src=\"{url}\" preload=\"auto\"></audio>".format(
                    source=_escape(bed["source_id"]), gain=bed.get("gain_db", 0.0),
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
                    index=_escape(cue.get("index")), start=cue.get("in_ms", 0),
                    end=cue.get("out_ms", 0), lang=_escape(track.get("language") or "fr-FR"),
                    texte=_escape(cue.get("text"))))
    return elements


def _chart_svg(element: Mapping[str, Any]) -> str:
    """Graphique en SVG inline : barres ou courbe, sans dépendance externe."""
    donnees = (element.get("data") or {}).get("series") or []
    largeur, hauteur = 480, 270
    identifiant = _escape(element.get("id"))
    if not donnees:
        return ("      <svg class=\"chart-svg\" data-chart-id=\"{id}\" viewBox=\"0 0 {w} {h}\""
                " role=\"img\" aria-label=\"graphique vide\"></svg>").format(
            id=identifiant, w=largeur, h=hauteur)
    valeurs = []
    for point in donnees:
        try:
            valeurs.append(abs(float(point.get("value") or 0.0)))
        except (TypeError, ValueError):
            valeurs.append(0.0)
    maximum = max(valeurs) or 1.0
    style = str(element.get("style") or "bar")
    if style == "line":
        points = []
        pas = largeur / max(len(valeurs) - 1, 1)
        for index, valeur in enumerate(valeurs):
            points.append(f"{round(index * pas, 2)},{round(hauteur - (valeur / maximum) * hauteur, 2)}")
        return ("      <svg class=\"chart-svg\" data-chart-id=\"{id}\" viewBox=\"0 0 {w} {h}\""
                " role=\"img\" aria-label=\"graphique en courbe\">"
                "<polyline class=\"chart-line\" fill=\"none\" points=\"{pts}\" />"
                "</svg>").format(id=identifiant, w=largeur, h=hauteur, pts=" ".join(points))
    largeur_barre = largeur / max(len(valeurs), 1)
    barres = []
    for index, valeur in enumerate(valeurs):
        hauteur_barre = round((valeur / maximum) * hauteur, 2)
        x = round(index * largeur_barre + largeur_barre * 0.15, 2)
        y = round(hauteur - hauteur_barre, 2)
        largeur_reelle = round(largeur_barre * 0.7, 2)
        barres.append(f"<rect class=\"chart-bar\" x=\"{x}\" y=\"{y}\" width=\"{largeur_reelle}\""
                      f" height=\"{hauteur_barre}\" />")
    return ("      <svg class=\"chart-svg\" data-chart-id=\"{id}\" viewBox=\"0 0 {w} {h}\""
            " role=\"img\" aria-label=\"graphique en barres\">{barres}</svg>").format(
        id=identifiant, w=largeur, h=hauteur, barres="".join(barres))


def _build_overlay_elements(document: Mapping[str, Any]) -> list[str]:
    """Éléments d'overlay : titre, lower third, logo, graphique."""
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
                f" data-start-ms=\"{element.get('start_ms', 0)}\""
                f" data-out-ms=\"{element.get('end_ms', 0)}\""
                f" style=\"{_escape(position)}\"")
            if kind == "chart":
                elements.append(f"      <div class=\"{classe}\" {attributs}>")
                elements.append(_chart_svg(element))
                elements.append("      </div>")
                continue
            contenu = element.get("text") or ""
            if kind == "title":
                contenu = contenu or element.get("label") or ""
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
    elements: list[str] = []
    for transition in document.get("transitions") or []:
        normalise = _transition_between(transition)
        classe = TRANSITION_CLASSES.get(str(normalise.get("type")), "transition-cut")
        elements.append(
            "      <div class=\"transition-marker {classe}\" data-transition-id=\"{id}\""
            " data-transition=\"{type}\" data-from-clip=\"{avant}\" data-to-clip=\"{apres}\""
            " data-start-ms=\"{depart}\" data-duration-ms=\"{duree}\"></div>".format(
                classe=classe, id=_escape(normalise.get("id")), type=_escape(normalise.get("type")),
                avant=_escape(normalise.get("from_clip")), apres=_escape(normalise.get("to_clip")),
                depart=normalise.get("start_ms", 0), duree=normalise.get("duration_ms", 0)))
    return elements


def _build_css(tokens: Mapping[str, Any], largeur: int, hauteur: int) -> str:
    """Feuille de style de la composition (déterministe, sans ressource externe)."""
    marge = round(float(tokens.get("safe_margin", 0.06)) * 100, 3)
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
  text-shadow: 0 2px 8px rgba(0, 0, 0, 0.75); display: none;
}}
.subtitle.is-active {{ display: block; }}
.overlay-title {{
  position: absolute; left: var(--safe-margin); top: var(--safe-margin);
  font-size: var(--title-size); font-weight: 800; letter-spacing: -0.01em;
  max-width: 84%; text-shadow: 0 2px 10px rgba(0, 0, 0, 0.7);
}}
.overlay-document-title {{ top: calc(var(--safe-margin) + 1%); }}
.overlay-lower-third {{
  transform: translate(-50%, -50%); display: none; max-width: 86%;
  padding: 12px 22px; border-radius: 12px;
  background: rgba(11, 15, 25, 0.82); border-left: 6px solid var(--accent);
  font-size: var(--lower-third-size); font-weight: 600;
}}
.overlay-lower-third.is-active {{ display: block; }}
.overlay-chart {{ transform: translate(-50%, -50%); display: none; }}
.overlay-chart.is-active {{ display: block; }}
.overlay-logo {{ transform: translate(-50%, -50%); display: none; }}
.overlay-logo.is-active {{ display: block; }}
.chart-svg {{ width: 480px; height: 270px; }}
.chart-bar {{ fill: var(--accent); }}
.chart-line {{ stroke: var(--accent); stroke-width: 4; }}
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
    duree = document.get("duration_ms", 0)
    types = sorted({str((transition or {}).get("type") or "cut")
                    for transition in document.get("transitions") or []})
    return f"""/* Pilotage de la composition — Content Factory */
(function () {{
  "use strict";
  var FPS = {fps};
  var DURATION_MS = {duree};
  var stage = document.getElementById("stage");
  var videos = Array.prototype.slice.call(stage.querySelectorAll("video"));
  var audios = Array.prototype.slice.call(stage.querySelectorAll("audio"));
  var subtitles = Array.prototype.slice.call(stage.querySelectorAll(".subtitle"));
  var overlays = Array.prototype.slice.call(stage.querySelectorAll("[data-overlay-id]"));
  var transitions = Array.prototype.slice.call(stage.querySelectorAll("[data-transition-id]"));

  function frameAt(timeMs) {{
    return Math.floor((timeMs / 1000) * FPS);
  }}

  function active(el, start, end) {{
    return timeMs >= start && timeMs < end;
  }}

  function seek(timeMs) {{
    videos.forEach(function (video) {{
      var start = Number(video.dataset.startMs);
      var inMs = Number(video.dataset.inMs);
      var outMs = Number(video.dataset.outMs);
      var duration = Number(video.dataset.durationMs);
      var speed = Number(video.dataset.speed) || 1;
      var visible = timeMs >= start && timeMs < start + duration;
      if (visible) {{
        var local = (timeMs - start) * speed + inMs;
        if (Math.abs(video.currentTime * 1000 - local) > 20) {{
          video.currentTime = local / 1000;
        }}
        video.classList.add("is-active");
        video.playbackRate = speed;
      }} else {{
        video.classList.remove("is-active");
        video.pause();
      }}
    }});
    audios.forEach(function (audio) {{
      var start = Number(audio.dataset.startMs);
      var inMs = Number(audio.dataset.inMs);
      var duration = Number(audio.dataset.outMs) - inMs;
      if (timeMs >= start && timeMs < start + duration) {{
        var local = timeMs - start + inMs;
        if (Math.abs(audio.currentTime * 1000 - local) > 40) {{
          audio.currentTime = local / 1000;
        }}
        audio.volume = Math.pow(10, Number(audio.dataset.gainDb || 0) / 20);
        audio.classList.add("is-active");
      }} else {{
        audio.classList.remove("is-active");
        audio.pause();
      }}
    }});
    subtitles.forEach(function (subtitle) {{
      var on = timeMs >= Number(subtitle.dataset.startMs) && timeMs < Number(subtitle.dataset.outMs);
      subtitle.classList.toggle("is-active", on);
    }});
    overlays.forEach(function (overlay) {{
      var on = timeMs >= Number(overlay.dataset.startMs) && timeMs < Number(overlay.dataset.outMs);
      overlay.classList.toggle("is-active", on);
    }});
    transitions.forEach(function (marker) {{
      var start = Number(marker.dataset.startMs);
      var duration = Number(marker.dataset.durationMs);
      var on = timeMs >= start && timeMs < start + duration;
      marker.style.display = on ? "block" : "none";
    }});
  }}

  // Types de transition du contrat, appliqués par le moteur.
  var TRANSITIONS = {json.dumps(types, ensure_ascii=False)};

  window.hyperframes = {{
    fps: FPS,
    durationMs: DURATION_MS,
    frames: Math.round((DURATION_MS / 1000) * FPS),
    frameAt: frameAt,
    seek: seek,
    render: function (timeMs) {{ seek(timeMs); }}
  }};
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
        "fps": (document.get("timebase") or {}).get("fps", 30),
        "duration_ms": document.get("duration_ms", 0),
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
    if document.get("schema_version") != "edit-document/v1":
        raise InvalidRequest(f"schema_version {document.get('schema_version')!r} : "
                             "version de document de montage non prise en charge")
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

    fps = (document.get("timebase") or {}).get("fps", 30)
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
        "  <div id=\"stage\">",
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
