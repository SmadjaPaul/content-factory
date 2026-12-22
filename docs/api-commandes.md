# API de commandes idempotentes (PRD-208)

Point d'entrée unique pour l'orchestrateur (Hermes) et les workers : tout ce
qui change l'état passe par une commande. Aucune écriture directe dans la base
n'est prévue.

Schéma de référence : `content_factory/schemas/v1/command.schema.json`.
Implémentation : `content_factory/commands.py`.

---

## 1. Enveloppe

```json
{
  "id": "cmd_1f0c…",
  "kind": "production.create",
  "idempotency_key": "prod-ep12-create",
  "actor": "hermes@agent",
  "workspace_id": "ws_…",
  "payload": {"title": "Rencontre clients — épisode 12", "target_ratio": "9:16", "target_duration_ms": 300000},
  "created_at": "2026-12-19T08:00:00.000Z"
}
```

L'enveloppe est un **dictionnaire validé** par `command.schema.json` : un champ
inattendu ou un type incorrect est refusé avant toute exécution.

| Champ | Rôle |
|---|---|
| `id` | identifiant de la commande (`cmd_…`), repris dans l'audit comme `correlation_id` |
| `kind` | commande du catalogue (voir §3) |
| `idempotency_key` | **clé d'idempotence** : identifie la commande dans le workspace |
| `actor` | sujet OIDC (humain ou worker) ; le rôle est déduit de la `Membership` |
| `workspace_id` | workspace de rattachement |
| `payload` | paramètres de la commande ; sa forme est décrite dans le schéma de la commande |
| `expected_version` | contrôle de concurrence optimiste (facultatif, entier ≥ 1 ; absent ou présent, jamais `null`) |

---

### Isolation

Avant tout gestionnaire, le bus vérifie que chaque référence de la charge utile
(`production_id`, `media_asset_id`, `task_id`, `edit_sequence_id`,
`edit_version_id`, `publication_id`, `proposal_id`, `parent_proposal_id`) appartient au `workspace_id` de
l'enveloppe et, si un `production_id` est fourni, à cette production. Une entité
d'un autre workspace et une entité absente donnent le même refus. Preuve :
`tests/test_isolation.py`, trois workspaces croisés deux à deux. Le gestionnaire de
`edit.proposal.submit` applique la même règle à chaque élément de `asset_ids`.

Hors de ce contrôle : les références **internes** au document de montage
(`document.production_id`, `sources[].media_asset_id`, `object_ref`).

---

## 2. Idempotence

**Portée** : une clé identifie une commande dans un workspace.

| Situation | Comportement |
|---|---|
| Même clé, même payload | la commande **n'est pas rejouée** : le résultat initial est renvoyé avec `replayed: true`, et **aucun** nouvel événement d'audit n'est écrit |
| Même clé, payload ou acteur différent | `ConflictError` — la clé est déjà utilisée pour une autre commande |
| Clé absente | la commande est exécutée, le résultat et l'empreinte de la demande sont mémorisés |

Le résultat mémorisé couvre **les refus métier** aussi : un rejeu renvoie le
même refus, avec le même message. Une commande est donc déterministe d'un
rejeu à l'autre.

L'empreinte de la demande est calculée sur le `kind`, l'`actor`, le `payload` et
`expected_version`, sous forme canonique : c'est elle, et non la clé seule,
qui distingue deux appels différents.

**Reprise sur erreur.** Un worker qui reçoit un timeout rejoue la commande
avec la même clé : soit il obtient le résultat déjà produit, soit il exécute
la commande une seule fois. C'est le motif « au moins une fois » rendu
exactement une fois côté serveur.

**Concurrence.** `expected_version` permet à un agent de vérifier qu'il
écrit bien sur la version qu'il pense (`edit.version.commit` le compare au
prochain numéro de version de la séquence) ; sinon `ConflictError`.

---

## 3. Catalogue

| Commande | Charge utile | Effet | Résultat |
|---|---|---|---|
| `production.create` | `title`, `target_ratio`, `target_duration_ms`, `spec?` | crée une production en étape `draft` | `production_id`, `stage` |
| `production.transition` | `production_id`, `to_stage` | change l'étape (rôle et transition contrôlés) | `production_id`, `stage` |
| `media.register` | `provenance`, `media`, `object_ref` | enregistre un média **référencé** (jamais de binaire) | `media_asset_id` |
| `rendition.register` | `media_asset_id`, `kind`, `object_ref`, `sha256` | enregistre une dérivation | `rendition_id` |
| `task.enqueue` | `production_id`, `kind` | crée une tâche en attente | `task_id`, `state` |
| `task.lease` | `task_id`, `assignee` | prend la tâche en charge | `assignment_id`, `task_id`, `state` |
| `task.complete` | `task_id`, `state?`, `output_refs?`, `error?` | termine la tâche | `task_id`, `state` |
| `edit.version.commit` | `production_id`, `document`, `edit_sequence_id?` | dépose une `EditVersion` immuable (production en étape `edit`) | `edit_version_id`, `edit_sequence_id`, `version`, `digest` |
| `edit.proposal.submit` | `production_id`, `brief`, `asset_ids`, `model`, `plan`, `parent_proposal_id?` | contrôle un plan éditorial et dépose une proposition, sans créer de version ([agent éditorial](agent-editorial.md)) | `proposal_id`, `status`, `uncertainty_count`, `change_count` |
| `edit.proposal.decide` | `production_id`, `proposal_id`, `decision`, `reason?`, `instruction?`, `cut_ids?`, `evaluation?` | décision humaine ; `accepted` dépose une nouvelle `EditVersion` | `proposal_id`, `status`, et le résultat de `edit.version.commit` si acceptée |
| `review.comment.add` | `production_id`, `edit_version_id`, `body`, `anchor?` | ajoute une remarque de revue | `review_comment_id`, `state` |
| `approval.decide` | `production_id`, `edit_version_id`, `decision`, `reason?` | enregistre la décision humaine | `approval_id`, `decision` |
| `publication.enqueue` | `production_id`, `edit_version_id`, `target`, `caption?` | prépare la diffusion | `publication_id`, `state` |
| `publication.publish` | `production_id`, `publication_id`, `external_post_id?` | diffuse et clôture le cycle (approbation exigée) | `publication_id`, `state`, `external_post_id` |

`edit.version.commit` crée la séquence « séquence principale » de la
production si aucune n'est fournie ; `expected_version` permet d'exiger un
numéro de version précis.

---

## 4. Réponses et erreurs

```json
{
  "command_id": "cmd_1f0c…",
  "kind": "production.create",
  "status": "ok",
  "result": {"production_id": "prod_…", "stage": "draft"},
  "error": null,
  "replayed": false,
  "audit_id": "audit_…"
}
```

| `status` | Signification |
|---|---|
| `ok` | la commande a été exécutée |
| `rejected` | refus métier (transition interdite, document non conforme, approbation manquante…) ; le message est dans `error` |

Deux familles d'erreurs coexistent.

**Refus métier** — la commande est exécutée puis refusée : le résultat porte
`status: "rejected"`, le message est dans `error`, l'événement d'audit est
écrit, et le refus est **mémorisé** (un rejeu renvoie le même refus).

| Erreur | Cas |
|---|---|
| `InvalidEntity` | champ obligatoire manquant, champ inconnu, entité non conforme |
| `TransitionError` | transition de cycle de vie interdite |
| `PermissionDenied` | rôle absent ou insuffisant pour la commande |

**Erreurs de contrat** — elles **remontent en exception**, sans exécution ni
audit : l'appelant doit corriger sa requête.

| Exception | Cas | HTTP (à venir) |
|---|---|---|
| `SchemaValidationError` | enveloppe non conforme au schéma | 422 |
| `ConflictError` | clé d'idempotence réutilisée avec un autre payload, version concurrente | 409 |
| `UnknownCommandError` | commande hors catalogue | 404 |

Le contrat est volontairement strict : une commande refusée est refusée de la
même façon au rejeu.

---

## 5. Exemple de cycle complet

```text
production.create          → prod_…            (draft)
production.transition      → ingest            (ingest)
media.register             → asset_…           (rush référencé)
task.enqueue               → task_…            (ingest)
task.lease                 → assign_…          (worker-1)
task.complete              → succeeded
production.transition      → analysis
production.transition      → edit
edit.version.commit        → ver_… (v1, digest sha256:…)
production.transition      → review
review.comment.add         → cmt_…
approval.decide            → appr_… (approved)
production.transition      → approved
publication.enqueue        → pub_…             (draft)
publication.publish        → published          (external_post_id)
```

Chaque ligne est une commande : rejouer l'ensemble avec les mêmes clés
d'idempotence produit exactement le même état, sans doublon.
