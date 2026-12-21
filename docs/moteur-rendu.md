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
| graphique | `<svg class="chart-svg" data-chart-id=…>` (barres ou courbe) |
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

Un *house style* porte les jetons d'identité visuelle (couleur d'accent,
fond, typographie, tailles, marge de sécurité). Les styles sont **versionnés**
et **isolés par workspace** : publier un style en crée une nouvelle version,
l'ancienne reste consultable, et un style publié dans un workspace n'est
jamais visible dans un autre.

La version du style est inscrite dans la composition et dans l'empreinte :
un rendu publié avec la version 2 du style ne peut pas être confondu avec un
rendu de la version 1.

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
  `max_render_seconds` ; le service vérifie aussi le temps écoulé avant et
  après chaque ratio ;
* **CPU** : `RLIMIT_CPU` sur le sous-processus (Linux), puis contrôle du CPU
  mesuré (worker + enfants) contre `max_cpu_seconds` ;
* **RAM** : bornée par la limite mémoire du conteneur (cgroup, kube-ops) ;
  `RLIMIT_AS` n'est pas utilisé (Chromium réserve un espace virtuel bien
  supérieur à sa mémoire réelle). Le pic **propre au job** est contrôlé
  contre `max_ram_mb` : mesure exacte du CLI par `wait4`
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

## Reprendre un rendu

1. le job échoue (moteur, temps dépassé, média introuvable) → état `failed` ;
2. `service.retry(job_id)` → retour en `pending` si des tentatives restent ;
3. `service.lease(job_id, worker=…)` puis `service.run(…)` → nouveau rendu ;
4. seuls les ratios manquants sont rendus ; les renditions déjà publiées
   sont **immuables** et restent attachées au job.

## Limites connues

* **Aucun rendu réel n'a été exécuté dans ce dépôt** : le pod n'embarque ni
  Chromium, ni FFmpeg, ni le CLI HyperFrames, et le dépôt n'installe aucune
  dépendance. Les tests couvrent la logique (file, limites, publication,
  mesures, déterministe de la composition) avec un moteur factice. La
  validation **visuelle** des exports 16:9 et 9:16 reste à faire sur le
  worker conteneurisé.
* Les transitions sont des fondus CSS simples ; pas de motion design avancé.
* Le mixage audio (ducking, loudness LUFS) est porté dans la composition
  (gain, fade) mais **pas normalisé** par un encodeur de loudness.
* Le garde-fou de licence refuse les capacités cloud ; il ne remplace pas une
  revue juridique du modèle de distribution.
