# Pipeline d'analyse — socle (PLT-996)

Première tranche de PLT-871 : un rush **déjà ingéré** produit un rapport
technique et un index de segments persistés, sans WhisperX ni PySceneDetect
(tranches 2 et 3).

| Module | Rôle |
|---|---|
| `content_factory/analysis.py` | Contrat d'analyse versionné, port `Analyzer`, service, index de segments. |
| `content_factory/schemas/v1/analysis.schema.json` | Schéma `analysis/v1` : `TechnicalReport`, `Segment`, `AnalysisJob`. |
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
  snake_case).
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
`source`) : le service attribue l'identité, l'`analysis_id` et rattache chaque
segment à l'**asset original** (remontée de `parent_asset_id`, donc un proxy
analyse le rush d'origine). `TechnicalAnalyzer` (`ffprobe/v1`) est l'analyseur
de cette tranche : rapport seul, aucun segment. Les tranches 2 et 3
implémenteront `whisperx/v1` (parole) et `scenes/v1` (plans PySceneDetect).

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
   `lease_seconds` (3600 s par défaut) n'est pas dépassé ;
5. une **version d'analyseur différente** crée une nouvelle analyse du même
   asset (les rapports cohabitent).

## Index de segments et cloisonnement

- `report_for(asset_id, workspace_id=…)` : rapport de la dernière analyse
  réussie (filtrable par `analyzer_version`).
- `segments_for(asset_id, workspace_id=…)` : segments triés par début.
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

## Concurrence

Un seul essai détient un job à la fois.

- **Réservation atomique** : l'identifiant du job est déterministe. Le premier
  lancement utilise `insert_if_absent`, une reprise utilise `update_if` (mise à
  jour conditionnelle). Le perdant reçoit `ConflictError`, ou le job déjà réussi.
- **Jeton** : `attempts` ne fait que croître. Un essai écrit seulement si le job
  est encore `running` avec son numéro d'essai.
- **Publication tout ou rien** : rapport, segments et état `succeeded` sont
  écrits dans une seule transaction. Un essai en échec ou dépossédé ne publie
  rien ; il n'y a donc rien à compenser ni à effacer.
- **Délai** : un job `running` depuis `lease_seconds` ou plus (processus mort)
  est repris par le prochain appel d'`analyze`. S'il était au dernier essai, cet
  appel le passe en `failed` avec l'erreur « interrompu ». Le délai n'est pas
  renouvelé pendant l'analyse : il doit dépasser la plus longue analyse, et les
  horloges des workers doivent être synchronisées.
- **Trace** : un échec impossible à enregistrer est journalisé et ajouté en note
  à l'erreur d'origine.

## Hors périmètre

Transcription, détection de scènes, benchmark, déploiement.
