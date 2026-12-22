#!/usr/bin/env python3
"""Compare un montage à la voix pure du jeu d'essai (docs/essai-editeurs.md).

    python3 mesure_coupes.py <jeu> <segments.json>

segments.json : liste ordonnée {"plan": "p01-annonce", "in": s, "out": s} des
morceaux de source gardés. Pour chaque bord, dit s'il tombe en pleine parole
(voix pure à moins de 35 dB du niveau de crête de sa phrase, à 15 ms près) et
combien de parole est perdue. Dit aussi quelles phrases manquent ou restent.
"""
import array
import json
import math
import sys
import wave
from pathlib import Path

PAS = 0.005  # s


def enveloppe(chemin):
    with wave.open(str(chemin)) as w:
        n, sr = w.getnframes(), w.getframerate()
        x = array.array("h", w.readframes(n))
    k = int(sr * PAS)
    return [math.sqrt(sum(v * v for v in x[i:i + k]) / k) for i in range(0, len(x) - k, k)]


def main():
    jeu, segs = Path(sys.argv[1]), json.load(open(sys.argv[2]))
    plans = {p["id"]: p for p in json.load(open(jeu / "verite.json"))}
    env = {i: enveloppe(jeu / "voix-pure" / f"{i}.wav") for i, p in plans.items() if p["phrases"]}
    actif = {}
    for i, e in env.items():
        actif[i] = [False] * len(e)
        for p in plans[i]["phrases"]:
            a, b = int(p["debut"] / PAS), min(int(p["fin"] / PAS), len(e))
            seuil = max(e[a:b]) * 10 ** (-35 / 20)
            idx = [k for k in range(a, b) if e[k] > seuil]
            p["a"], p["b"] = idx[0] * PAS, (idx[-1] + 1) * PAS
            for k in idx:
                actif[i][k] = True
    bords = mauvais = 0
    for s in segs:
        i = s["plan"]
        if i not in env:
            continue
        for nom, t in (("entrée", s["in"]), ("sortie", s["out"])):
            if t <= 0.05 or t >= plans[i]["duree"] - 0.05:
                continue
            bords += 1
            ph = next((p for p in plans[i]["phrases"] if p["a"] + 0.015 < t < p["b"] - 0.015), None)
            k = int(t / PAS)
            if ph and any(actif[i][max(0, k - 3):k + 4]):
                mauvais += 1
                perdu = t - ph["a"] if nom == "entrée" else ph["b"] - t
                print(f"  pleine parole : {i} {nom} {t:.3f} s, {perdu * 1000:.0f} ms du bord de « {ph['texte'][:48]} »")
    print(f"bords mesurés {bords}, en pleine parole {mauvais}")
    for i, p in plans.items():
        for ph in p["phrases"]:
            tot = [k for k in range(int(ph["a"] / PAS), int(ph["b"] / PAS)) if actif[i][k]]
            garde = sum(any(s["plan"] == i and s["in"] <= k * PAS < s["out"] for s in segs) for k in tot) / len(tot)
            if ph["ratee"] and garde > 0.02:
                print(f"  prise ratée gardée à {garde:.0%} : {i} « {ph['texte'][:48]} »")
            if not ph["ratee"] and garde < 0.995:
                print(f"  phrase utile gardée à {garde:.0%} : {i} « {ph['texte'][:48]} »")
    gardee = sum(s["out"] - s["in"] for s in segs)
    print(f"durée gardée {gardee:.1f} s sur {sum(p['duree'] for p in plans.values()):.1f} s")


if __name__ == "__main__":
    main()
