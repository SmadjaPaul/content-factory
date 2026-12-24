# Voix off française (PLT-1083)

`creer_voix_off` (MCP) lit un texte et écrit un WAV mono 24 kHz sous `<workspace>/voix/`.
Arguments : `texte` (2000 caractères au plus), `voix` (`ff_siwis`), `vitesse` (0,5 à 2).
Droit requis : `media.register`. La même demande réutilise le fichier. Il n'y a pas de quota par
personne : une seule synthèse ou un seul rendu à la fois, comme pour le reste de l'atelier.

## Installer le modèle

Déposer dans le dossier désigné par `CF_VOIX_MODELES` (dans l'image : `/modeles`) les deux fichiers
de la publication
[model-files-v1.0](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0) :
`kokoro-v1.0.int8.onnx` (92 Mo) et `voices-v1.0.bin` (28 Mo). Leur SHA-256 est contrôlé à chaque
appel (`content_factory/voix.py`). Hors image : `pip install ".[voix]"`.

## Attribution et licences

À reprendre avec toute diffusion de la voix (CC BY) :

> Voix de synthèse : Kokoro-82M (hexgrad, Apache-2.0), voix ff_siwis entraînée sur la base
> « The SIWIS French Speech Synthesis Database » (J. Yamagishi, P.-E. Honnet, P. Garner,
> A. Lazaridis, Université d'Édimbourg, <https://doi.org/10.7488/ds/1705>),
> [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

| Élément | Licence | Source |
|---|---|---|
| kokoro-onnx 0.6.1 | MIT | <https://github.com/thewh1teagle/kokoro-onnx> |
| Poids Kokoro-82M v1.0 | Apache-2.0 | <https://huggingface.co/hexgrad/Kokoro-82M> |
| Voix ff_siwis, données SIWIS | CC BY 4.0 | <https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md> |
| phonemizer 3.6.0 | GPL-3.0 | <https://github.com/bootphon/phonemizer> |
| espeak-ng (via espeakng-loader 0.2.4) | GPL-3.0 | <https://github.com/espeak-ng/espeak-ng> |

**GPL** : l'usage commercial et le son produit restent libres. La distribution de l'image impose de
fournir les sources de ces composants. La synthèse tourne dans un processus à part, mais ce
processus importe phonemizer : à faire vérifier avant de distribuer l'image à un tiers.

## Choix du 24/12/2026

Mesures sur un Mac arm64, 5 phrases (chiffres, sigles, noms propres), retranscription par
whisper.cpp large-v3-turbo-q5.

| | Kokoro int8, ff_siwis | Piper 1.9.2, siwis medium |
|---|---|---|
| Licence du moteur | MIT (dépendances GPL-3.0) | GPL-3.0 (embarque espeak-ng) |
| Calcul par minute de son (machine peu chargée) | 18 s | 3 s |
| Mémoire maximale (5 phrases courtes) | 420 Mo | 270 Mo |
| Erreur de mots | 0 % | 10 à 16 % (3 passes) |
| Modèle | 120 Mo | 63 Mo |

Avec 1400 caractères et une machine très chargée (charge 100 sur 8 cœurs), Kokoro a demandé
71 s par minute de son et 760 Mo.

Kokoro est retenu : Piper a déformé « SNCF », « RATP », « RER » et « 2027 ».
Autres voix Piper écartées : `tom` (données AGPLv3) ; `upmc` (CC BY-SA 4.0, partage à l'identique)
et `gilles` (16 kHz) non mesurées.

Le naturel de la voix n'est **pas** jugé : une personne doit l'écouter.

## Reste

Poser la voix sur le montage : le contrat de montage n'a pas de piste son ajoutée.
