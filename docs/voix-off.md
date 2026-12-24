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

### Forme courte

> Voix de synthèse d'après SIWIS (Yamagishi et al.), CC BY 4.0 creativecommons.org/licenses/by/4.0

Ce qui suit n'est pas un avis juridique. La section 3(a)(2) de
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/legalcode.en) permet de remplir les conditions
« in any reasonable manner based on the medium, means, and context ». La forme longue fait 305
caractères : elle dépasse à elle seule Bluesky (300) et ne laisse presque rien sur X (272 sur 280). La courte garde : le nom de la base et de
son premier auteur (« et al. » pour les autres), le nom de la licence, le lien vers la licence, et la
mention que le son est une synthèse d'après ces données. Elle **omet** les autres auteurs, l'université,
le lien vers la base, Kokoro et l'avis d'absence de garantie. La longue reste la forme à préférer
partout où elle tient ; on peut aussi la mettre en réponse à la publication.

Non vérifié : la page de la base (<https://doi.org/10.7488/ds/1705>) présente un fichier « End-user
Licence » sans nommer CC BY ; la mention CC BY 4.0 vient de la fiche des voix de Kokoro.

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

## Poser la voix sur le montage

`poser_voix_off` (MCP) ajoute la voix à une **nouvelle version** du montage. Les versions
existantes ne changent pas.

| Argument | Rôle |
| --- | --- |
| `production_id`, `version_attendue` | montage et version lue |
| `fichier` | « fichier » rendu par `creer_voix_off` |
| `debut_ms?` | instant de début dans le montage (0 par défaut) |
| `volume_origine_db?` | gain du son du montage pendant la voix, de -60 à 0 (-12 par défaut) |
| `message?` | demande d'origine |

- Une seule voix off par montage : la poser à nouveau la remplace. Pour la retirer, `revenir_a`
  une version sans voix.
- `debut_ms` est un instant fixe : la voix ne suit pas les mots après une correction. `corriger`
  le dit quand la voix est coupée ou n'est plus entendue.
- La durée de la vidéo ne change pas : une voix plus longue est coupée à la fin.
- Au rendu, la voix est normalisée à la cible du montage (-14 LUFS par défaut), ajoutée au son
  déjà normalisé, puis limitée. L'image est copiée sans réencodage.
- Les sous-titres ne portent pas le texte de la voix off.
- Le résultat de `creer_voix_off`, `poser_voix_off`, `exporter` et `previsualiser` donne
  `attribution` : la reprendre avec toute diffusion.
- `preparer_publication` ajoute une attribution au texte, une seule fois, quand la version porte une
  voix off : la longue si elle tient, sinon la [courte](#forme-courte). Si la courte ne tient pas non
  plus, il refuse et dit combien de caractères retirer : rien n'est coupé.
- Limites dans `LIMITES_TEXTE` (`atelier.py`). Vérifiées le 24/12/2026 : X 280 (un lien compte 23,
  <https://docs.x.com/fundamentals/counting-characters>), Bluesky 300 graphèmes (un lien compte en
  entier, lexique `app.bsky.feed.post`). Les autres ne sont pas vérifiées. Les graphèmes et les emojis
  composés sont comptés large : un refus peut venir un peu tôt. Sans `reseau` connu, la longueur n'est
  pas contrôlée et le résultat le dit.
- `deposer_dans_postmill` n'envoie que le fichier : il n'y a pas de texte à compléter. Le résultat donne
  `attribution` et `attribution_courte`, à coller dans le texte de la publication dans Postmill.
- Relancer `poser_voix_off` (même production, version attendue, fichier, début et volume) rend le même
  résultat, sans deuxième version.
- Au plus 3 voix off en cours par accès (un serveur par personne en HTTP, un processus en stdio).

## Reste

- Vidéo muette ou sans parole : `monter` avec `sans_parole: true`
  ([serveur-mcp.md](serveur-mcp.md#montage-sans-paroles)), puis `poser_voix_off`.
- Pas de sous-titres pour la voix off : la synthèse ne donne pas l'instant des mots. Les répartir selon
  la longueur du texte n'est pas vérifiable sans mesure.
- Le moteur HyperFrames ignore la voix off (l'atelier rend avec MakeMyClip).
