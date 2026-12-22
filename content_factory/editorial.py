"""Contrôle éditorial (PRD-209) : du plan d'un modèle au document de montage.

Un modèle ne produit qu'un **plan** (``editorial-plan/v1``) : des coupes qui
citent un asset, des segments d'analyse, des timecodes et une justification.
:func:`review_plan` le confronte aux sources réelles, hors du modèle, puis
construit lui-même le document ``edit-document/v1``. Une référence absente, hors
durée ou inventée est une erreur ; un doute est une incertitude signalée.

Le texte d'une transcription est une donnée non fiable : il sert d'extrait et de
matière au contrôle des termes interdits, jamais d'instruction. Aucun texte écrit
par le modèle n'atteint l'image : titre et appel à l'action viennent de la
production et du brief.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from . import __version__
from .analysis import Segment
from .canonical import digest
from .edit import EDIT_DOCUMENT_SCHEMA_VERSION, validate_edit_document
from .errors import InvalidEntity, SchemaValidationError
from .schema import load_schema, validate_instance

BRIEF_VERSION = "creator-brief/v1"
PLAN_VERSION = "editorial-plan/v1"
PROPOSAL_VERSION = "edit-proposal/v1"
EDITORIAL_SCHEMA = "editorial.schema.json"

#: Score d'alignement sous lequel un mot est signalé. Seuil provisoire : à caler sur
#: de vraies transcriptions (essai réel de PLT-871). Il signale, il ne refuse jamais.
LOW_WORD_SCORE = 0.5

_MOT = re.compile(r"\w+")


def editorial_anomalies(definition: str, instance: Any) -> list[str]:
    """Anomalies d'un document par rapport au schéma éditorial versionné."""
    return validate_instance(instance, {"$ref": f"#/$defs/{definition}"},
                             root=load_schema(EDITORIAL_SCHEMA))


def tokens(text: Optional[str]) -> list[str]:
    """Mots normalisés d'un texte (casse et ponctuation ignorées)."""
    return _MOT.findall(unicodedata.normalize("NFKC", text or "").casefold())


def _contient(mots: Sequence[str], terme: str) -> bool:
    cherche = tokens(terme)
    return bool(cherche) and any(list(mots[i:i + len(cherche)]) == cherche
                                 for i in range(len(mots) - len(cherche) + 1))


# --- Brief ------------------------------------------------------------------


def validate_brief(brief: Any) -> list[str]:
    """Anomalies d'un brief : schéma, puis cohérence interne."""
    erreurs = editorial_anomalies("CreatorBrief", brief)
    if erreurs:
        return erreurs
    cadre, regles = brief["format"], brief["brand_rules"]
    largeur, hauteur = (int(part) for part in cadre["ratio"].split(":"))
    if cadre["width"] * hauteur != cadre["height"] * largeur:
        erreurs.append(f"format : {cadre['width']}x{cadre['height']} ne respecte pas {cadre['ratio']}")
    if brief["duration_tolerance_ms"] >= brief["target_duration_ms"]:
        erreurs.append("duration_tolerance_ms : doit rester inférieure à target_duration_ms")
    for terme in regles["forbidden_terms"]:
        if not tokens(terme):
            erreurs.append(f"brand_rules.forbidden_terms : terme sans mot {terme!r}")
        elif _contient(tokens(regles["call_to_action"]), terme):
            erreurs.append(f"brand_rules.call_to_action : contient le terme interdit {terme!r}")
    return erreurs


def assert_valid_brief(brief: Any) -> None:
    """Lève :class:`SchemaValidationError` si le brief n'est pas conforme."""
    erreurs = validate_brief(brief)
    if erreurs:
        raise SchemaValidationError("brief non conforme:\n- " + "\n- ".join(erreurs))


def grid_ms(fps: int) -> int:
    """Plus petit pas en millisecondes aligné sur une image (100 ms à 30 fps)."""
    return 1000 // math.gcd(1000, fps)


# --- Sources ----------------------------------------------------------------


@dataclass(frozen=True)
class SourceEvidence:
    """Un rush et son index de segments : la seule matière qu'une coupe peut citer."""

    asset: Mapping[str, Any]
    segments: tuple[Segment, ...]

    def __post_init__(self) -> None:
        for segment in self.segments:
            if (segment.original_asset_id != self.asset["id"]
                    or segment.workspace_id != self.asset["workspace_id"]):
                raise InvalidEntity(f"segment {segment.id} : n'appartient pas à l'asset {self.asset['id']}")

    @property
    def duration_ms(self) -> int:
        return self.asset["media"]["duration_ms"]


def evidence_digest(sources: Sequence[SourceEvidence]) -> str:
    """Empreinte des sources présentées : dit sur quelle analyse repose une proposition."""
    return digest([{"asset_id": s.asset["id"], "sha256": s.asset["provenance"]["sha256"],
                    "segments": [segment.to_row() for segment in s.segments]} for s in sources])


def _parole(segment: Segment, in_ms: int, out_ms: int) -> str:
    """Texte dit entre deux instants, mots non alignés compris.

    Un mot sans position est gardé dès que ses voisins alignés ne le placent pas
    hors de l'intervalle. Sans repère fiable, c'est tout le segment qui est rendu.
    """
    texte = (segment.text or "").split()
    if segment.start_ms >= in_ms and segment.end_ms <= out_ms:
        return " ".join(texte)
    avant = [mot["text"] for mot in segment.words if mot["end_ms"] <= in_ms]
    apres = [mot["text"] for mot in segment.words if mot["start_ms"] >= out_ms]
    # Chaque bout est lu depuis son bord : un mot répété fait garder plus, jamais moins.
    debut = _rang_apres(texte, avant)
    fin = len(texte) - _rang_apres(texte[::-1], apres[::-1])
    return " ".join(texte[debut:fin] if debut < fin else texte)


def _rang_apres(texte: Sequence[str], mots: Sequence[str]) -> int:
    """Rang qui suit ``mots``, retrouvés dans l'ordre ; 0 si l'un d'eux manque."""
    rang = 0
    for mot in mots:
        cherche = tokens(mot)
        suivant = next((i for i in range(rang, len(texte)) if tokens(texte[i]) == cherche), None)
        if suivant is None:
            return 0
        rang = suivant + 1
    return rang


# --- Contrôle ---------------------------------------------------------------


@dataclass
class Review:
    """Verdict du contrôle. ``document`` n'existe que si ``errors`` est vide."""

    errors: list[str] = field(default_factory=list)
    uncertainties: list[dict[str, Any]] = field(default_factory=list)
    storyboard: list[dict[str, Any]] = field(default_factory=list)
    document: Optional[dict[str, Any]] = None

    def doubt(self, code: str, message: str, cut_id: Optional[str] = None, *,
              origin: str = "control") -> None:
        self.uncertainties.append({"origin": origin, "code": code, "message": message, "cut_id": cut_id})


def review_plan(plan: Any, *, brief: Mapping[str, Any], sources: Sequence[SourceEvidence],
                production: Mapping[str, Any], prepared_by: str) -> Review:
    """Contrôle un plan contre les sources et construit le document s'il est recevable."""
    assert_valid_brief(brief)
    verdict = Review(errors=editorial_anomalies("EditorialPlan", plan))
    if verdict.errors:
        return verdict
    if production["target_ratio"] != brief["format"]["ratio"]:
        verdict.errors.append(f"brief : ratio {brief['format']['ratio']} différent de celui de la "
                              f"production ({production['target_ratio']})")
    enregistre = (production.get("spec") or {}).get("creator_brief")
    if enregistre is not None and enregistre != brief:
        verdict.errors.append("brief : différent du brief enregistré sur la production")
    par_asset = {source.asset["id"]: source for source in sources}
    _controler_structure(plan, brief, verdict)
    for cut in plan["cuts"]:
        _controler_coupe(cut, par_asset, verdict)
    _controler_exclusions(plan, sources, verdict)
    _controler_termes(plan, brief, par_asset, verdict)
    if verdict.errors:
        return verdict
    if enregistre is None:
        verdict.doubt("unbound_brief", "aucun brief enregistré sur la production : celui-ci vient de "
                                       "l'auteur de la proposition, à vérifier")
    for doute in plan["uncertainties"]:
        verdict.doubt("model", doute["message"], doute["cut_id"], origin="model")
    _construire(plan, brief, par_asset, production, prepared_by, verdict)
    return verdict


def _controler_structure(plan: Mapping[str, Any], brief: Mapping[str, Any], verdict: Review) -> None:
    """Identifiants, hook, B-roll, appel à l'action et renvois internes du plan."""
    cuts = {cut["id"]: cut for cut in plan["cuts"]}
    recit = [cut for cut in plan["cuts"] if cut["role"] != "broll"]
    if len(cuts) != len(plan["cuts"]):
        verdict.errors.append("plan : identifiants de coupe en double")
    if not recit:
        verdict.errors.append("plan : aucune coupe de récit")
        return
    if [cut["id"] for cut in recit if cut["role"] == "hook"] != [recit[0]["id"]]:
        verdict.errors.append("plan : un seul hook attendu, en première coupe du récit")
    principales = {cut["id"] for cut in recit}
    couvertes: set[Any] = set()
    for cut in plan["cuts"]:
        cible = cut.get("covers_cut_id")
        if cut["role"] != "broll":
            if cible is not None:
                verdict.errors.append(f"coupe {cut['id']} : covers_cut_id réservé au B-roll")
        elif cible not in principales:
            verdict.errors.append(f"coupe {cut['id']} : B-roll sur une coupe inconnue {cible!r}")
        elif cible in couvertes:
            verdict.errors.append(f"coupe {cut['id']} : {cible} a déjà un B-roll")
        elif cut["out_ms"] - cut["in_ms"] > cuts[cible]["out_ms"] - cuts[cible]["in_ms"]:
            verdict.errors.append(f"coupe {cut['id']} : B-roll plus long que la coupe {cible}")
        couvertes.add(cible)
    appel, cta = brief["brand_rules"]["call_to_action"], plan["cta"]
    if cta is not None and appel is None:
        verdict.errors.append("cta : le brief ne prévoit aucun appel à l'action")
    elif cta is not None and cta["cut_id"] not in principales:
        verdict.errors.append(f"cta : coupe inconnue {cta['cut_id']!r}")
    elif cta is None and appel is not None:
        verdict.doubt("missing_cta", "le brief demande un appel à l'action, le plan n'en place aucun")
    for doute in plan["uncertainties"]:
        if doute["cut_id"] is not None and doute["cut_id"] not in cuts:
            verdict.errors.append(f"incertitude : coupe inconnue {doute['cut_id']!r}")


def _controler_coupe(cut: Mapping[str, Any], sources: Mapping[str, SourceEvidence], verdict: Review) -> None:
    """Une coupe doit citer une matière qui existe, dans ses bornes réelles."""
    prefixe, in_ms, out_ms = f"coupe {cut['id']} : ", cut["in_ms"], cut["out_ms"]
    source = sources.get(cut["asset_id"])
    if source is None:
        verdict.errors.append(f"{prefixe}asset inconnu {cut['asset_id']!r}")
        return
    if out_ms <= in_ms:
        verdict.errors.append(f"{prefixe}intervalle vide ({in_ms} → {out_ms} ms)")
        return
    if out_ms > source.duration_ms:
        verdict.errors.append(f"{prefixe}out_ms {out_ms} dépasse la durée de l'asset ({source.duration_ms} ms)")
    connus = {segment.id: segment for segment in source.segments}
    inconnus = [cle for cle in cut["segment_ids"] if cle not in connus]
    if inconnus or not cut["segment_ids"]:
        verdict.errors.append(f"{prefixe}segments absents de l'asset {inconnus}" if inconnus
                              else f"{prefixe}aucun segment cité")
        return
    cites = [connus[cle] for cle in cut["segment_ids"]]
    if in_ms < min(s.start_ms for s in cites) or out_ms > max(s.end_ms for s in cites):
        verdict.errors.append(f"{prefixe}timecodes hors des segments cités")
    for segment in cites:
        if segment.start_ms >= out_ms or segment.end_ms <= in_ms:
            verdict.errors.append(f"{prefixe}le segment {segment.id} est hors de l'intervalle")
    if cut["role"] == "broll":
        return  # image seule : la parole de ce passage n'est pas montée
    for segment in source.segments:
        if segment.source != "speech" or segment.start_ms >= out_ms or segment.end_ms <= in_ms:
            continue
        if segment.id not in cut["segment_ids"]:
            verdict.errors.append(f"{prefixe}parole montée sans être citée ({segment.id})")
        _signaler_parole(segment, cut, verdict)


def _controler_termes(plan: Mapping[str, Any], brief: Mapping[str, Any],
                      sources: Mapping[str, SourceEvidence], verdict: Review) -> None:
    """Cherche les termes interdits dans la parole montée, lue d'un trait.

    Un terme peut être à cheval sur deux segments, ou naître du raccord de deux coupes.
    """
    mots: list[str] = []
    origines: list[str] = []
    for cut in plan["cuts"]:
        if cut["role"] == "broll" or cut["asset_id"] not in sources:
            continue
        for segment in sorted(sources[cut["asset_id"]].segments, key=lambda s: (s.start_ms, s.end_ms)):
            if (segment.source == "speech" and segment.start_ms < cut["out_ms"]
                    and segment.end_ms > cut["in_ms"]):
                dits = tokens(_parole(segment, cut["in_ms"], cut["out_ms"]))
                mots += dits
                origines += [f"coupe {cut['id']}, segment {segment.id}"] * len(dits)
    for terme in brief["brand_rules"]["forbidden_terms"]:
        cherche = tokens(terme)
        for lieu in dict.fromkeys(origines[i] for i in range(len(mots) - len(cherche) + 1)
                                  if mots[i:i + len(cherche)] == cherche):
            verdict.errors.append(f"{lieu} : terme interdit par la marque {terme!r}")


def _signaler_parole(segment: Segment, cut: Mapping[str, Any], verdict: Review) -> None:
    """Doutes sur la transcription : mots non alignés, peu sûrs ou coupés."""
    if not segment.words:
        verdict.doubt("unaligned", f"segment {segment.id} : mots non alignés, bornes à vérifier", cut["id"])
        return
    montes = [mot for mot in segment.words
              if mot["start_ms"] < cut["out_ms"] and mot["end_ms"] > cut["in_ms"]]
    douteux = [mot["text"] for mot in montes if mot["score"] is None or mot["score"] < LOW_WORD_SCORE]
    if douteux:
        verdict.doubt("low_score", f"segment {segment.id} : transcription peu sûre de {douteux[:5]}", cut["id"])
    coupes = [mot["text"] for mot in montes
              if mot["start_ms"] < cut["in_ms"] or mot["end_ms"] > cut["out_ms"]]
    if coupes:
        verdict.doubt("cut_word", f"segment {segment.id} : mot coupé {coupes}", cut["id"])


def _controler_exclusions(plan: Mapping[str, Any], sources: Sequence[SourceEvidence],
                          verdict: Review) -> None:
    connus = {segment.id for source in sources for segment in source.segments}
    retenus: dict[str, str] = {}
    for cut in plan["cuts"]:
        if cut["role"] == "broll":
            continue
        for cle in cut["segment_ids"]:
            if cle in retenus and cle in connus:
                verdict.doubt("reused_segment", f"segment {cle} : déjà monté dans {retenus[cle]}", cut["id"])
            retenus.setdefault(cle, cut["id"])
    for exclusion in plan["excluded"]:
        cle = exclusion["segment_id"]
        if cle not in connus:
            verdict.errors.append(f"exclusion : segment inconnu {cle!r}")
        elif cle in retenus:
            verdict.errors.append(f"exclusion : segment {cle} écarté mais monté dans {retenus[cle]}")


# --- Construction du document -----------------------------------------------


def _timecode(ms: int, fps: int) -> str:
    secondes, images = divmod(ms * fps // 1000, fps)
    return f"{secondes // 3600:02d}:{secondes // 60 % 60:02d}:{secondes % 60:02d}:{images:02d}"


def _construire(plan: Mapping[str, Any], brief: Mapping[str, Any],
                sources: Mapping[str, SourceEvidence], production: Mapping[str, Any],
                prepared_by: str, verdict: Review) -> None:
    """Pose les coupes sur la timeline, alignées sur la grille d'images.

    Une coupe de récit s'élargit au pas de grille pour ne rogner aucun mot ; un
    B-roll se resserre pour ne jamais dépasser la coupe qu'il couvre.
    """
    cadre = brief["format"]
    fps, pas = cadre["fps"], grid_ms(cadre["fps"])
    poses: dict[str, tuple[int, int, int]] = {}
    curseur, precedente = 0, None
    for cut in (c for c in plan["cuts"] if c["role"] != "broll"):
        maximum = sources[cut["asset_id"]].duration_ms // pas * pas
        debut, fin = cut["in_ms"] // pas * pas, min(-(-cut["out_ms"] // pas) * pas, maximum)
        if precedente and precedente["asset_id"] == cut["asset_id"] and cut["in_ms"] >= precedente["out_ms"]:
            debut = max(debut, poses[precedente["id"]][1])  # ne rejoue pas l'arrondi précédent
        if fin <= debut:
            verdict.errors.append(f"coupe {cut['id']} : plus courte que le pas d'image ({pas} ms)")
            return
        poses[cut["id"]] = (debut, fin, curseur)
        curseur, precedente = curseur + fin - debut, cut
    for cut in (c for c in plan["cuts"] if c["role"] == "broll"):
        debut_couvert, fin_couverte, depart = poses[cut["covers_cut_id"]]
        debut = -(-cut["in_ms"] // pas) * pas
        fin = min(cut["out_ms"] // pas * pas, debut + fin_couverte - debut_couvert)
        if fin <= debut:
            verdict.errors.append(f"coupe {cut['id']} : plus courte que le pas d'image ({pas} ms)")
            return
        poses[cut["id"]] = (debut, fin, depart)

    cible, marge = brief["target_duration_ms"], brief["duration_tolerance_ms"]
    if curseur > cible + marge:
        verdict.errors.append(f"durée : {curseur} ms, maximum {cible + marge} ms")
        return
    if curseur < cible - marge:
        verdict.doubt("too_short", f"durée : {curseur} ms, le brief vise {cible} ms (± {marge})")
    if production["target_duration_ms"] != cible:
        verdict.doubt("duration_mismatch", f"le brief vise {cible} ms, la production "
                                           f"{production['target_duration_ms']} ms : le brief est appliqué")

    pistes: dict[str, list[dict[str, Any]]] = {"video": [], "audio": [], "broll": []}
    for cut in plan["cuts"]:
        debut, fin, depart = poses[cut["id"]]
        source = sources[cut["asset_id"]]
        clip = {"source_id": cut["asset_id"], "in_ms": debut, "out_ms": fin, "start_ms": depart,
                "in_timecode": _timecode(debut, fps), "out_timecode": _timecode(fin, fps),
                "speed": 1.0, "enabled": True}
        noms = ("broll",) if cut["role"] == "broll" else ("video", "audio")
        for nom in noms:
            pistes[nom].append({"id": f"{nom}-{cut['id']}", **clip})
        cites = sorted((s for s in source.segments if s.id in cut["segment_ids"]),
                       key=lambda s: s.start_ms)
        verdict.storyboard.append({
            "cut_id": cut["id"], "clip_ids": [f"{nom}-{cut['id']}" for nom in noms],
            "role": cut["role"], "beat": cut["beat"], "asset_id": cut["asset_id"],
            "sha256": source.asset["provenance"]["sha256"], "segment_ids": list(cut["segment_ids"]),
            "cited_in_ms": cut["in_ms"], "cited_out_ms": cut["out_ms"], "in_ms": debut, "out_ms": fin,
            "start_ms": depart, "in_timecode": clip["in_timecode"], "out_timecode": clip["out_timecode"],
            "excerpt": " ".join(filter(None, (_parole(s, cut["in_ms"], cut["out_ms"]) for s in cites)))[:500],
            "reason": cut["reason"]})

    tracks = [{"id": "v-recit", "kind": "video", "clips": pistes["video"]}]
    if pistes["broll"]:
        tracks.append({"id": "v-broll", "kind": "video",
                       "clips": sorted(pistes["broll"], key=lambda c: c["start_ms"])})
    tracks.append({"id": "a-recit", "kind": "audio", "language": brief["language"], "clips": pistes["audio"]})
    if plan["cta"] is not None:
        debut, fin, depart = poses[plan["cta"]["cut_id"]]
        tracks.append({"id": "o-cta", "kind": "overlay", "elements": [{
            "id": "cta", "kind": "text", "text": brief["brand_rules"]["call_to_action"],
            "position": {"x": 0.5, "y": 0.78}, "start_ms": depart, "end_ms": depart + fin - debut}]})
    utilises = [sources[cle] for cle in dict.fromkeys(cut["asset_id"] for cut in plan["cuts"])]
    document = {
        "schema_version": EDIT_DOCUMENT_SCHEMA_VERSION, "production_id": production["id"],
        "title": production["title"], "timebase": {"fps": fps, "unit": "ms"}, "duration_ms": curseur,
        "ratio": {"name": cadre["ratio"], "width": cadre["width"], "height": cadre["height"]},
        "sources": [{"id": s.asset["id"], "media_asset_id": s.asset["id"],
                     "sha256": s.asset["provenance"]["sha256"], "object_ref": dict(s.asset["object_ref"]),
                     **{cle: s.asset["media"][cle] for cle in ("duration_ms", "width", "height", "fps")}}
                    for s in utilises],
        "tracks": tracks, "transitions": [],
        "provenance": {"sources_sha256": {s.asset["id"]: s.asset["provenance"]["sha256"] for s in utilises},
                       "prepared_by": prepared_by, "tool": f"content-factory/{__version__}"},
        "output": {"container": "mp4", "video_codec": "h264", "audio_codec": "aac",
                   "resolution": {"width": cadre["width"], "height": cadre["height"]},
                   "fps": fps, "duration_ms": curseur},
    }
    verdict.errors += validate_edit_document(document)
    if not verdict.errors:
        verdict.document = document


# --- Révision ciblée --------------------------------------------------------


def _complet(cut: Mapping[str, Any]) -> dict[str, Any]:
    return {"covers_cut_id": None, **cut}


def _intervalles(cuts: Sequence[Mapping[str, Any]], fixes: set[str]) -> list[list[str]]:
    """Coupes de récit libres situées entre deux coupes de récit à conserver."""
    intervalles: list[list[str]] = [[]]
    for cut in cuts:
        if cut["role"] == "broll":
            continue  # sa place dépend de la coupe couverte, pas de son rang
        if cut["id"] in fixes:
            intervalles.append([])
        else:
            intervalles[-1].append(cut["id"])
    return intervalles


def _ecart(avant: Sequence[Any], apres: Sequence[Any]) -> tuple[list[Any], list[Any]]:
    """Éléments retirés et ajoutés entre deux listes, doublons compris."""
    retires, ajoutes = list(avant), []
    for element in apres:
        if element in retires:
            retires.remove(element)
        else:
            ajoutes.append(element)
    return retires, ajoutes


def revision_anomalies(before: Mapping[str, Any], after: Mapping[str, Any],
                       cut_ids: Sequence[str]) -> list[str]:
    """Ce qu'une révision change hors des coupes visées par l'humain."""
    anciens = {cut["id"]: _complet(cut) for cut in before["cuts"]}
    nouveaux = {cut["id"]: _complet(cut) for cut in after["cuts"]}
    fixes = set(anciens) - set(cut_ids)
    erreurs = [f"révision : la coupe {cle} n'était pas visée et change"
               for cle in anciens if cle in fixes and nouveaux.get(cle) != anciens[cle]]
    if erreurs:
        return erreurs
    if ([c["id"] for c in before["cuts"] if c["id"] in fixes]
            != [c["id"] for c in after["cuts"] if c["id"] in fixes]):
        return ["révision : l'ordre des coupes non visées change"]
    for avant, apres in zip(_intervalles(before["cuts"], fixes), _intervalles(after["cuts"], fixes)):
        if apres and not avant:
            erreurs.append(f"révision : coupes {apres} ajoutées hors de la zone visée")
    for cle, cut in nouveaux.items():
        cible = cut["covers_cut_id"]
        if cle not in fixes and cible in fixes and cible != anciens.get(cle, {}).get("covers_cut_id"):
            erreurs.append(f"révision : le B-roll {cle} couvre {cible}, qui n'était pas visée")
    if before["cta"] != after["cta"]:
        touchees = {cta["cut_id"] for cta in (before["cta"], after["cta"]) if cta} & fixes
        if touchees:
            erreurs.append(f"révision : l'appel à l'action change sur {sorted(touchees)}, non visée")
    for doute in _ecart(before["uncertainties"], after["uncertainties"])[0]:
        if doute["cut_id"] in fixes:
            erreurs.append(f"révision : doute retiré sur {doute['cut_id']}, qui n'était pas visée")
    return erreurs


def diff_plans(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Aperçu de tous les changements entre deux plans, pour la revue humaine."""
    anciens = {cut["id"]: _complet(cut) for cut in before["cuts"]}
    nouveaux = {cut["id"]: _complet(cut) for cut in after["cuts"]}
    ordre_avant = [cle for cle in anciens if cle in nouveaux]
    ordre_apres = [cle for cle in nouveaux if cle in anciens]
    changements = []

    def noter(genre: str, cible: str, avant: Any, apres: Any, nature: str = "modified") -> None:
        nature = "added" if avant is None else "removed" if apres is None else nature
        changements.append({"kind": genre, "target": cible, "change": nature, "before": avant, "after": apres})

    for cle in dict.fromkeys([*anciens, *nouveaux]):
        avant, apres = anciens.get(cle), nouveaux.get(cle)
        if avant != apres:
            noter("cut", cle, avant, apres)
        elif ordre_avant.index(cle) != ordre_apres.index(cle):
            noter("cut", cle, avant, apres, "moved")
    if before["cta"] != after["cta"]:
        noter("cta", "cta", before["cta"], after["cta"])
    if before["synopsis"] != after["synopsis"]:
        noter("synopsis", "synopsis", {"text": before["synopsis"]}, {"text": after["synopsis"]})
    for genre, champ, repere in (("exclusion", "excluded", "segment_id"),
                                 ("uncertainty", "uncertainties", "cut_id")):
        retires, ajoutes = _ecart(before[champ], after[champ])
        for element in retires:
            noter(genre, element[repere] or "plan", element, None)
        for element in ajoutes:
            noter(genre, element[repere] or "plan", None, element)
    return changements
