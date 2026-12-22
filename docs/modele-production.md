# Modèle de production (PRD-208)

Contrats métier de la Content Factory : entités minimales, cycle de vie d'une
production, permissions, provenance et audit.

Schéma de référence : `content_factory/schemas/v1/entities.schema.json`.
Implémentation : `content_factory/entities.py`, `content_factory/lifecycle.py`.
Commandes : `content_factory/commands.py` (voir [api-commandes.md](api-commandes.md)).

---

## 1. Entités minimales

Toutes les entités sont des **dictionnaires validés par le schéma versionné**,
qui en est la **seule source de vérité** : le code ne duplique pas la forme
des entités (`make_entity()` valide, `additionalProperties: false`). Un
changement d'état produit une **nouvelle** entité, jamais une mutation sur
place ; l'historique reste append-only. Les identifiants sont préfixés et
opaques (`prod_…`, `asset_…`, `ver_…`).

| Entité | Rôle | Écriture | Points clés |
|---|---|---|---|
| `Workspace` | tenant | provisioning | `name`, `slug` |
| `Membership` | rattachement d'un sujet OIDC à un rôle | provisioning | `subject` (sub OIDC), `role` |
| `Production` | unité éditoriale | commandes | `stage`, `target_ratio`, `target_duration_ms`, `spec` |
| `MediaAsset` | média d'entrée référencé | ingestion | `provenance` (source + `sha256`), `media`, `object_ref` — **jamais le binaire** |
| `Rendition` | dérivation (proxy, vignette, transcription, captions) | workers | `kind`, `object_ref`, `sha256` |
| `Task` | unité de travail | orchestrateur / workers | `kind`, `state`, `output_refs`, `error` |
| `Assignment` | prise en charge d'une tâche | workers | `assignee`, `state` |
| `EditSequence` | séquence de montage d'une production | agent éditorial | `name`, `current_version_id` |
| `EditVersion` | version de montage figée | agent éditorial | `version`, `parent_version_id`, `schema_version`, `document`, `digest` |
| `ReviewComment` | remarque de revue humaine | relecteur | `author`, `body`, `anchor`, `state` |
| `Approval` | décision humaine explicite | relecteur | `decision`, `reason` — **préalable à toute publication** |
| `Publication` | diffusion vers un canal (Postiz) | worker de publication | `target`, `state`, `external_post_id` |
| `Delegation` | droits prêtés à un agent | délégant humain | `delegator`, `agent`, `permissions`, `expires_at`, `revoked_at` |
| `AuditEvent` | trace append-only | système | `actor`, `action`, `subject`, `version`, `payload`, `correlation_id`, `idempotency_key` |

### Règle : aucun média binaire en base

La base ne porte que des métadonnées, des empreintes SHA-256 et des
références d'objets (`object_ref` : `bucket` + `key`, stockage objet R2/ZFS).
Le garde-fou est appliqué à deux niveaux :

* `content_factory.entities.check_no_binary()` refuse tout payload contenant une
  clé binaire (`data`, `bytes`, `binary`, `blob`, `content`, `base64`…) ou une
  valeur `bytes` ;
* `media.register` refuse un payload qui ne respecte pas la forme de
  l'entité `MediaAsset` (donc qui contiendrait un champ inattendu).

Les originaux sont **immuables** : `provenance.immutable` à `true`,
`provenance.sha256` conservé, le stockage objet n'écrase pas un objet déjà
référencé.

---

## 2. Cycle de vie d'une production

```
draft ──▶ ingest ──▶ analysis ──▶ edit ──▶ review ──▶ approved ──▶ published
  │          │            │          │        │  │        │            (terminal)
  └──────────┴────────────┴──────────┴────────┘  │        │
                    failed ◀──────────────────────┘        │
                       │  (reprise : failed → draft | ingest)│
                       └──────────────────────────────────────┘
```

| Depuis | Vers | Rôles autorisés |
|---|---|---|
| `draft` | `ingest` | owner, editor |
| `ingest` | `analysis` | owner, editor |
| `analysis` | `edit` | owner, editor |
| `edit` | `review` | owner, editor |
| `review` | `edit` (retour arrière) | owner, editor |
| `review` | `approved` | owner, **reviewer** |
| `approved` | `published` | owner, **publisher** |
| `approved` | `edit` (réouverture) | owner, editor |
| *toute étape* | `failed` | owner, editor |
| `failed` | `draft`, `ingest` | owner, editor |

* `published` est **terminal**.
* Le rôle `owner` est toujours admis ; `reviewer` et `publisher` sont des rôles
  de contrôle humain, distincts de l'`editor` (l'agent éditorial).
* Les transitions sont appliquées par `transition_production()`, qui **ne
  modifie jamais** l'entité d'origine : elle renvoie une nouvelle entité.

---

## 3. Permissions

Rôles d'un workspace (`Membership.role`) :

| Rôle | Peut |
|---|---|
| `owner` | tout, y compris les transitions et la publication |
| `editor` | produire, montager, faire passer en revue ; **ne peut pas** approuver ni publier |
| `reviewer` | commenter en revue, approuver une version |
| `publisher` | programmer et publier une version approuvée |
| `viewer` | lecture seule (aucune commande d'écriture) |

Matrice par commande (appliquée par `CommandBus.execute`) :

| Commande | owner | editor | reviewer | publisher | viewer |
|---|:-:|:-:|:-:|:-:|:-:|
| `production.create` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `production.transition` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `media.register` / `rendition.register` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `task.enqueue` / `task.lease` / `task.complete` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `edit.version.commit` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `review.comment.add` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `approval.decide` | ✅ | ❌ | ✅ | ❌ | ❌ |
| `publication.enqueue` / `publication.publish` | ✅ | ❌ | ❌ | ✅ | ❌ |

Pour `production.transition`, la matrice ci-dessus autorise l'appel ; le rôle
**effectif** est ensuite contrôlé par la table du cycle de vie (par exemple
`review → approved` exige `reviewer`).

**Séparation des pouvoirs.** L'agent éditorial (`editor`) peut fabriquer un
montage et le soumettre en revue, mais il ne peut ni l'approuver ni le
l'approuver. Il ne peut le publier que sous une délégation portant
`publication.publish`, et seulement si le workspace n'impose pas
l'approbation (`approbation_publication`, décision de Paul du 23/12/2026 ;
[publication Postiz](publication-postiz.md)).

---

## 4. Provenance

* **Source** : `MediaAsset.provenance` décrit l'origine du média
  (`capture`, `upload`, `immich`, `generated`, `third_party`), son empreinte
  `sha256`, sa date de capture, l'acteur responsable et le caractère immuable.
* **Chaîne de montage** : `EditVersion.provenance` reprend les empreintes des
  sources utilisées (`sources_sha256`) et l'agent qui a préparé le document.
* **Rendu** : le `digest` d'une `EditVersion` est calculé sur la forme
  canonique du document ; il identifie sans ambiguïté le montage approuvé et
  permet de le rejouer.
* **Publication** : `Publication.external_post_id` conserve l'identifiant
  renvoyé par Postiz, et `Publication.published_at` l'horodatage.
* **Immich** reste opt-in, par album ou asset choisi explicitement ; le
  contrat n'ouvre aucune lecture globale.

---

## 5. Audit

* Le journal est **append-only** : `AuditLog.append()` n'offre ni de
  modification ni de suppression d'événement.
* **Une entrée par commande exécutée** (et une seule) : un rejeu idempotent ne
  produit pas d'événement supplémentaire.
* Contenu d'un `AuditEvent` : `actor` (sujet OIDC ou identifiant de worker),
  `action` (type de commande), `at`, `subject` (entité touchée), `payload`
  (résumé, statut, erreur éventuelle), `correlation_id` (identifiant de
  commande), `idempotency_key`.
* `version` : version de la ressource après la commande. Numéro métier pour une
  `EditVersion`, nombre d'écritures pour les autres entités. `null` pour un
  refus d'autorisation ou de périmètre : elle révélerait une donnée étrangère.
* `payload.principal` vaut `human` ou `agent` ; pour un agent,
  `payload.delegation_id` nomme la délégation utilisée.
* Les refus métier sont audités comme les succès, avec `payload.status =
  "rejected"` et le message d'erreur : une trace des tentatives refusées est
  conservée.
* La publication est doublement tracée : `approval.decide` (décision humaine)
  puis `publication.publish` (diffusion effective).

---

## 6. Identité et provenance des sources

* `Membership.subject` porte le `sub` du jeton OIDC : les rôles sont attachés
  à des identités, pas à des personnes nommées dans la base.
* Les workers agissent avec leur propre sujet (`worker-…`) et leur rôle
  (`editor`), ce qui rend leurs actions imputables.
* Aucun secret n'est stocké dans ces entités : les accès au stockage objet
  passent par une configuration de déploiement (Doppler fait foi).
