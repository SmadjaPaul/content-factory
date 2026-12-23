# Moteur de montage (PRD-210)

`content_factory/moteurs/` : interface `Moteur` et adaptateur `MakeMyClip` (MIT, commit
`c1873ff`, v0.7.7). Le document `edit-document/v1` est la seule source de vérité.

**Verdict : GO** pour monter et exporter une vidéo parlée (coupes, sous-titres, 16:9 et 9:16).
**Réserve** : les mots de Whisper restent à relire ; une coupe fine n'est pas garantie.

## Variables d'environnement

| Variable | Rôle | Défaut |
|---|---|---|
| `MAKEMYCLIP_FFMPEG_PATH` | ffmpeg avec `drawtext` (`ffmpeg-full` sur macOS) | `ffmpeg` |
| `CF_NODE` | Node 24 | `node` |
| `CF_MAKEMYCLIP_CLI` | `dist/cli.js` de MakeMyClip | `$CF_OUTILS/makemyclip/dist/cli.js` |
| `CF_WHISPER_PATH` | `whisper-cli`, sans VAD | `whisper-cli` |
| `MAKEMYCLIP_WHISPER_MODEL` | modèle ggml | `$CF_OUTILS/modeles/ggml-large-v3-turbo-q5_0.bin` |
| `CF_FUSEALIGN` | `fusealign-cli`, en option (voir « Dates des mots ») | aucun |
| `CF_FUSEALIGN_MODELE` | son modèle GGUF | aucun |
| `CF_VERROU` | script qui sérialise transcriptions et exports | aucun |

Le délai (`delai_s`) de chaque sous-processus **comprend l'attente de `CF_VERROU`**.
SIGTERM arrête le groupe lancé seulement depuis le fil principal, sans autre gestionnaire ;
dans un serveur à plusieurs fils, l'arrêt est à gérer par l'appelant.

## Comment ça marche

- `transcrire` : PCM 16 kHz, morceaux d’au plus 28 s coupés dans les pauses (de préférence après 15 s), un seul processus
  Whisper, puis recalage de chaque mot sur l'énergie du son (fenêtres de 10 ms).
- `pauses` : silences d'au moins 200 ms. `parole_non_transcrite` : son audible sans mot
  (hésitation, mot oublié), à ne pas couper comme une pause.
- `rendre` : écrit `composition.json` dans un dossier jetable (MakeMyClip ne fait
  qu'enregistrer les médias et exporter). Empreinte SHA-256 de chaque source vérifiée.
  Sous-titres : une ligne par clip texte, temps exacts, corps réduit puis lignes ajoutées si
  le texte est long ; un mot trop large est coupé. `subtitles.burn_in: false` : aucun texte gravé. Loudness : -14 LUFS par défaut.
  Cadrage par plan : `correction.cadrage[clip_id] = {x, y}` (recadrage `cover` seulement).

Au-delà de 6 plans (ou 60 s), `rendre` exporte par lots : MakeMyClip réencode tout le montage
à chaque plan, ce qui coûte en temps et en disque le carré du nombre de plans. ffmpeg assemble
les lots : image copiée, son réuni en PCM, volume normalisé et encodé une seule fois. L'espace
libre est vérifié avant de commencer.
Un plan de plus de 60 s est découpé en tronçons contigus alignés sur l'image, sans fondu entre eux.
La sortie est écrite d'un seul coup : entière ou absente. `loudness_lufs` : de -30 à -9.

Mesures (M1) : plan unique de 2 min 30 en 16:9 → 3750 images, son continu aux deux jonctions
(décalage 0 ms), pic du dossier de travail 102 Mo ; 10 plans en 9:16 → 490 images, pic 146 Mo.
Une source à 29,97 i/s peut donner un export amputé d'une image, par lots ou d'un seul tenant : dans ce
seul cas il est réencodé, l'image voisine étant répétée. Un export complet n'est pas retouché ; un écart
plus grand fait échouer le rendu.

Mesure (M1, 10 plans, 19,6 s, 1920×1080) : temps d’export sous le verrou 18,0 s d’un seul tenant,
13,5 s par lots ; pic disque 261 Mo contre 126 Mo. Mêmes 490 images et 940 800 échantillons,
−14,2 LUFS des deux côtés, aucun décalage de son à chaque début de plan.

## Dates des mots (option)

Les dates de Whisper sont grossières. Si `CF_FUSEALIGN` et `CF_FUSEALIGN_MODELE` sont définis, `transcrire`
replace les mêmes mots dans le son avec FuseAlign multilingue v2 (Apache-2.0,
[code](https://github.com/Zyphra/fusealign-multilingual),
[modèle q8_0](https://huggingface.co/Zyphra/zyphra-fusealign-v2), 515 Mo). Sans ces variables, rien ne change ;
si l'outil manque ou échoue, les dates Whisper sont gardées et un avertissement est journalisé.
Un mot non placé (il garde sa date Whisper) ou de présence < 0,5 porte `douteux: true` : `lire_montage`
le signale (`duree_suspecte`), comme les mots trop courts. Les mots oubliés par Whisper restent absents.
Une transcription déjà enregistrée n'est pas recalculée.

Compilation sur macOS : commit `3f11097`, `sched_getaffinity` entouré de `#ifdef __linux__` (`vad.cpp`,
`resample.cpp`), puis `cmake -S ggml -DGGML_OPENMP=OFF -DGGML_METAL=OFF -DBUILD_SHARED_LIBS=OFF`.

Mesures (M1, CPU, 4 fils). Recoupe : le mot est ôté du son, et Whisper dit s'il s'entend encore
(30 passages à mots très courts, 30 mots ordinaires en témoins ; aucune écoute humaine).

| Vidéo de 5 min 31 | Whisper | FuseAlign |
|---|---|---|
| Passages suspects réussis | 1/30 | 8/30 |
| Témoins réussis | 1/30 | 15/30 |
| Mots de 60 ms ou moins | 107/1046 | 36/1046 |

Alignement : 186 s, pic mémoire 1,06 Go. Seconde vidéo (2 min 05, sans réglage) : 37 → 15 mots sur 359.

## Matrice

| Fonction | État |
|---|---|
| Plans in/out recollés, 16:9 et 9:16, sous-titres gravés, -14 LUFS | essayé sur une vidéo réelle |
| Cadrage par plan | essayé sur une vidéo réelle |
| Gain par clip (empilé au-delà de +6 dB), `muted`, fondus | test unitaire seulement |
| `fit` `blur` et `contain`, source verticale, plusieurs sources, ratio 1:1 | non essayé (1:1 refusé) |
| Transitions, incrustations, musique de fond, vitesse, son décalé de l'image | refusé avec un message |
| Trou ou chevauchement | refusé avant tout lancement |

## Mesures (M1, 8 Go, vidéo française de 5 min 31, 720p)

- Transcription (`large-v3-turbo-q5_0`) : 60 s ; 0,92 Go.
- Export d’environ 25 s : 16 à 28 s par format (jusqu’à 120 s machine chargée) ; 0,7 Go. -14,5 LUFS, crête -1,5 dBFS.

## Choix du modèle

Morceaux sans VAD. « Dates » : mots sur 60 retrouvés en réécoutant seul l'extrait à leur date,
vérificateur `large-v3-turbo`. « Passages » : les deux passages oubliés par `small`
(« ce matin pour en parler », « puis par la suite ») et la phrase qu'il invente vers 43 s.

| Modèle, coupe minimale | Dates | Passages | Temps | Mémoire |
|---|---|---|---|---|
| `small`, 10 s | 52 | 0/2 oubliés retrouvés, 1 phrase inventée | 54 s | 0,93 Go |
| `small` + DTW, 10 s | 54 | 0/2, 1 inventée | 75 s | 1,0 Go |
| turbo, 10 s | 55 | 1/2, aucune | 97 s | 0,92 Go |
| turbo + DTW, 10 s | 56 | 1/2, aucune | 124 s | 0,96 Go |
| **turbo, 15 s (défaut)** | **57** | **2/2, aucune** | 60 s | 0,92 Go |
| turbo, 20 s | 50 | 2/2, aucune | 57 s | 0,93 Go |

Les temps varient avec la charge de la machine. Le DTW (qui coupe la « flash attention »)
n'apporte rien de net : il n'est pas utilisé. Une seule vidéo a servi à ce choix.

## Limites

- Whisper peut encore se tromper sur un mot, en inventer ou en oublier : relire la transcription.
- Les « euh » ne sont pas transcrits.
- Une coupe entre deux mots enchaînés sans pause tombe dans la voix.
- `validate_edit_document` aligne les temps sur une image : à 30 i/s, le pas est de 100 ms ;
  préférer 25 i/s (40 ms).
- Un seul cadrage par plan : pas de suivi du visage.
- Sous-titres et bandeaux déjà présents dans la source peuvent se toucher.
