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
| `MAKEMYCLIP_WHISPER_MODEL` | modèle ggml (`small` essayé) | obligatoire |
| `CF_VERROU` | script qui sérialise transcriptions et exports | aucun |

## Comment ça marche

- `transcrire` : PCM 16 kHz, morceaux de 10 à 28 s coupés dans les pauses, un seul processus
  Whisper, puis recalage de chaque mot sur l'énergie du son (fenêtres de 10 ms).
- `pauses` : silences d'au moins 200 ms. `parole_non_transcrite` : son audible sans mot
  (hésitation, mot oublié), à ne pas couper comme une pause.
- `rendre` : écrit `composition.json` dans un dossier jetable (MakeMyClip ne fait
  qu'enregistrer les médias et exporter). Empreinte SHA-256 de chaque source vérifiée.
  Sous-titres : une ligne par clip texte, temps exacts, 3 lignes au plus, corps réduit si
  nécessaire. `subtitles.burn_in: false` : aucun texte gravé. Loudness : -14 LUFS par défaut.
  Cadrage par plan : `correction.cadrage[clip_id] = {x, y}` (recadrage `cover` seulement).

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

- Transcription : environ 40 s machine au repos, 85 à 105 s machine chargée ; 0,93 Go.
- Export d’environ 25 s : 16 à 28 s par format (jusqu’à 120 s machine chargée) ; 0,7 Go. -14,5 LUFS, crête -1,5 dBFS.
- Dates des mots, échantillon de 60 mots réécoutés seuls : **20/60** avec le fichier entier
  et le VAD, **41/60** avec les morceaux sans VAD. La mesure sous-estime (un extrait très
  court est parfois mal reconnu). Le DTW de whisper.cpp n'aide pas (essai TTS : 111 ms
  d'erreur moyenne après recalage, contre 3 ms, et incompatible avec le VAD).

## Limites

- Whisper peut inventer une phrase (vu une fois) ou en oublier (vu deux fois sur les passages exportés).
- Réécoute de l’export : 66 mots sur 73 communs avec les sous-titres.
- Les « euh » ne sont pas transcrits.
- Une coupe entre deux mots enchaînés sans pause tombe dans la voix.
- `validate_edit_document` aligne les temps sur une image : à 30 i/s, le pas est de 100 ms ;
  préférer 25 i/s (40 ms).
- Un seul cadrage par plan : pas de suivi du visage.
- Sous-titres et bandeaux déjà présents dans la source peuvent se toucher.
