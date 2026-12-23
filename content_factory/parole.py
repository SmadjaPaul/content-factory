"""Relecture d'un montage : parole non transcrite et partie touchée par une correction. Pur.

Whisper avale parfois une phrase commencée puis abandonnée. Tout intervalle sans mot
qui n'est pas un silence mesuré est signalé avec ses bornes ; aucun texte n'est inventé.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

#: Son sans aucun mot, à partir duquel on le signale.
SON_MIN_MS = 400
#: En dessous, ce qui reste audible dans le montage n'est que la marge autour d'une coupe.
ENTENDU_MIN_MS = 200


def zones_sans_mot(mots: Sequence[Mapping[str, Any]], pauses: Sequence[Mapping[str, Any]],
                   sources: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Intervalles de chaque source qui ne sont ni un mot ni une pause."""
    zones = []
    for source in sources:
        ident = source["id"]
        siens = [m for m in mots if m["source_id"] == ident]
        couvert = sorted((e["debut_ms"], e["fin_ms"]) for e in [*siens, *pauses] if e["source_id"] == ident)
        fin = 0
        for a, b in [*couvert, (source["duration_ms"], source["duration_ms"])]:
            if a - fin >= SON_MIN_MS:
                zones.append({"source_id": ident, "debut_ms": fin, "fin_ms": a,
                              "mot_avant": next((m["id"] for m in reversed(siens) if m["fin_ms"] <= fin), None),
                              "mot_apres": next((m["id"] for m in siens if m["debut_ms"] >= a), None)})
            fin = max(fin, b)
    return zones


def entendues(zones: Sequence[Mapping[str, Any]], plans: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Les zones que le montage fait entendre, avec les plans et bornes concernés."""
    resultat = []
    for zone in zones:
        parts = [{"plan": p["id"], "debut_ms": max(p["in_ms"], zone["debut_ms"]),
                  "fin_ms": min(p["out_ms"], zone["fin_ms"])}
                 for p in plans if p["source_id"] == zone["source_id"]]
        parts = [x for x in parts if x["fin_ms"] - x["debut_ms"] >= ENTENDU_MIN_MS]
        if parts:
            resultat.append({**zone, "entendu": parts})
    return resultat


def alertes(zones: Sequence[Mapping[str, Any]], avant: Mapping[str, Any], apres: Mapping[str, Any]) -> list[str]:
    """Phrases du résumé : zones dont la partie entendue change avec cette correction."""
    def portions(montage: Mapping[str, Any]) -> dict[tuple, list[tuple[int, int]]]:
        return {(z["source_id"], z["debut_ms"]): sorted((x["debut_ms"], x["fin_ms"]) for x in z["entendu"])
                for z in entendues(zones, montage["plans"])}

    anciennes, nouvelles = portions(avant), portions(apres)
    phrases = []
    for zone in entendues(zones, apres["plans"]):
        cle = (zone["source_id"], zone["debut_ms"])
        if nouvelles[cle] == anciennes.get(cle):
            continue
        restes = ", ".join(f"{x['debut_ms'] / 1000:.2f} à {x['fin_ms'] / 1000:.2f} s ({x['plan']})"
                           for x in zone["entendu"])
        phrases.append(f"Parole non transcrite encore entendue : {restes} de {zone['source_id']}. "
                       "Aucun mot ne la décrit : vérifier à l'écoute.")
    return phrases


def _plans(montage: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Plans avec leurs bords et le temps sans mot à chaque bord."""
    dates = montage["dates"]
    resultat = {}
    for p in montage["plans"]:
        dedans = [dates[i] for i in p["mots"]]
        resultat[p["id"]] = {
            "in_ms": p["in_ms"], "out_ms": p["out_ms"], "gain_db": p["gain_db"],
            "x": p.get("x"), "y": p.get("y"),
            **({"pause_avant_ms": p["pause_avant_ms"]} if "pause_avant_ms" in p else {}),
            "pause_debut_ms": dedans[0][0] - p["in_ms"] if dedans else None,
            "pause_fin_ms": p["out_ms"] - dedans[-1][1] if dedans else None}
    return resultat


def _autour(elements: Sequence[Mapping[str, Any]], autres: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Les éléments absents de ``autres``, avec un voisin de chaque côté."""
    connus = [(e["texte"], e["mots"]) for e in autres]
    rangs = {j for i, e in enumerate(elements) if (e["texte"], e["mots"]) not in connus for j in (i - 1, i, i + 1)}
    return [elements[i] for i in sorted(rangs) if 0 <= i < len(elements)]


def touche(avant: Mapping[str, Any], apres: Mapping[str, Any]) -> dict[str, Any]:
    """Ce qu'une correction change, relu : phrases, sous-titres, plans avant et après."""
    anciens, nouveaux = _plans(avant), _plans(apres)
    changes = [i for i in dict.fromkeys([*anciens, *nouveaux]) if anciens.get(i) != nouveaux.get(i)]
    resultat = {
        "duree_ms": {"avant": avant["duree_ms"], "apres": apres["duree_ms"]},
        "plans": [{"id": i, "avant": anciens.get(i), "apres": nouveaux.get(i)} for i in changes],
    }
    for nom in ("phrases", "sous_titres"):
        resultat[nom] = {"avant": _autour(avant[nom], apres[nom]), "apres": _autour(apres[nom], avant[nom])}
    if list(anciens) != list(nouveaux):
        resultat["ordre_des_plans"] = {"avant": list(anciens), "apres": list(nouveaux)}
    return resultat
