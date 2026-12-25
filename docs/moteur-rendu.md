# Moteur de rendu (PLT-872)

Backend de composition et de rendu : le document de montage
(`edit-document/v1`) est traduit en une composition **HTML/CSS/JS**
déterministe, puis rendue en MP4 par le moteur open source HyperFrames dans
un worker conteneurisé (Chromium + FFmpeg). Les renditions sont publiées
dans le stockage objet (R2), immuables.

| Module | Rôle |
|---|---|
| `content_factory/hyperframes.py` | Adaptateur : document de montage → composition HTML/CSS/JS. |
| `content_factory/house_style.py` | House styles (identité visuelle) versionnés par workspace. |
| `content_factory/render.py` | File de jobs, worker, limites de ressources, publication immuable, mesures. |
| `content_factory/license.py` | Périmètre du moteur : OSS seul, garde-fou anti-quota cloud. |

## Périmètre du moteur : open source, pas le cloud

L'évaluation sépare **le framework open source et son CLI** des
**fonctionnalités Studio/cloud payantes**.

| Capacité | Statut | Usage dans le POC |
|---|---|---|
| Composition HTML/CSS/JS | OSS | oui — format de la composition |
| CLI `render`, `check`, `preview`, `snapshot` | OSS | oui — rendu local dans le worker |
| Rendu self-hosted (Chromium + FFmpeg) | OSS | oui — le conteneur du worker |
| Avatar, avatarslip | Studio | non |
| Hyperframes Cloud, quotas/crédits HeyGen | cloud | **non** |
| Export Studio hébergé | Studio | non |

Le garde-fou est un **objet**, pas un commentaire : `RendererGate` refuse
toute capacité cloud *avant* l'invocation du moteur, donc sans appel réseau.
Un rendu du POC ne consomme aucun quota cloud.

```python
from content_factory.license import default_gate

default_gate("ws_…").require_oss_only(["cli-render", "self-hosted-render"])
```

### Version et licence

`moteur/package.json` et `moteur/package-lock.json` épinglent
**hyperframes 0.10.70**, sous **Apache-2.0** (fichier `LICENSE` du tag
`v0.10.70` de `heygen-com/hyperframes`). La preuve macOS et le contrôle réseau
ci-dessous datent de la 0.10.22 : ils n'ont pas été refaits pour la 0.10.70. Ses
dépendances sont sous licence permissive, sauf les binaires `libvips` de
`sharp` (LGPL-3.0-or-later). Télémétrie du CLI coupée par le renderer.

```bash
(cd moteur && npm ci --ignore-scripts)
HYPERFRAMES_BIN=$PWD/moteur/node_modules/.bin/hyperframes \
  python3 -m unittest tests.test_rendu_reel
```

Il faut Node ≥ 22.19, FFmpeg et Chromium ; `PRODUCER_HEADLESS_SHELL_PATH` et
`HYPERFRAMES_BROWSER_PATH` désignent un Chromium déjà installé. Sans eux, le
CLI télécharge son navigateur au premier rendu : l'installer avec le worker.

### Appels réseau

Le renderer coupe la télémétrie, la recherche de version, l'installation
automatique et la synchronisation des « skills » (registry.npmjs.org,
raw.githubusercontent.com). Il déclare un `@font-face` local pour chaque police
nommée, sans quoi le CLI interroge fonts.googleapis.com avec le nom de la
police et les caractères de la page. **Inter** (OFL) vient des fichiers du
paquet npm ; toute autre police doit être installée sur le worker, sinon la
suivante de la pile est utilisée. Une autre version du CLI demande de refaire
le contrôle réseau.

### Contrat avec le moteur

* la racine porte `data-composition-id`, `data-width`, `data-height` et
  `data-duration` : sans eux, tout sort en 1080×1920 ;
* chaque média porte un `id`, `data-start`, `data-duration` et
  `data-media-start` en **secondes** : le moteur le cale et le mixe ;
* l'événement `hf-seek` pilote sous-titres et overlays ;
* le CLI reçoit un **dossier** contenant `index.html` ;
* le CLI ne rend qu'**un projet à la fois par compte** utilisateur ;
* il refuse les médias d'un hôte non public : un stockage interne passe par
  `HyperFramesRenderer(media_files={url: fichier})`.

### Preuve sur macOS (23/12/2026)

MacBook Air M1, 8 Go, macOS, Python 3.12, Node 24, ffmpeg-full 9.1 (Homebrew),
`chrome-headless-shell` 158 désigné par `HYPERFRAMES_BROWSER_PATH` et
`PRODUCER_HEADLESS_SHELL_PATH`, télémétrie coupée.

* `tests/test_rendu_reel.py` : 5 tests OK avec la version alors épinglée, 0.10.22
  (36 s). Un essai antérieur à la déclaration locale des polices passait aussi
  avec 0.10.60.
* Réseau : avec un `HOME` vide et un crochet Node qui journalise et bloque toute
  connexion non locale, aucune tentative sur les deux ratios, ni avec les piles
  `Lobster, sans-serif`, `sans-serif` et `Montserrat, 'Helvetica Neue'`. Le
  crochet ne voit pas le trafic propre à Chromium.
* Job `RenderService` sur une mire avec voix de synthèse : deux extraits
  (0-6 s et 12-18 s d'une source 1280×720), deux sous-titres, un bandeau,
  un titre. État `succeeded`.

| Mesure | 16:9 | 9:16 |
|---|---|---|
| Sortie (H.264 + AAC, 30 i/s, 12,000 s) | 1920×1080 | 1080×1920 |
| Temps de rendu | 28,6 s | 29,8 s |
| CPU | 77,8 s | 77,4 s |
| Plus gros processus (`ram_peak_mb`) | 477 Mo | 484 Mo |
| Son (moyen / crête) | -16,9 / -1,0 dB | -16,9 / -1,0 dB |

Job complet : 58,5 s de rendu (`render_ms`), 1 307 Mo de RSS cumulé au maximum
sur l'arbre des processus (échantillon toutes les 0,5 s, pages partagées
comptées plusieurs fois).

Images extraites à 2 s et 8 s, regardées pour les deux ratios : à 8 s la mire
affiche 14,000 s de la source (la coupe est juste), titre, sous-titres
accentués et bandeau sont lisibles, le bandeau disparaît après sa plage. Les
silences de la sortie tombent aux mêmes instants que ceux de la source. Un
média introuvable fait échouer le rendu (`VIDEO_EXTRACTION_FAILED`).

## Guney Motion Kit : exclu

Guney Motion Kit (recettes d'animation) est **exclu** du POC : sa licence
est **GPL-3.0**, virale, et son intégration imposerait ses conditions à
l'ensemble du produit distribué. Aucune recette n'est donc copiée ni
réécrite depuis ce projet.

Les transitions et animations du POC sont **écrites from scratch** dans le
CSS de la composition (`.transition-dissolve`, `.transition-wipe`,
`.transition-zoom`, …). Une éventuelle intégration future suppose une revue
de compatibilité de licence préalable, validée par Paul — et une décision
consciente sur la licence de distribution du produit.

## Composition : du document à la composition

`build_composition(document, style, media_urls=…, ratio=…)` produit une
composition déterministe.

| Élément du contrat | Traduction |
|---|---|
| piste `video` | `<video data-clip-id=… data-start-ms=…>` |
| piste `audio` | `<audio data-clip-id=… data-gain-db=…>` + fond musical |
| piste `subtitle` | `<div class="subtitle" data-cue-index=…>` |
| piste `overlay` | `<div class="overlay-…" data-overlay-id=…>` |
| `transitions` | `<div class="transition-marker transition-…">` + table JS |
| titre de production | `<div class="overlay-title overlay-document-title">` |

Les positions normalisées (0..1) deviennent des **pourcentages CSS** ; les
textes sont **échappés** (une composition n'exécute rien). Le script JS
pilote une timeline en millisecondes, synchronisée sur l'image
(`floor(temps × fps)`) : la capture des images est donc reproductible.

**Déterminisme** : la composition ne dépend que du document, du house style et
des URL de média. Deux exécutions donnent le même HTML, le même JS et la même
empreinte (`digest`). L'empreinte est inscrite dans la rendition : un rendu
rejoué est vérifiable.

### Ratios

Les deux ratios sociaux du POC sont gérés : `16:9` (1920×1080) et `9:16`
(1080×1920). Le ratio vient du document ; il peut être surchargé par appel
pour produire les deux exports d'une même production.

## House styles versionnés par workspace

Un *house style* porte les jetons d'identité visuelle (liste blanche :
couleurs, police, tailles, marge). Les styles sont **versionnés** et **isolés
par workspace** ; la version du style entre dans l'empreinte de la
composition, donc dans celle de la rendition.

## Worker de rendu

`RenderService` orchestre la file ; `RenderWorker` prend les jobs en
attente et les rend. Le moteur est injecté comme une fonction
`(composition, ratio) -> octets` : le pod n'embarquant ni Chromium ni
HyperFrames, les tests utilisent un moteur factice, et le conteneur fournit
le CLI réel (`HyperFramesRenderer`).

### États et reprise

```
pending → leased → running → succeeded
                      └────→ failed → (retry) → pending
```

* une **location** à la fois par job (`leased` n'est pas re-louable) ;
  `run` exige que le worker détienne la location : chaque exécution du
  moteur consomme une tentative, `max_attempts` (3 par défaut) n'est pas
  contournable ;
* `run` vérifie que le document fourni a l'empreinte `document_digest` du
  job ; le worker ne prend que les jobs du document qu'il reçoit ;
* `retry` remet un job échoué dans la file ; la reprise ne rend que les
  ratios **sans** rendition publiée ;
* un échec (moteur, document, limite) passe le job en `failed`,
  **reprenable**, jamais bloqué en `leased` ; une location plus vieille que
  `lease_seconds` (1800 s) est expirée par `expire_leases()`, que le worker
  appelle avant chaque prise de job ; un refus du garde-fou de licence échoue
  aussi le job loué ;
* un job terminé (`succeeded`) n'est ni annulable ni passable en échec.

### Limites de ressources

`RenderLimits` borne le rendu : temps maximal (900 s), CPU (3600 s), RAM
(4096 Mo), tentatives (3), location (1800 s).

* **temps** : `HyperFramesRenderer` coupe le CLI au plus tard à
  `max_render_seconds`, avec tout son groupe de processus (Chromium, FFmpeg).
  Ce groupe est aussi arrêté sur Ctrl-C, et sur SIGTERM quand le rendu tourne
  dans le fil principal sans autre gestionnaire. Sur SIGKILL, ou dans un autre
  fil, il survit : le conteneur ou le superviseur doit l'arrêter ;
  le service vérifie aussi le temps écoulé avant et
  après chaque ratio ;
* **CPU** : `RLIMIT_CPU` sur le sous-processus (Linux), puis contrôle du CPU
  mesuré (worker + enfants) contre `max_cpu_seconds` ;
* **RAM** : bornée par la limite mémoire du conteneur (cgroup, kube-ops) ;
  `RLIMIT_AS` n'est pas utilisé (Chromium réserve un espace virtuel bien
  supérieur à sa mémoire réelle). Le pic **propre au job** est contrôlé
  contre `max_ram_mb` : mesure du CLI par `wait4`
  (`HyperFramesRenderer.last_usage`), ou hausse de `ru_maxrss` des enfants
  pendant le job. Un pic d'un job précédent ne fait jamais échouer un job.

CPU et RAM sont contrôlés après chaque ratio et **avant** sa publication :
une rendition publiée n'appartient jamais à un job en échec de limite.
`RLIMIT_CPU` s'applique par sous-processus (un par ratio).

Un dépassement échoue le job, qui reste reprenable.

### Renditions immuables

Une rendition est publiée sous une clé dérivée du workspace, de la production,
du ratio et de l'empreinte du contenu :

```
renders/<workspace>/<production>/<ratio>-<sha256>.mp4
```

* un **rejeu exact** renvoie la rendition existante (même clé, même objet) ;
* un contenu **différent** pour le même ratio est **refusé** : jamais
  d'écrasement d'une rendition déjà publiée ;
* le SHA-256 déclaré est vérifié contre l'empreinte calculée.

## Mesures : temps, CPU/RAM, coût par minute

`RenderMetrics` jointes au résultat du rendu :

| Mesure | Sens |
|---|---|
| `render_ms` | temps de rendu du job |
| `cpu_ms` | temps CPU consommé par le worker **et** ses processus enfants (Chromium, FFmpeg, CLI), via `getrusage(RUSAGE_CHILDREN)` |
| `ram_peak_mb` | pic mémoire du job : mesure `wait4` du CLI, sinon `ru_maxrss` des enfants (borne supérieure) |
| `cost_eur` | coût machine = heures de rendu × prix unitaire horaire |
| `cost_per_minute_eur` | coût machine par **minute de source** rendue |

Le coût est **machine seule** : ni stockage, ni licence du moteur, ni travail
humain. Il sert à comparer deux configurations de rendu, pas à fixer un prix
de vente.

## Limites connues

* **Le rendu réel n'est pas exercé par la CI** : `tests/test_rendu_reel.py`
  est ignoré sans `HYPERFRAMES_BIN`. Il a été exécuté sur des médias
  synthétiques de quelques secondes, pas encore dans le worker conteneurisé,
  ni sur une vidéo longue ou tournée.
* **Le recadrage 9:16 est centré** (`object-fit: cover`) : les bords d'une
  source 16:9 sont coupés, sans suivi du sujet.
* **Les transitions n'ont pas d'effet visible** : leur marqueur est un élément
  vide ; `dissolve`, `wipe` et les autres se lisent comme une coupe franche.
* **`ram_peak_mb` sous-estime la mémoire** : c'est le plus gros processus, pas
  la somme. Mesuré sur un job : 463 Mo déclarés, environ 2,1 Go de RSS cumulé
  (pages partagées comptées plusieurs fois). Seul le cgroup borne la mémoire.
* Le mixage audio (ducking, loudness LUFS) est porté dans la composition
  (gain, fade) mais **pas normalisé** par un encodeur de loudness.
* Le garde-fou de licence refuse les capacités cloud ; il ne remplace pas une
  revue juridique du modèle de distribution.
