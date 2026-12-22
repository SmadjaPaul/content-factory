# Ingestion média (PLT-870)

Contrat d'ingestion des rushes pour Content Factory : upload direct vers le stockage objet,
originals immuables vérifiés par SHA-256, proxies et vignettes dérivés, traçabilité de la
provenance, cloisonnement par workspace et import Immich strictement opt-in.

Ce document décrit le lot PLT-870 (socle de domaine, ports et adaptateurs). L'API HTTP et
l'OIDC arrivent avec PLT-871 à PLT-873.

## Principes non négociables

1. **Aucun média binaire dans PostgreSQL.** La base ne contient que des métadonnées et des
   références d'objets (bucket + clé). La fonction `assert_metadata_only` rejette toute
   valeur `bytes`/`bytearray`/`memoryview` avant écriture, et le schéma SQL ne comporte
   aucune colonne `bytea` ou `blob`.
2. **Originaux immuables.** Un original n'est jamais réécrit ; il est remplacé, supprimé, ou
   purgé après rétention. Le SHA-256 et la provenance sont conservés même après purge des
   octets.
3. **Immich est opt-in.** Aucun import sans album ou asset choisi explicitement, sans
   confirmation humaine explicite. Le port `ImmichClient` n'expose aucun listage global.
4. **Cloisonnement par workspace.** Un acteur ne lit ni n'écrit dans un workspace dont il
   n'est pas membre.

## Architecture (ports et adaptateurs)

| Port (protocole)        | Adaptateur fourni            | Adaptateur à venir                    |
|-------------------------|------------------------------|---------------------------------------|
| `ObjectStore`           | `LocalObjectStore` (disque)  | R2 / ZFS (`boto3`)                     |
| `MetadataStore`         | `MemoryMetadataStore`        | `PostgresMetadataStore` (psycopg 3)    |
| `ImmichClient`          | `FakeImmichClient` (tests)   | client HTTP Immich                    |
| outil média             | `FfmpegToolchain` (ffmpeg)   | idem (binaire)                        |

Le code de domaine (`content_factory/ingestion.py`, `immich.py`, `retention.py`) ne connaît
que les protocoles : le stockage local, la base en mémoire et les faux clients servent aux
tests sans aucune dépendance externe.

## Flux d'ingestion

1. `begin_upload(actor, workspace_id, filename, declared_size, ...)` : vérifie la permission
   `asset.upload`, ouvre une session d'upload (`upload_sessions`) et renvoie la taille de
   partie conseillée (`CF_UPLOAD_PART_SIZE`, 8 Mio par défaut).
2. `upload_part(actor, session_id, part_number, data)` : écrit la partie dans le préfixe
   temporaire `tmp/<session>/part-<n>` et journalise sa taille. L'opération est **idempotente** :
   renvoyer la même partie après un échec réseau écrase la partie et met à jour le total
   reçu, ce qui permet la reprise.
3. `complete_upload(actor, session_id, sha256=...)` :
   - refuse une session sans partie, avec des parties manquantes ou une taille reçue
     différente de la taille déclarée ;
   - recompose les parties dans l'objet original, **recalcule le SHA-256 côté serveur** et le
     compare au hash déclaré : en cas d'écart, l'objet est supprimé, la session passe en
     `failed` et une `IntegrityError` est levée ;
   - analyse le média (`ffprobe`), produit un proxy et une vignette (`ffmpeg`) ;
   - enregistre l'original puis ses enfants (proxy, vignette) avec la provenance.
4. `abort_upload(actor, session_id)` : supprime les parties temporaires et passe la session
   en `aborted`.

## Clés d'objets et séparation des usages

```
originals/<workspace>/<asset>/<filename>     original immuable
proxies/<workspace>/<asset>/proxy.mp4         média de travail
thumbnails/<workspace>/<asset>/thumb.jpg      vignette
renders/<workspace>/<asset>/<filename>       rendus de montage (PRD-208)
tmp/<session>/part-<n>                       parties d'upload, purgées
```

Les noms de fichiers sont assainis (`safe_name`) : ni séparateur de chemin ni `..` ne
survit, ce qui interdit la traversée de répertoire.

## Métadonnées conservées

Pour chaque asset : identifiant, workspace, production, type (`original` / `proxy` /
`thumbnail`), nom, bucket, clé d'objet, SHA-256, taille, type MIME, durée, codec,
dimensions, statut, provenance (JSON), parent, session d'origine, acteur, horodatages de
création, suppression et purge.

La provenance porte la source (`upload-direct` ou `immich`), l'acteur, le nom de fichier, le
hash déclaré, le nombre de parties et la session d'upload ; pour un import Immich, elle
ajoute `immich_asset_id`, `immich_album_id` et `immich_batch_id`.

## Habilitations

Les appartenances sont lues dans `workspace_members` (sujet OIDC, rôle). Les rôles donnent :

| Rôle     | Permissions                                                        |
|----------|--------------------------------------------------------------------|
| `viewer` | `workspace.read`, `asset.read`                                      |
| `editor` | + `asset.upload`, `asset.delete`                                    |
| `admin`  | + `immich.import`                                                   |

Toute opération d'ingestion commence par un contrôle de permission **et** de workspace ;
lister les assets filtre sur le workspace de l'acteur, une production doit appartenir à un
workspace de l'acteur (`assert_production`).

## Lecture : URL signées

`signed_url(actor, asset_id, purpose)` renvoie une URL signée HMAC-SHA256 valable
`CF_URL_TTL_SECONDS` (900 s par défaut) : charge utile (asset, workspace, usage, échéance)
encodée en base64, signature vérifiée par `hmac.compare_digest`, expiration contrôlée à la
vérification. La clé de signature (`CF_SIGNING_SECRET`) doit faire au moins 32 octets.

## Suppression contrôlée et rétention

`delete_asset(actor, asset_id, reason=...)` exige un motif, marque l'asset et ses enfants
`deleted` (avec `deleted_by` dans la provenance) sans toucher aux octets.

`RetentionService` applique ensuite la politique :

- `purge_temporaries()` : supprime les objets `tmp/` plus vieux que
  `CF_TEMP_RETENTION_HOURS` (24 h) et passe en `aborted` les sessions d'upload mortes ;
- `purge_deleted_assets()` : supprime les octets des assets `deleted` plus vieux que
  `CF_DELETED_ASSET_RETENTION_DAYS` (30 jours), marque les enfants `purged`, efface
  la parole transcrite de leurs segments d'analyse, et **conserve** SHA-256 et provenance.

## Import Immich

`ImmichImportService.import_selection(actor, workspace_id, asset_ids=..., album_id=...,
confirm=True)` :

- exige la permission `immich.import`, la confirmation explicite et une sélection non vide ;
- refuse l'import d'un asset hors workspace ;
- enregistre un lot (`immich_imports`) en `running`, puis `completed` ou `failed` ;
- délègue à l'ingestion : le fichier téléchargé devient un original immuable, avec sa
  provenance Immich.

Le client Immich n'expose que `get_album`, `get_asset` et `download` : aucun parcours global
de la photothèque n'est possible.

## Configuration (variables `CF_*`)

| Variable                        | Défaut                                   |
|---------------------------------|------------------------------------------|
| `CF_OBJECT_STORAGE`             | `local` (`local` ou `r2`)                |
| `CF_LOCAL_ROOT`                 | `/var/lib/content-factory/objects`       |
| `CF_SCRATCH_DIR`                | `/var/lib/content-factory/scratch`       |
| `CF_PUBLIC_BASE_URL`            | `http://localhost:8000`                  |
| `CF_R2_BUCKET`, `CF_R2_ENDPOINT`, `CF_R2_ACCESS_KEY_ID`, `CF_R2_SECRET_ACCESS_KEY` | vides |
| `CF_SIGNING_SECRET`             | vide (32 octets minimum, obligatoire)    |
| `CF_URL_TTL_SECONDS`            | `900`                                    |
| `CF_UPLOAD_PART_SIZE`           | `8388608`                                |
| `CF_TEMP_RETENTION_HOURS`       | `24`                                     |
| `CF_DELETED_ASSET_RETENTION_DAYS`| `30`                                     |
| `CF_IMMICH_BASE_URL`, `CF_IMMICH_API_KEY` | vides                              |

Aucun secret n'est versionné : ces variables sont injectées par le déploiement (kube-ops).

## Schéma de la base

`content_factory/schema.sql` définit `workspaces`, `workspace_members`, `productions`,
`upload_sessions` (parties en `jsonb`), `assets` (bucket et `storage_key` en `text`,
provenance en `jsonb`), `immich_imports` et les tables du pipeline d'analyse
`analysis_reports`, `analysis_jobs` et `analysis_segments` (clés en `text` :
les identifiants d'analyse ne sont pas des `uuid`). Aucune colonne binaire.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

Les 23 tests couvrent : rush de 5 minutes ingéré avec hash vérifié et proxy lisible, reprise
après échec d'upload, hash non conforme, abandon de session, isolation entre workspaces,
lecteur sans droits, URL signée expirée ou mal signée, suppression contrôlée puis purge
traçable, import Immich non confirmé / sans sélection / hors workspace / par album, refus
du listage global, et absence de média binaire en base.

Dépendances absentes du pod de développement (non installables ici) : `ffmpeg`/`ffprobe`,
PostgreSQL, `psycopg`, `boto3`, et tout installeur de paquets. Les tests les contournent par
des doublures (`FakeMediaToolchain`, `FakeImmichClient`, `MemoryMetadataStore`,
`LocalObjectStore`).

## Reste à faire

- Adaptateur de stockage objet R2 (S3) et configuration ZFS de capacité/cache.
- Adaptateur HTTP du client Immich (le port est prêt, l'implémentation HTTP reste à écrire).
- API HTTP et OIDC (PLT-871 à PLT-873), y compris la route de lecture des URL signées.
- Job planifié de rétention et métriques de surveillance (à poser dans kube-ops).
