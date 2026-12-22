# Pipeline d'analyse — socle (PLT-996), scènes (PLT-998), parole (PLT-999)

Tranches 1 à 3 de PLT-871 : un rush **déjà ingéré** produit un rapport
technique et un index de segments persistés : scènes détectées par
PySceneDetect, parole transcrite par WhisperX.

| Module | Rôle |
|---|---|
| `content_factory/analysis.py` | Contrat d'analyse versionné, port `Analyzer`, service, index de segments. |
| `content_factory/scenes.py` | Analyseur `scenes/v1` : détection de scènes avec PySceneDetect (optionnel). |
| `content_factory/transcription.py` | Analyseur `whisperx/v1` : transcription avec WhisperX (optionnel), diarisation sur demande. |
| `content_factory/benchmark.py` | Benchmark CPU de la transcription. |
| `content_factory/schemas/v1/analysis.schema.json` | Schéma `analysis/v1` : `TechnicalReport`, `Segment`, `AnalysisJob`, et export `TimecodeExport`. |
| `content_factory/media.py` | `FfmpegToolchain.probe` : seule source du rapport technique. |

## Contrat versionné (`analysis/v1`)

- **`TechnicalReport`** : `id`, `schema_version`, `workspace_id`, `asset_id`
  (asset analysé), `original_asset_id` (rush d'origine), `analyzer_version`,
  `duration_ms`, `codec`, `width`, `height`, `fps`, `container`,
  `produced_at`. Il est construit par `TechnicalReport.from_media(info, …)`
  depuis les `MediaInfo` de `FfmpegToolchain.probe` : FFprobe n'est pas
  réécrit et aucun octet média n'entre en base.
- **`Segment`** : `id`, `workspace_id`, `original_asset_id`, `asset_id`,
  `analysis_id`, `analyzer_version`, `start_ms`, `end_ms`, `source`
  (source de détection : `speech`, `scene`, `silence`, `manual`, extensible en
  snake_case), et pour la parole `text`, `speaker` et `words` (sinon `null`,
  `null` et liste vide).
- **`AnalysisJob`** : `id`, `workspace_id`, `asset_id`, `original_asset_id`,
  `analyzer_version`, `state` (`pending`, `running`, `succeeded`, `failed`),
  `attempts`, `max_attempts`, `error`, `report_id`, `segment_count`,
  `created_at`, `updated_at`.

Chaque document est validé contre le schéma **avant** persistance : un
analyseur qui produit hors contrat échoue sans rien publier.

## Port d'analyseur

```python
class Analyzer(Protocol):
    version: str
    def analyze(self, path: Path, report: TechnicalReport) -> Iterable[SegmentDraft]: ...
```

Un analyseur ne produit que des `SegmentDraft` (`start_ms`, `end_ms`,
`source`, et pour la parole `text`, `speaker`, `words`) : le service attribue l'identité, l'`analysis_id` et rattache chaque
segment à l'**asset original** (remontée de `parent_asset_id`, donc un proxy
analyse le rush d'origine). `TechnicalAnalyzer` (`ffprobe/v1`) est l'analyseur
par défaut : rapport seul, aucun segment. `SceneAnalyzer` (`scenes/v1`) détecte
les scènes, `WhisperXAnalyzer` (`whisperx/v1`) transcrit la parole.

## Détection de scènes (`scenes/v1`)

```python
service.analyze(asset_id, workspace_id=…, analyzer=SceneAnalyzer())
```

- **Résultat** : des segments `scene` contigus, bornés par la durée du rapport.
  Un média sans coupe donne une seule scène. Une vidéo illisible est un échec visible.
- **Réglages fixes** : `ContentDetector`, seuil 27, scène de 0,6 s au moins.
- **Dépendance optionnelle** : `pip install '.[scenes]'`. Si elle est absente ou à
  une autre version, `SceneAnalyzer()` lève `DependencyMissing` avant tout job :
  aucune tentative n'est consommée.
- **Changer une version ou un réglage** (PR Renovate comprise) : changer aussi
  `PYSCENEDETECT_VERSION` si besoin, et passer à `scenes/v2`. Sinon les anciens
  résultats sont renvoyés comme s'ils étaient à jour.

Limites : seules les coupes franches sont détectées, pas les fondus. Un fichier
tronqué peut être décodé en partie sans erreur ; la dernière scène finit alors
avant `duration_ms`.

Licences, vérifiées le 22/12/2026 dans les paquets installés :

| Paquet | Licence |
|---|---|
| `scenedetect-headless` 0.7.4 (variante officielle sans interface graphique) | BSD-3-Clause |
| `opencv-python-headless` 5.1.0.95 | Apache-2.0 ; le binaire embarque FFmpeg (voir `LICENSE-3RD-PARTY.txt`) |

Une distribution du produit avec ces binaires demande de joindre leurs avis de licence.

## Transcription (`whisperx/v1`, `whisperx/v2`)

```python
service.analyze(asset_id, workspace_id=…, analyzer=WhisperXAnalyzer())
```

- **Résultat** : un segment `speech` par phrase, avec `text` et `words` (`text`,
  `start_ms`, `end_ms`, `score`). Un mot que WhisperX n'a pas pu aligner reste dans
  `text` et manque dans `words`. Un rush sans parole donne zéro segment ; un rush
  sans piste audio est un échec visible.
- **Réglages fixes** : CPU, `int8`, modèle `small`, lots de 8. Aucun GPU requis.
- **Langues** : français et anglais, détectées sur les 30 premières secondes. Une
  autre langue est un échec visible, sans texte publié.
- **Dépendance optionnelle** : `pip install '.[whisperx]'` et le binaire `ffmpeg`. Si
  la dépendance, un modèle ou les données NLTK manquent, `WhisperXAnalyzer()` lève
  `DependencyMissing` avant tout job. Un modèle téléchargé en partie ou un binaire
  `ffmpeg` absent donne la même erreur.
- **Chargement** : tous les modèles, les deux langues d'alignement comprises, sont
  chargés par `WhisperXAnalyzer()`. Construire l'analyseur une fois par processus et le
  réutiliser. La mémoire tient donc les deux modèles d'alignement (occupation : NOT_TESTED).
- **Aucun téléchargement ni mesure d'usage** : les modèles sont lus dans le cache
  local, et la télémétrie de `pyannote.audio`, active par défaut, est coupée.
- **Changer une version, un modèle ou un réglage** (PR Renovate comprise) : passer à
  `whisperx/v3` et `whisperx/v4`, pour la même raison que `scenes/v2`.

Préparer une machine (environ 3 Go ; jamais dans la CI) :

```bash
hf download Systran/faster-whisper-small --revision 536b0662742c02347bc0e980a01041f333bce120
hf download jonatasgrosman/wav2vec2-large-xlsr-53-french --revision 7c79e105a6525d38e1e69f640b974b4a679723cc \
  --include config.json preprocessor_config.json special_tokens_map.json vocab.json pytorch_model.bin
hf download jonatasgrosman/wav2vec2-large-xlsr-53-english --revision 569a6236e92bd5f7652a0420bfe9bb94c5664080 \
  --include config.json preprocessor_config.json special_tokens_map.json vocab.json model.safetensors
python3 -m nltk.downloader punkt_tab
```

### Diarisation (désactivée par défaut)

`WhisperXAnalyzer(diarisation=True)` ajoute `speaker` (locuteur dominant de la phrase)
et produit `whisperx/v2`. L'index garde la dernière des deux analyses, sans doublon.

Le modèle est à accès contrôlé : le titulaire du compte Hugging Face doit accepter
lui-même ses conditions, puis le télécharger avec son jeton. Sans ce modèle,
`diarisation=True` lève `DependencyMissing`. Le code ne lit et ne demande aucun jeton.

```bash
hf download pyannote/speaker-diarization-community-1 --revision 3533c8cf8e369892e6b79ff1bf80f7b0286a54ee
```

### Licences

Relevées le 22/12/2026 dans les dépôts et les fiches des modèles (paquets non installés) :

| Élément | Licence |
|---|---|
| `whisperx` 3.8.6 | BSD-2-Clause |
| `faster-whisper`, `ctranslate2`, `pyannote-audio` | MIT |
| `transformers` | Apache-2.0 |
| `torch`, `torchaudio` | BSD-3-Clause, avec des composants tiers |
| Modèle de parole `faster-whisper-small` | MIT |
| Modèles d'alignement français et anglais | Apache-2.0 |
| Modèle de diarisation | CC BY 4.0 (attribution), accès contrôlé |
| Modèle de détection de parole, inclus dans `whisperx` | non précisée dans le paquet : à vérifier avant toute distribution |
| Données NLTK `punkt_tab` | non déclarée : à vérifier avant toute distribution |

Le modèle français par défaut de WhisperX (`VOXPOPULI_ASR_BASE_10K_FR`) est sous
CC BY-NC 4.0, donc sans usage commercial : il n'est pas utilisé.

### Benchmark CPU

```bash
say -v Thomas -o synthese.aiff "Texte de test…"   # ou espeak-ng ; jamais un rush réel
python3 -m content_factory.benchmark synthese.aiff --cout-horaire 0.05
```

Le résultat JSON donne la durée de chargement (tous les modèles), la durée de transcription (au total et
par minute de média), le pic de mémoire et le coût par minute (`null` sans tarif).

Mesures : **NOT_TESTED**. Ni WhisperX ni ses modèles n'ont été installés pour cette
tranche. La transcription d'un rush de 5 minutes et le benchmark relèvent de PLT-871.

## Export des timecodes (`timecodes/v1`)

`export_timecodes(asset_id, workspace_id=…, analyzer_version="scenes/v1")` renvoie
un document JSON, validé contre `TimecodeExport` :

```json
{
  "schema_version": "timecodes/v1",
  "workspace_id": "…", "original_asset_id": "…", "asset_id": "…",
  "analysis_id": "analysis_…", "analyzer_version": "scenes/v1",
  "segments": [
    {"index": 1, "segment_id": "segment_…", "source": "scene",
     "start_ms": 0, "end_ms": 1000, "start": "00:00:00.000", "end": "00:00:01.000"}
  ]
}
```

- `start` et `end` sont au format `HH:MM:SS.mmm` : temps écoulé depuis le début du
  média, pas un timecode SMPTE (aucun numéro d'image, aucune cadence).
- Le texte et les mots ne sont pas exportés : les lire avec `segments_for`.
- `start_ms` et `end_ms` font foi. `end` est exclu.
- Un asset sans analyse réussie de cette version lève `NotFound`.

## Jobs idempotents et reprises bornées

`AnalysisService.analyze(asset_id, workspace_id=…, analyzer=…)` est la seule
porte d'entrée :

1. clé du job = `(workspace_id, asset_id, analyzer.version)` ;
2. job **réussi** pour cette clé : renvoyé tel quel, sans nouvel appel à
   FFprobe ni nouvelle ligne (idempotence) ;
3. job **échoué** : état `failed` + `error` visibles (`job`, `jobs`), rejouable
   tant que `attempts < max_attempts` (3 par défaut, `ConflictError`
   au-delà) ; aucun rapport ni segment n'est publié par un essai en échec ;
4. job **en cours** : `ConflictError`, sans travail lancé, tant que le délai
   `lease_seconds` (3600 s par défaut) n'est pas dépassé ; l'essai le renouvelle ;
5. une **version d'analyseur différente** crée une nouvelle analyse du même
   asset (les rapports cohabitent).

## Index de segments et cloisonnement

- `report_for(asset_id, workspace_id=…)` : rapport de la dernière analyse
  réussie (filtrable par `analyzer_version`).
- `segments_for(asset_id, workspace_id=…)` : segments triés par début. Sans
  `analyzer_version`, réunit la dernière analyse réussie de chaque analyseur
  (`scenes`, `whisperx`…) : un analyseur ne masque pas les autres.
- `segments_between(asset_id, workspace_id=…, start_ms, end_ms)` : segments qui
  recouvrent `[start_ms, end_ms[`.
- `job(job_id, workspace_id=…)` et `jobs(workspace_id=…, asset_id=…)`.

Toute lecture ou analyse d'un asset d'un autre workspace lève
`PermissionDenied` ; les listes ne renvoient jamais de ligne d'un autre
workspace.

## Persistance (PostgreSQL)

`content_factory/schema.sql` décrit les trois tables du pipeline :

| Table | Contenu |
|---|---|
| `analysis_reports` | Le rapport technique d'une analyse réussie. |
| `analysis_jobs` | Un job par `(workspace_id, asset_id, analyzer_version)` (contrainte `UNIQUE`). |
| `analysis_segments` | Les segments indexés, rattachés à leur job (`analysis_id`). |

Les identifiants produits par l'analyse (`analysis_<hex>`, `report_<hex>`,
`segment_<hex>`) ne sont pas des `uuid` : la clé primaire de ces tables est
donc `text`, comme `report_id` et `analysis_id`. Seules des métadonnées sont
stockées, jamais d'octets média.

**Changement du contrat avec la parole (PLT-999)** : `text`, `speaker` et `words`
deviennent obligatoires dans `Segment` (`analysis/v1`). Un document `Segment` produit
avant ce changement n'est plus conforme. `schema.sql` ne crée que des bases neuves et
aucune migration automatique n'est fournie. Une base déjà créée se migre en deux temps.

1. **Avant** le déploiement du code, ajouter les colonnes. Le `DEFAULT` de `words` est
   nécessaire : l'ancien code insère des segments sans cette colonne.

   ```sql
   ALTER TABLE analysis_segments
       ADD COLUMN text text, ADD COLUMN speaker text,
       ADD COLUMN words jsonb NOT NULL DEFAULT '[]'::jsonb;
   ```

2. **Après** le déploiement, quand aucun processus n'exécute plus l'ancien code et qu'un
   retour arrière est exclu, retirer le `DEFAULT` pour retrouver `schema.sql`. Plus tôt,
   chaque segment écrit par l'ancien code serait refusé (`NOT NULL`).

   ```sql
   ALTER TABLE analysis_segments ALTER COLUMN words DROP DEFAULT;
   ```

**Rétention** : `purge_deleted_assets()` vide `text`, `speaker` et `words` des segments
de l'asset purgé et de ses dérivés directs ; les timecodes restent. Une analyse encore en cours pendant
la purge peut publier son texte après elle : ce cas n'est pas couvert.

## Concurrence

Un seul essai détient un job à la fois.

- **Réservation atomique** : l'identifiant du job est déterministe. Le premier
  lancement utilise `insert_if_absent`, une reprise utilise `update_if` (mise à
  jour conditionnelle). Le perdant reçoit `ConflictError`, ou le job déjà réussi.
- **Jeton** : `attempts` ne fait que croître. Un essai écrit seulement si le job
  est encore `running` avec son numéro d'essai. Une reprise exige aussi que `updated_at`
  n'ait pas changé depuis sa lecture : elle ne prend pas un job renouvelé entre-temps.
- **Publication tout ou rien** : rapport, segments et état `succeeded` sont
  écrits dans une seule transaction. Un essai en échec ou dépossédé ne publie
  rien ; il n'y a donc rien à compenser ni à effacer.
- **Délai** : l'essai renouvelle sa réservation (`updated_at`) trois fois par
  `lease_seconds`, dans un fil séparé. Une analyse plus longue que le délai garde
  donc son job. Un job sans renouvellement depuis `lease_seconds` (processus mort)
  est repris par le prochain appel d'`analyze`. S'il était au dernier essai, cet
  appel le passe en `failed` avec l'erreur « interrompu ». Les
  horloges des workers doivent être synchronisées.
- **Limite** : un analyseur bloqué dans un processus vivant garde son job. Aucune
  durée maximale n'est imposée ici ; arrêter le processus libère le job après le délai.
- **Trace** : un échec impossible à enregistrer est journalisé et ajouté en note
  à l'erreur d'origine.

## Hors périmètre

Téléchargement des modèles, résultats de benchmark, déploiement.
