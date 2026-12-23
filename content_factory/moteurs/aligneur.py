"""Alignement forcé des mots sur le son (wav2vec2 français).

Script autonome, lancé par un Python qui a `torch` et `torchaudio` (le reste du
paquet n'en dépend pas) :

    python aligneur.py <dossier du modèle> <demande.json> <réponse.json>

Demande : ``[{"son": "x.wav", "mots": ["Une", ...]}, ...]`` (WAV 16 kHz mono 16 bits).
Réponse : pour chaque entrée, ``[{"debut_ms", "fin_ms", "score"}, ...]``, un par mot.
"""

import array
import json
import re
import sys
import wave

_UNITES = ("zéro un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize "
           "dix-sept dix-huit dix-neuf").split()
_DIZAINES = {2: "vingt", 3: "trente", 4: "quarante", 5: "cinquante", 6: "soixante", 8: "quatre-vingt"}


def nombre(n: int) -> str:
    """Nombre en toutes lettres, assez fidèle pour être aligné sur la parole."""
    if n < 20:
        return _UNITES[n]
    if n < 100:
        dizaine, unite = divmod(n, 10)
        if dizaine in (7, 9):
            dizaine, unite = dizaine - 1, unite + 10
        liaison = " et " if unite in (1, 11) and dizaine != 8 else " "
        return _DIZAINES[dizaine] + (liaison + nombre(unite) if unite else "")
    for valeur, nom in ((1_000_000, "million"), (1000, "mille"), (100, "cent")):
        if n >= valeur:
            tete, reste = divmod(n, valeur)
            debut = nom if tete == 1 and valeur < 1_000_000 else f"{nombre(tete)} {nom}"
            return f"{debut} {nombre(reste)}" if reste else debut
    raise AssertionError(n)


def lettres(mot: str, alphabet: frozenset) -> list:
    """Les caractères du mot que le modèle connaît (jamais vide)."""
    texte = re.sub(r"\d+", lambda g: nombre(int(g[0])) if len(g[0]) < 10 else "", mot.lower())
    return [c for c in texte if c in alphabet] or ["e"]


def main(modele: str, demande: str, reponse: str) -> None:
    import torch
    import torchaudio

    torch.set_num_threads(4)
    paquet = torchaudio.pipelines.VOXPOPULI_ASR_BASE_10K_FR
    reseau = paquet.get_model(dl_kwargs={"model_dir": modele, "progress": False}).eval()
    etiquettes = paquet.get_labels()  # « - » : vide CTC (rang 0), « | » : entre deux mots
    rang = {c: i for i, c in enumerate(etiquettes) if c not in "-|"}
    with open(demande, encoding="utf-8") as flux:
        entrees = json.load(flux)
    resultats = []
    for entree in entrees:
        with wave.open(entree["son"]) as son:
            duree_ms = son.getnframes() / son.getframerate() * 1000
            echantillons = array.array("h", son.readframes(son.getnframes()))
        onde = torch.tensor(echantillons, dtype=torch.float32)[None] / 32768
        with torch.inference_mode():
            emissions = torch.log_softmax(reseau(onde)[0], -1)
        cibles, proprietaires = [], []
        for k, mot in enumerate(entree["mots"]):
            if cibles:
                cibles.append(etiquettes.index("|"))
                proprietaires.append(None)
            for c in lettres(mot, frozenset(rang)):
                cibles.append(rang[c])
                proprietaires.append(k)
        chemin, scores = torchaudio.functional.forced_align(emissions, torch.tensor([cibles]), blank=0)
        portees = torchaudio.functional.merge_tokens(chemin[0], scores[0].exp(), blank=0)
        par_mot: list = [[] for _ in entree["mots"]]
        for portee, k in zip(portees, proprietaires):
            if k is not None:
                par_mot[k].append(portee)
        pas = duree_ms / emissions.shape[1]
        resultats.append([{"debut_ms": round(p[0].start * pas), "fin_ms": round(p[-1].end * pas),
                           "score": round(sum(x.score for x in p) / len(p), 3)} for p in par_mot])
    with open(reponse, "w", encoding="utf-8") as flux:
        json.dump(resultats, flux)


if __name__ == "__main__":
    main(*sys.argv[1:])
