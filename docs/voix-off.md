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
| `sous_titres?` | graver le texte écrit de la voix (`false` par défaut) |
| `message?` | demande d'origine |

- Une seule voix off par montage : la poser à nouveau la remplace. Pour la retirer, `revenir_a`
  une version sans voix.
- `debut_ms` est un instant fixe : la voix ne suit pas les mots après une correction. `corriger`
  le dit quand la voix est coupée ou n'est plus entendue.
- La durée de la vidéo ne change pas : une voix plus longue est coupée à la fin.
- Au rendu, la voix est normalisée à la cible du montage (-14 LUFS par défaut), ajoutée au son
  déjà normalisé, puis limitée. L'image est copiée sans réencodage.
- Sans `sous_titres: true`, les sous-titres ne portent pas le texte de la voix off (voir
  [Sous-titres de la voix](#sous-titres-de-la-voix)).
- Le résultat de `creer_voix_off`, `poser_voix_off`, `exporter` et `previsualiser` donne
  `attribution` : la reprendre avec toute diffusion.
- `preparer_publication` ajoute une attribution au texte, une seule fois, quand la version porte une
  voix off : la longue si elle tient, sinon la [courte](#forme-courte). Si la courte ne tient pas non
  plus, il refuse et dit combien de caractères retirer : rien n'est coupé.
- Limites dans `LIMITES_TEXTE` (`atelier.py`). Vérifiées le 24/12/2026 : X 280 (un lien compte 23,
  <https://docs.x.com/fundamentals/counting-characters>), Bluesky 300 graphèmes (un lien compte en
  entier, lexique `app.bsky.feed.post`). En cas de doute sur un lien, le compte pour X est au plus
  haut. « X » et « twitter » désignent `x`. Un brouillon préparé sans attribution n'est pas modifié :
  son rejeu et `etat_publication` donnent un `avertissement`. Les autres ne sont pas vérifiées. Les graphèmes et les emojis
  composés sont comptés large : un refus peut venir un peu tôt. Sans `reseau` connu, la longueur n'est
  pas contrôlée et le résultat le dit.
- `deposer_dans_postmill` n'envoie que le fichier : il n'y a pas de texte à compléter. Le résultat donne
  `attribution` et `attribution_courte`, à coller dans le texte de la publication dans Postmill.
- Relancer `poser_voix_off` (même production, version attendue, fichier, début et volume) rend le même
  résultat, sans deuxième version.
- Au plus 3 voix off en cours par accès (un serveur par personne en HTTP, un processus en stdio).

## Sous-titres de la voix

`poser_voix_off` avec `sous_titres: true` grave le texte de la voix, avec le style des sous-titres du
montage, en 16:9 et en 9:16.

- Le texte affiché est celui donné à `creer_voix_off`, gardé à côté du son. La transcription
  (whisper.cpp, comme pour le montage) ne sert qu'à dater les mots. Les mots qui ne correspondent pas
  (nombres, sigles, mot mal entendu) se partagent l'intervalle entre leurs voisins reconnus, jusqu'à la
  fin réelle de la voix pour les derniers ; s'ils font plus d'une ligne et que
  l'intervalle est trop court, les voisins sont répartis avec. Le résultat les compte dans `sous_titres_voix.mots_repartis`.
- Moins de 40 % des mots écrits reconnus, sur un texte de plus d'une ligne : la pose est refusée, le
  montage ne change pas et la transcription n'est pas gardée.
- Une marque de direction ou un caractère de contrôle dans le texte est refusé à la pose.
- Les durées de Kokoro ne sont pas utilisées : les fichiers du modèle épinglé (`model-files-v1.0`) ne
  sont pas annoncés avec une sortie de durées, et les mots dits pour un nombre ou un sigle ne
  correspondent pas un à un aux mots écrits.
- Lignes de 42 caractères au plus, coupées aux fins de phrase et aux silences de 0,6 s, sans
  chevauchement ni dépassement de la voix.
- Les deux dernières lignes d'une phrase sont équilibrées. Un nombre (en chiffres ou en lettres) reste
  avec le mot qui le suit, sauf si les deux ne tiennent pas sur une ligne, ou si une ponctuation ou un
  silence de 0,6 s les sépare.
- Précision mesurée seulement sur le début des lignes qui suivent un silence net. Ailleurs (coupure à
  l'intérieur d'une phrase, fins de ligne, mots répartis), elle n'est pas mesurée.
- La transcription est gardée avec la voix : relancer la même pose rend le même résultat.
- Tant que les sous-titres de la voix sont à l'écran (du premier au dernier), ceux de la parole sont
  retirés : deux textes ne se superposent pas.
- Ils sont gravés même si les sous-titres de la parole sont désactivés. Pour les retirer : reposer la
  voix sans `sous_titres`, ou `revenir_a`. Poser une autre voix retire les anciens.
- `debut_ms` reste fixe après une correction ; une ligne qui commencerait après la fin n'est pas gravée.
- Une voix créée avant cette fonction n'a pas son texte : rappeler `creer_voix_off` avec le même texte.
- Retour à une image antérieure à cette fonction : elle refuse de prévisualiser et d'exporter une
  version qui porte des sous-titres de voix. Marche à suivre : `revenir_a` vers une version sans ces
  sous-titres, puis `poser_voix_off` sans `sous_titres`.
- La première pose transcrit la voix : l'outil MCP peut répondre `en_cours`, comme les autres travaux longs.

## Reste

- Vidéo muette ou sans parole : `monter` avec `sans_parole: true`
  ([serveur-mcp.md](serveur-mcp.md#montage-sans-paroles)), puis `poser_voix_off`. Pour finir avec la
  voix, raccourcir ensuite les plans (`corriger`).
- Le moteur HyperFrames ignore la voix off (l'atelier rend avec MakeMyClip).
