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
