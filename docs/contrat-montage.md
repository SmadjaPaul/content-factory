# Contrat de montage (format intermédiaire `edit-document/v1`)

Décision PRD-208 : **le format canonique est un JSON métier versionné**, pas
OpenTimelineIO. Le contrat décrit ci-dessous est indépendant des moteurs de
rendu : l'orchestrateur produit un document, un adaptateur le traduit vers
MakeMyClip ou HyperFrames.

Schéma de référence : `content_factory/schemas/v1/edit-document.schema.json`.
Implémentation : `content_factory/edit.py`.
Exemple : `tests/fixtures/v1/edit-document-5min.json` (vidéo de 5 minutes).

---

## 1. Pourquoi un JSON métier plutôt qu'OpenTimelineIO

OTIO est un excellent modèle de **timeline** (pistes, clips, gaps, transitions,
références média, timecodes fondés sur `RationalTime`). Mais le besoin de la
Content Factory n'est pas la timeline seule : le document doit aussi porter les
sous-titres, les overlays, le ratio social, le rendu attendu, la provenance et
une empreinte reproductible.

| Besoin | Natif dans OTIO | Dans le JSON métier `v1` |
|---|---|---|
| Timeline / pistes / clips / gaps | oui (`Timeline`, `Track`, `Clip`, `Gap`) | idem, en JSON |
| Timecodes image exacts | oui (`RationalTime`, rate/offset) | `timebase.fps` + ms alignés + `HH:MM:SS:FF` |
| Transitions | oui (`Transition`, `LinearTimeWarp`) | `transitions[]` (fondu, coupe, fondu au noir, zoom, wipe) |
| Sous-titres (cues) | **non** : ni schéma ni type de premier plan ; à porter par des `Marker` ou un schéma propriétaire | `tracks[kind=subtitle].cues[]` typés et validés |
| Overlays / texte | **non** : ni type de premier plan (pistes imbriquées ou schéma propriétaire) | `tracks[kind=overlay].elements[]` |
| Ratio social / recadrage | **non** : métadonnée libre | `ratio` + `output.resolution` cohérents (invariant vérifié) |
| Rendu attendu (codec, débit, durée) | **non** : OTIO ne décrit pas la livraison | `output` (conteneur, codecs, résolution, fps, durée, débits) |
| Mixage audio (gain, fades, ducking, LUFS) | **non** : pas de niveaux par clip dans le schéma cœur | `audio.mix[]`, `audio.music_bed`, `audio.loudness_lufs` |
| Provenance et empreinte | **non** : métadonnées libres, pas de garantie de sérialisation stable | `provenance.sources_sha256` + digest SHA-256 canonique |
| Validation par schéma | possible mais exige un schéma d'extension | JSON Schema 2020-12 versionné + fixtures |

**Décision.** Le document canonique est `edit-document/v1` (JSON). OTIO reste un
**format d'échange possible** pour le sous-ensemble « timeline pure » : un
convertisseur `edit-document/v1 ↔ OTIO` est prévu, mais il ne porte que les
informations natives d'OTIO (tracks, clips, timecodes, transitions) et perd les
sous-titres, overlays, mixage, ratio et provenance. Aucun moteur n'est requis
pour écrire ou lire le document ; c'est ce qui permet à l'agent éditorial, à
l'API et au worker de rendu de parler le même langage.

Champ facultatif `correction` : réglages et textes corrigés de
[la correction par messages](correction-par-messages.md). Les moteurs l'ignorent.

Champ facultatif `sans_parole` : montage demandé sans paroles (sources entières, sans sous-titre,
non corrigeable).

Dans `voix_off`, `sous_titres` (facultatif) porte le texte écrit de la voix, en lignes datées depuis son début ([voix-off.md](voix-off.md#sous-titres-de-la-voix)).


Champ facultatif `voix_off` : un WAV de l'espace (nom et SHA-256), son début et sa durée sur la
timeline, et le gain du son du montage pendant la voix ([voix-off.md](voix-off.md)). Seul
l'adaptateur MakeMyClip le rend.

**Règle de versionnage.** `schema_version` vaut `edit-document/v1`. Toute
évolution incompatible crée `edit-document/v2` : les deux versions coexistent,
chaque `EditVersion` retient la version de schéma de son document, et le
digest est calculé sur le document complet (version de schéma comprise).

---

## 2. Structure du document

```jsonc
{
  "schema_version": "edit-document/v1",
  "production_id": "prod_…",
  "edit_sequence_id": "seq_…",
  "timebase": {"fps": 30, "unit": "ms"},
  "duration_ms": 300000,
  "ratio": {"name": "9:16", "width": 1080, "height": 1920},
  "sources": [ … ],          // référence d'objet + sha256, jamais le binaire
  "tracks": [ … ],           // video | audio | subtitle | overlay
  "transitions": [ … ],
  "audio": { "mix": [ … ], "music_bed": { … }, "loudness_lufs": -14.0 },
  "subtitles": { "primary": "fr-FR", "burn_in": false, "style_ref": "default" },
  "provenance": { "sources_sha256": { … }, "prepared_by": "…", "prepared_at": "…" },
  "output": { "container": "mp4", "video_codec": "h264", "audio_codec": "aac",
              "resolution": { "width": 1080, "height": 1920 }, "fps": 30,
              "duration_ms": 300000, "video_bitrate_kbps": 6000,
              "audio_bitrate_kbps": 192 }
}
```

### Sources

Une source est un **média référencé**, jamais un média embarqué :

```json
{
  "id": "src-cam-a",
  "media_asset_id": "asset_…",
  "sha256": "a943e6…",
  "object_ref": {"bucket": "cf-originals", "key": "originals/ws_…/asset_…/cam-a-slot-3.mov"},
  "duration_ms": 312000,
  "width": 1920, "height": 1080, "fps": 30, "kind": "camera"
}
```

`object_ref` est obligatoire : la base ne contient que des métadonnées, des
empreintes et des références vers le stockage objet (R2/ZFS).

### Pistes et clips

Une piste est `video`, `audio`, `subtitle` ou `overlay`. Les pistes vidéo et
audio portent des **clips** ; une clip décrit un extrait de source et sa place
sur la timeline :

```json
{
  "id": "clip-1",
  "source_id": "src-cam-a",
  "in_ms": 0, "out_ms": 128400,          // bornes source
  "in_timecode": "00:00:00:00", "out_timecode": "00:02:08:12",
  "start_ms": 0,                          // position sur la timeline
  "speed": 1.0, "enabled": true
}
```

`pause_avant_ms` (facultatif) tient la première image du clip avant qu'il joue : un intervalle de cette
durée précède `start_ms` sur la timeline. Il est aligné sur l'image et ne chevauche pas le clip précédent.

Les millisecondes sont l'unité canonique ; les timecodes `HH:MM:SS:FF` sont la
forme lisible et doivent **concorder** avec les millisecondes (invariant
vérifié). La piste sous-titres porte des `cues` (`index`, `in_ms`, `out_ms`,
`text`, `speaker`, `words`), la piste overlay des `elements` (`id`, `kind`,
`text`, `position` normalisée, `style`, `start_ms`, `end_ms`).

---

## 3. Invariants vérifiés par le code

`content_factory.edit.validate_edit_document()` contrôle ces règles ; un
document non conforme ne peut pas être déposé en `EditVersion`.

1. **Version de schéma** : `schema_version` vaut `edit-document/v1`.
2. **Alignement image** : toute durée est un multiple d'une image
   (`durée × fps` multiple de 1000). À 30 fps, une durée est donc un multiple
   de 100 ms. C'est la condition de reproductibilité d'un rendu image par
   image.
3. **Cohérence timecode** : `in_timecode`/`out_timecode` correspondent
   exactement à `in_ms`/`out_ms`.
4. **Bornes** : `out_ms > in_ms`, `out_ms ≤ durée de la source`,
   `start_ms + durée du clip ≤ duration_ms`.
5. **Chevauchements** : deux clips d'une même piste ne se chevauchent que par
   une **transition déclarée**, et la durée de la transition doit être égale
   au chevauchement réel (400 ms de fondu ⇒ 400 ms de recouvrement).
6. **Sous-titres** : cues non chevauchants, dans la durée du document, alignés
   sur une image.
7. **Sources** : `object_ref.bucket`/`object_ref.key` obligatoires, `sha256`
   hexadécimal obligatoire, `provenance.sources_sha256` cohérent avec les
   sources.
8. **Rendu** : `output.resolution` doit correspondre à `ratio`,
   `output.fps` à `timebase.fps`, `output.duration_ms` à `duration_ms`.
9. **Mixage** : chaque entrée de `audio.mix` référence un clip existant ;
   `audio.music_bed.source_id` référence une source existante.

---

## 4. Immuabilité et reproductibilité

Une `EditVersion` est **immuable** :

* elle stocke le document (`document`) tel que validé par le schéma, jamais une
  référence mutable : le dépôt est **append-only**, le stockage refuse
  d'écraser un identifiant de version déjà présent ;
* le `digest` est le SHA-256 de la **forme canonique** de ce document
  (`content_factory.canonical.digest`) ;
* le digest est recalculé à chaque dépôt : une version dont le digest ne
  correspond pas au document est un document falsifié, à rejouer depuis sa
  forme canonique ;
* le dépôt d'une nouvelle version n'écrit jamais sur la précédente : chaque
  version a son numéro, son parent (`parent_version_id`) et son propre digest.

La forme canonique est stable : clés triées, séparateurs compacts, UTF-8, pas
de `NaN`. Deux documents au même contenu ont donc **la même empreinte**, sur
n'importe quelle machine et quel moteur. C'est ce qui permet de rejouer un
rendu, de comparer deux versions et de tracer ce qui a été approuvé.

---

## 5. Mapping vers MakeMyClip

MakeMyClip (`MakeMyClip/editor`, MIT) est un éditeur vidéo piloté par agents
(CLI + MCP) dont le rendu est assuré par FFmpeg ; l'état est non destructif
(`composition.json` porte les montages assemblés, `session.json` le journal
d'opérations).

| Élément du contrat | Traduction MakeMyClip | Statut |
|---|---|---|
| `sources[]` | `ingest` du média puis média référencé dans `composition.json` | natif |
| clip `in_ms`/`out_ms` | découpe (`trim`, `split`) de la source, puis position sur la timeline | natif |
| clip `start_ms` | position du clip sur la timeline | natif |
| `transitions[]` | outil `transition` (une douzaine de types) | natif, avec table de correspondance |
| piste `subtitle` | `captions` / `add_captions` (style, police, couleur, mots par ligne) | natif, sortie SRT possible |
| piste `overlay` | `add_text`, `add_title_card`, `overlay` | natif, **position en pixels** (notre position normalisée est convertie avec `output.resolution`) |
| `ratio` | `reframe --target 9:16` (+ `--fit`, `--x`, `--y`, `--scale`) | natif, ratios limités à 9:16, 1:1, 4:5, 16:9 |
| `audio.loudness_lufs` | `loudness` (cible LUFS, typiquement -14 ou -16) | natif |
| `output` | `render` en MP4 (H.264 / AAC 192 kbps) | natif, **débit vidéo non exposé** |
| `audio.mix[]` (gain, fades) + `music_bed` (ducking) | **non pris en charge** : MakeMyClip ne fait pas de mixage audio multi-pistes avec effets | **limite** : à aplatir en une piste ou pré-mixer hors moteur |
| L/J cuts, chroma key, stabilisation, zoom presets | notions propres à l'outil, absentes du contrat `v1` | hors contrat |
| export FCPXML/FCP7 | ne conserve ni vitesse, ni réglage couleur, ni chroma key, ni recadrage/zoom, ni fond flou | **limite** : l'export éditeur n'est pas un substitut au rendu MP4 |

**Limites explicites.**

* Le mixage multi-pistes avec effets n'est pas un usage visé par MakeMyClip :
  notre `audio.mix` est informatif pour ce moteur, l'implémentation de référence
  devra pré-mixer (FFmpeg) avant de lui passer les pistes.
* Les overlays MakeMyClip sont positionnés en pixels et ne suivent pas un
  recadrage ultérieur : l'adaptateur calcule la position à partir de
  `output.resolution` et assume que le recadrage est fait avant.
* L'état MakeMyClip étant un journal d'opérations (`session.json`), la
  **reproduction** se fait depuis notre document, pas depuis son historique :
  l'adaptateur rejoue les opérations dans l'ordre.

## 6. Mapping vers HyperFrames

HyperFrames (`heygen-com/hyperframes`) rend une composition HTML/CSS/JS en MP4
de façon déterministe ; le temps d'une image est `floor(temps × fps)` et le
CLI expose `preview`, `check`, `snapshot` et `render`, la résolution et la
cadence étant des paramètres de configuration.

| Élément du contrat | Traduction HyperFrames | Statut |
|---|---|---|
| `timebase.fps` + `duration_ms` | cadence et durée de rendu ; `frame = floor(temps × fps)` ⇒ nos durées alignées sur une image sont directement exploitables | natif |
| `ratio` / `output.resolution` | résolution de rendu + CSS du cadre | natif |
| clip `in_ms`/`out_ms` | élément `<video>` (URL signée vers le stockage objet) piloté par `currentTime` sur la timeline GSAP/CSS | natif |
| piste `audio` | élément `<audio>` + nœud de gain Web Audio | natif pour le gain, **limité** pour un mixage type DAW |
| piste `subtitle` | éléments DOM positionnés par cue (gravé) ou export SRT en sidecar | natif |
| piste `overlay` | éléments DOM (position normalisée → pourcentage CSS) | natif |
| `transitions[]` | transitions CSS/GSAP (fondu d'opacité, coupe, zoom) | natif, correspondance à écrire |
| `output` (codecs, débits) | paramètre de rendu du CLI | partiel : les codecs sont imposés par le moteur, notre `output` décrit la cible |
| mixage multi-pistes avec effets, colorimétrie, filtres vidéo | non pris en charge nativement | **limite** |
| polices | le rendu passe par un navigateur : une police absente retombe sur une substitute | **limite** : embarquer les polices ou accepter le fallback |

**Limites explicites.**

* HyperFrames rend une *scène HTML* : notre document n'est pas exécutable, il
  doit être traduit en HTML + timeline. L'adaptateur est responsable de la
  traduction des positions normalisées (pourcentage CSS) et des timecodes
  (secondes, images).
* Le média est décodé par le navigateur : les codecs lisibles dépendent du
  navigateur de rendu.
* Le contrat ne décrit pas d'effets ni de colorimétrie : ces notions restent
  hors `v1`.

**Hypothèses à confirmer au POC (PRD-207)** : noms exacts des options CLI
(`render`, `--fps`, résolution), comportement du rendu multi-pistes audio et
gestion des timecodes image dans les timelines CSS/GSAP. Le contrat ne dépend
pas de ces détails : seule la table de correspondance doit être ajustée.

---

## 7. Ce que le contrat ne couvre pas (v1)

* Mixage audio de type DAW (EQ, compression, effets par piste) ;
* Colorimétrie, filtres et transitions non listées dans `TRANSITION_TYPES` ;
* Animation d'overlays dans le temps (les overlays ont une plage, pas de keyframes) ;
* Chapitrage multiple (`chapters`), publication multi-cibles dans le document ;
* Formats de projet d'éditeur (FCPXML, Premiere) : ce sont des sorties, pas des
  entrées du contrat.
