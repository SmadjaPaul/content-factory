"""Contrat de montage : format intermédiaire versionné, indépendant des moteurs.

Le document d'édition est la source de vérité entre l'agent éditorial et les
moteurs de rendu (MakeMyClip, HyperFrames) : sources (référence d'objet et
empreinte SHA-256, jamais le binaire), pistes (vidéo, audio, sous-titres,
overlays), clips avec timecodes d'entrée/sortie, transitions, mixage audio,
ratio et rendu attendu. :func:`validate_edit_document` garantit : version de
format identifiée, durées alignées sur une image de la timebase, timecodes
``HH:MM:SS:FF`` concordants avec les millisecondes, chevauchements de clips
couverts par une transition déclarée, empreinte stable (reproductibilité).
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from .canonical import digest
from .errors import SchemaValidationError

EDIT_DOCUMENT_SCHEMA_VERSION = "edit-document/v1"

TRACK_KINDS = ("video", "audio", "subtitle", "overlay")
TRANSITION_TYPES = ("cut", "dissolve", "fade", "wipe", "dip_to_black", "zoom")

_TIMECODE_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2}):(\d{2})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def parse_timecode(text: str, fps: int = 30) -> Optional[int]:
    """Convertit ``HH:MM:SS:FF`` en nombre d'images (``None`` si illisible)."""
    match = _TIMECODE_RE.match(text or "")
    if not match:
        return None
    heures, minutes, secondes, images = (int(part) for part in match.groups())
    if minutes > 59 or secondes > 59 or images >= max(fps, 1):
        return None
    return (heures * 3600 + minutes * 60 + secondes) * max(fps, 1) + images


def _frame_aligned(value: Any, fps: float) -> bool:
    """Un nombre de millisecondes est aligné s'il tombe sur une image."""
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return (value * fps) % 1000 == 0


def _pause(clip: Mapping[str, Any]) -> int:
    """Pause avant le clip ; une valeur mal typée est signalée ailleurs et ne compte pas ici."""
    valeur = clip.get("pause_avant_ms", 0)
    return valeur if isinstance(valeur, int) else 0


def _clip_length(clip: Mapping[str, Any]) -> int:
    """Durée du clip sur la timeline (prise en compte de la vitesse)."""
    try:
        ratio = float(clip.get("speed") or 1.0)
    except (TypeError, ValueError):
        ratio = 1.0
    return int(round((clip.get("out_ms", 0) - clip.get("in_ms", 0)) / max(ratio, 1e-6)))


def validate_edit_document(document: Mapping[str, Any]) -> list[str]:
    """Retourne la liste des anomalies du document (vide si valide)."""
    from .schema import load_schema, validate_instance

    erreurs = list(validate_instance(document, load_schema("edit-document.schema.json")))
    erreurs += _validate_invariants(document)
    return erreurs


def assert_valid_edit_document(document: Mapping[str, Any]) -> None:
    """Lève :class:`SchemaValidationError` si le document n'est pas conforme."""
    erreurs = validate_edit_document(document)
    if erreurs:
        raise SchemaValidationError("document de montage non conforme:\n- " + "\n- ".join(erreurs))


# --- Invariants métier -----------------------------------------------------


def _validate_invariants(document: Mapping[str, Any]) -> list[str]:
    erreurs: list[str] = []
    fps = (document.get("timebase") or {}).get("fps")
    if not isinstance(fps, (int, float)) or isinstance(fps, bool) or fps <= 0:
        return ["timebase.fps: nombre d'images par seconde attendu"]

    duration = document.get("duration_ms")
    if not _frame_aligned(duration, fps):
        erreurs.append(f"duration_ms={duration}: non aligné sur une image ({fps} fps)")

    sources = {s.get("id"): s for s in (document.get("sources") or []) if isinstance(s, Mapping)}
    for identifiant, source in sources.items():
        reference = source.get("object_ref") or {}
        if not reference.get("bucket") or not reference.get("key"):
            erreurs.append(f"source {identifiant}: object_ref.bucket et object_ref.key obligatoires")
        sha = source.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.match(sha):
            erreurs.append(f"source {identifiant}: sha256 hexadécimal obligatoire (provenance)")

    empreintes = (document.get("provenance") or {}).get("sources_sha256") or {}
    for identifiant, source in sources.items():
        if empreintes.get(identifiant) not in (None, source.get("sha256")):
            erreurs.append(f"provenance.sources_sha256[{identifiant}]: empreinte différente de la source")

    clips: dict[str, Mapping[str, Any]] = {}
    piste_clips: dict[str, list[Mapping[str, Any]]] = {}
    for track in document.get("tracks") or []:
        identifiant, kind = track.get("id"), track.get("kind")
        if kind not in TRACK_KINDS:
            erreurs.append(f"piste {identifiant}: type {kind!r} hors de {TRACK_KINDS}")
            continue
        if kind == "subtitle":
            erreurs += _validate_cues(track, fps, duration)
        elif kind == "overlay":
            for element in track.get("elements") or []:
                if not element.get("id"):
                    erreurs.append(f"piste {identifiant}: overlay sans identifiant")
                if not element.get("kind"):
                    erreurs.append(f"piste {identifiant}: overlay {element.get('id')} sans type")
        else:
            erreurs += _validate_clips(track, sources, fps, duration, clips)
        piste_clips[identifiant] = list(track.get("clips") or [])

    transitions = document.get("transitions") or []
    paires: dict[tuple[str, str], Mapping[str, Any]] = {}
    for transition in transitions:
        avant, apres = transition.get("from_clip"), transition.get("to_clip")
        if avant not in clips or apres not in clips:
            erreurs.append(f"transition {transition.get('id')}: clip inconnu ({avant} -> {apres})")
            continue
        if transition.get("type") not in TRANSITION_TYPES:
            erreurs.append(f"transition {transition.get('id')}: type {transition.get('type')!r} hors contrat")
        if not _frame_aligned(transition.get("duration_ms"), fps):
            erreurs.append(f"transition {transition.get('id')}: duration_ms non alignée ({fps} fps)")
        paires[(avant, apres)] = transition

    for identifiant, clips_piste in piste_clips.items():
        erreurs += _validate_overlaps(identifiant, clips_piste, paires)

    audio = document.get("audio") or {}
    for entree in audio.get("mix") or []:
        if entree.get("clip_id") not in clips:
            erreurs.append(f"audio.mix: clip inconnu {entree.get('clip_id')!r}")
    bed = audio.get("music_bed")
    if bed and bed.get("source_id") not in sources:
        erreurs.append(f"audio.music_bed: source inconnue {bed.get('source_id')!r}")

    ratio, output = document.get("ratio") or {}, document.get("output") or {}
    resolution = output.get("resolution") or {}
    if (ratio.get("width"), ratio.get("height")) != (resolution.get("width"), resolution.get("height")):
        erreurs.append(f"output.resolution {resolution}: incohérent avec le ratio {ratio.get('name')!r}")
    if output.get("fps") != fps:
        erreurs.append(f"output.fps {output.get('fps')}: incohérent avec timebase.fps {fps}")
    if output.get("duration_ms") != duration:
        erreurs.append("output.duration_ms: incohérent avec duration_ms du document")
    return erreurs


def _validate_clips(
    track: Mapping[str, Any],
    sources: Mapping[str, Mapping[str, Any]],
    fps: float,
    duration: Any,
    clips: dict[str, Mapping[str, Any]],
) -> list[str]:
    erreurs: list[str] = []
    piste = track.get("id")
    for clip in track.get("clips") or []:
        identifiant = clip.get("id")
        clips[identifiant] = clip
        in_ms, out_ms = clip.get("in_ms"), clip.get("out_ms")
        if not isinstance(in_ms, int) or not isinstance(out_ms, int):
            erreurs.append(f"clip {identifiant} (piste {piste}): in_ms et out_ms entiers attendus")
            continue
        prefixe = f"clip {identifiant} (piste {piste}): "
        if out_ms <= in_ms:
            erreurs.append(f"{prefixe}intervalle vide (in_ms={in_ms}, out_ms={out_ms})")
        vitesse = clip.get("speed")
        if vitesse is not None and (not isinstance(vitesse, (int, float)) or isinstance(vitesse, bool) or vitesse <= 0):
            erreurs.append(f"{prefixe}speed doit être un nombre > 0")
        for champ in ("in_ms", "out_ms", "start_ms", "pause_avant_ms"):
            if champ in clip and not _frame_aligned(clip.get(champ), fps):
                erreurs.append(f"{prefixe}{champ}={clip.get(champ)} non aligné ({fps} fps)")
        source = sources.get(clip.get("source_id"))
        if source is None:
            erreurs.append(f"{prefixe}source inconnue {clip.get('source_id')!r}")
        elif isinstance(source.get("duration_ms"), int) and out_ms > source["duration_ms"]:
            erreurs.append(f"{prefixe}out_ms dépasse la durée de la source")
        for champ, millisecondes in (("in_timecode", in_ms), ("out_timecode", out_ms)):
            timecode = clip.get(champ)
            if timecode is None:
                continue
            images = parse_timecode(timecode, int(fps))
            if images is None:
                erreurs.append(f"{prefixe}timecode {champ} illisible")
            elif round(images * 1000 / fps) != millisecondes:
                erreurs.append(f"{prefixe}timecode {champ}={timecode} incohérent avec {millisecondes} ms")
        debut = clip.get("start_ms", 0)
        if isinstance(debut, int) and debut + _clip_length(clip) > (duration or 0):
            erreurs.append(f"{prefixe}déborde la durée du document")
    return erreurs


def _validate_overlaps(
    piste: Any,
    clips: list[Mapping[str, Any]],
    transitions: Mapping[tuple[str, str], Mapping[str, Any]],
) -> list[str]:
    erreurs: list[str] = []
    tries = sorted(clips, key=lambda clip: clip.get("start_ms", 0))
    if tries and _pause(tries[0]) > tries[0].get("start_ms", 0):
        erreurs.append(f"piste {piste}: la pause avant {tries[0].get('id')} commence avant le montage")
    for precedent, suivant in zip(tries, tries[1:]):
        fin = precedent.get("start_ms", 0) + _clip_length(precedent)
        chevauchement = fin - suivant.get("start_ms", 0)
        pause = _pause(suivant)
        if pause and pause > -chevauchement:
            erreurs.append(f"piste {piste}: la pause avant {suivant.get('id')} ({pause} ms) déborde sur {precedent.get('id')}")
        if chevauchement <= 0:
            continue
        transition = transitions.get((precedent.get("id"), suivant.get("id")))
        if transition is None:
            erreurs.append(f"piste {piste}: chevauchement non déclaré entre {precedent.get('id')} et {suivant.get('id')} ({chevauchement} ms)")
        elif transition.get("duration_ms") != chevauchement:
            erreurs.append(f"transition {transition.get('id')}: durée {transition.get('duration_ms')} ms différente du chevauchement réel ({chevauchement} ms)")
    return erreurs


def _validate_cues(track: Mapping[str, Any], fps: float, duration: Any) -> list[str]:
    erreurs: list[str] = []
    piste = track.get("id")
    precedente_fin = 0
    for cue in track.get("cues") or []:
        debut, fin = cue.get("in_ms"), cue.get("out_ms")
        prefixe = f"piste {piste}: cue {cue.get('index')} : "
        if not isinstance(debut, int) or not isinstance(fin, int):
            erreurs.append(f"{prefixe}in_ms et out_ms entiers attendus")
            continue
        if fin <= debut:
            erreurs.append(f"{prefixe}intervalle vide")
        if debut < precedente_fin:
            erreurs.append(f"{prefixe}chevauche le cue précédent")
        if not _frame_aligned(debut, fps) or not _frame_aligned(fin, fps):
            erreurs.append(f"{prefixe}horodatage non aligné ({fps} fps)")
        if isinstance(duration, int) and fin > duration:
            erreurs.append(f"{prefixe}dépasse la durée du document")
        precedente_fin = fin
    return erreurs
