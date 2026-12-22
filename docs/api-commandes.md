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

### Principal et délégation

`CommandBus.execute(enveloppe, principal=…)` exige l'identité authentifiée
(`identity.py`). Un `actor` différent du principal est refusé.

* **Humain** : son rôle dans le workspace fixe ses droits.
* **Agent** : aucun droit propre, même avec un rôle dans le workspace. Il agit
  par la délégation que porte son jeton (`delegation_id`), dans l'intersection
  de la délégation, des `scopes` du jeton et du rôle **courant** du délégant.
  Une délégation absente, étrangère, expirée ou révoquée est refusée.
* **Réservé aux humains**, jamais délégable : `approval.decide`,
  `delegation.grant`, `delegation.revoke`, `workspace.settings`,
  `publication.debloquer` et la transition vers `approved` ou `published`.
* **`publication.publish`** : délégable. Un agent est refusé quand le workspace
  est en `approbation_publication: obligatoire`.

Une nouvelle commande de décision doit porter `human_only=True` dans
`COMMAND_SPECS`.

| `kind` | Payload | Effet |
|---|---|---|
| `delegation.grant` | `agent`, `permissions`, `expires_at` (ISO 8601 avec fuseau) | délègue une partie de ses propres droits |
| `delegation.revoke` | `delegation_id` | révocation immédiate, par le délégant ou un `owner` |

Les droits sont revus à **chaque** appel, rejeu compris. Un refus
d'autorisation est audité mais pas mémorisé : la même clé peut resservir une
fois le droit rétabli.

### Isolation

Avant tout gestionnaire, le bus vérifie que chaque référence de la charge utile
(`production_id`, `media_asset_id`, `task_id`, `edit_sequence_id`,
`edit_version_id`, `publication_id`) appartient au `workspace_id` de
l'enveloppe et, si un `production_id` est fourni, à cette production. Une entité
d'un autre workspace et une entité absente donnent le même refus. Preuve :
`tests/test_isolation.py`, trois workspaces croisés deux à deux.

Les références d'objets suivent la même règle, avec le même refus :

* une clé déposée (`media.register`, `rendition.register`, `output_refs`,
  overlay du document) a la forme `<préfixe>/<workspace_id>/…`
  (`storage.object_key`), sans segment vide, `.` ou `..` ;
* dans le document de montage, `production_id` est celui de la commande, chaque
  `media_asset_id` appartient au workspace, et `object_ref` est l'objet de cet
  asset ou l'une de ses renditions.

Le stockage n'est pas interrogé : un refus ne dit pas si l'objet existe.
`document.edit_sequence_id` n'est ni contrôlé ni utilisé : la séquence est celle
du payload.

L'autorisation précède la lecture de la clé d'idempotence. Le refus d'un
principal étranger au workspace va dans `CommandBus.denied`, pas dans l'audit du
workspace.

### Approbation

`production.transition` vers `approved` ou `published` exige une approbation
humaine en vigueur sur la version courante de chaque séquence. La **dernière**
décision l'emporte : un `rejected` ou un `changes_requested` annule
l'approbation précédente, et bloque `publication.publish` quel que soit le
réglage. Celle-ci refuse aussi une publication dont la version n'est plus la
version courante.

Réglage `approbation_publication` du workspace (décision de Paul du 23/12/2026) :

| Valeur | Publication |
|---|---|
| `facultative` (défaut) | version courante, production en `edit`, `review` ou `approved` ; l'audit note `sans_approbation` |
| `obligatoire` | production `approved`, et `approval.decide` avec `publication_id` : version, SHA-256 de l'export, cible, texte, date, mode |

---

## 2. Idempotence

**Portée** : une clé identifie une commande dans un workspace.

| Situation | Comportement |
|---|---|
| Même clé, même payload | la commande **n'est pas rejouée** : le résultat initial est renvoyé avec `replayed: true`, et **aucun** nouvel événement d'audit n'est écrit |
| Même clé, payload ou acteur différent | `ConflictError` — la clé est déjà utilisée pour une autre commande |
| Clé absente | la commande est exécutée, le résultat et l'empreinte de la demande sont mémorisés |

Le résultat mémorisé couvre **les refus métier** aussi (pas les refus d'autorisation, §1) : un rejeu renvoie le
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
| `review.comment.add` | `production_id`, `edit_version_id`, `body`, `anchor?` | ajoute une remarque de revue | `review_comment_id`, `state` |
| `approval.decide` | `production_id`, `edit_version_id`, `decision`, `reason?`, `publication_id?` | enregistre la décision humaine | `approval_id` |
| `publication.enqueue` | `production_id`, `edit_version_id`, `target`, `caption?`, `export_sha256?`, `date?`, `mode?` (`draft` par défaut) | prépare la diffusion | `publication_id` |
| `publication.publish` | `production_id`, `publication_id`, `edit_version_id?` | met en file ; l'envoi est fait par le livreur | `publication_id`, `state`, `sans_approbation` |
| `publication.debloquer` | `production_id`, `publication_id` | un humain atteste qu'un envoi `uncertain` (ou `sending` depuis plus de 15 min) n'a rien créé | `publication_id`, `state` |
| `workspace.settings` | `approbation_publication` | règle l'approbation (`owner`) | `workspace_id`, `approbation_publication` |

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
publication.publish        → queued             (envoi par le livreur)
```

Chaque ligne est une commande : rejouer l'ensemble avec les mêmes clés
d'idempotence produit exactement le même état, sans doublon.
