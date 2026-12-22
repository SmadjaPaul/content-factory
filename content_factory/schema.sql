-- Content Factory : schéma des métadonnées (PostgreSQL).
--
-- Règle AGENTS.md : aucun média binaire en base. Seules des métadonnées et des
-- références d'objets (bucket + storage_key) sont stockées ; les octets vivent
-- dans le stockage objet (R2 en cible, ZFS pour le cache).
--
-- L'identité vient de l'OIDC : `subject` est la clé, pas une table users.
-- Horodatages : epoch en secondes (double precision).

CREATE TABLE workspaces (
    id uuid PRIMARY KEY, name text NOT NULL, created_at double precision NOT NULL);

CREATE TABLE workspace_members (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    subject text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer', 'editor', 'admin')),
    created_at double precision NOT NULL, UNIQUE (workspace_id, subject));

CREATE TABLE productions (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    name text NOT NULL, created_at double precision NOT NULL);

CREATE TABLE upload_sessions (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    production_id uuid REFERENCES productions (id) ON DELETE SET NULL,
    filename text NOT NULL, declared_size bigint NOT NULL, declared_sha256 text,
    mime_type text, status text NOT NULL,
    received_bytes bigint NOT NULL DEFAULT 0,
    parts jsonb NOT NULL DEFAULT '[]'::jsonb,
    actor_subject text, asset_id uuid, error text,
    created_at double precision NOT NULL, updated_at double precision NOT NULL);

CREATE TABLE assets (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    production_id uuid REFERENCES productions (id) ON DELETE SET NULL,
    kind text NOT NULL CHECK (kind IN ('original', 'proxy', 'thumbnail', 'render')),
    name text NOT NULL, bucket text NOT NULL, storage_key text NOT NULL,
    sha256 text, size_bytes bigint NOT NULL, mime_type text,
    duration_ms bigint, codec text, width integer, height integer, status text NOT NULL,
    provenance jsonb NOT NULL DEFAULT '{}'::jsonb,
    parent_asset_id uuid REFERENCES assets (id) ON DELETE SET NULL,
    source_session_id uuid REFERENCES upload_sessions (id) ON DELETE SET NULL,
    actor_subject text, created_at double precision NOT NULL,
    deleted_at double precision, delete_reason text, purged_at double precision);

CREATE TABLE immich_imports (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    production_id uuid REFERENCES productions (id) ON DELETE SET NULL,
    album_id text, asset_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    requested_by text NOT NULL, confirmed boolean NOT NULL DEFAULT false,
    status text NOT NULL, created_at double precision NOT NULL,
    completed_at double precision, error text);

-- Analyse (PLT-996) : les identifiants produits par le pipeline (`analysis_<hex>`,
-- `report_<hex>`, `segment_<hex>`) ne sont pas des uuid, d'où le type `text`.
CREATE TABLE analysis_reports (
    id text PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    asset_id uuid NOT NULL REFERENCES assets (id) ON DELETE CASCADE,
    original_asset_id uuid REFERENCES assets (id) ON DELETE SET NULL,
    analyzer_version text NOT NULL,
    schema_version text NOT NULL,
    duration_ms bigint NOT NULL, codec text NOT NULL,
    width integer NOT NULL, height integer NOT NULL,
    fps double precision NOT NULL, container text NOT NULL,
    produced_at double precision NOT NULL);

CREATE TABLE analysis_jobs (
    id text PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    asset_id uuid NOT NULL REFERENCES assets (id) ON DELETE CASCADE,
    original_asset_id uuid REFERENCES assets (id) ON DELETE SET NULL,
    analyzer_version text NOT NULL,
    state text NOT NULL CHECK (state IN ('pending', 'running', 'succeeded', 'failed')),
    attempts integer NOT NULL DEFAULT 0, max_attempts integer NOT NULL DEFAULT 3,
    error text, report_id text REFERENCES analysis_reports (id) ON DELETE SET NULL,
    segment_count integer NOT NULL DEFAULT 0,
    created_at double precision NOT NULL, updated_at double precision NOT NULL,
    UNIQUE (workspace_id, asset_id, analyzer_version));

CREATE TABLE analysis_segments (
    id text PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    asset_id uuid NOT NULL REFERENCES assets (id) ON DELETE CASCADE,
    original_asset_id uuid REFERENCES assets (id) ON DELETE SET NULL,
    analysis_id text NOT NULL REFERENCES analysis_jobs (id) ON DELETE CASCADE,
    analyzer_version text NOT NULL,
    start_ms bigint NOT NULL, end_ms bigint NOT NULL, source text NOT NULL,
    text text, speaker text, words jsonb NOT NULL);
