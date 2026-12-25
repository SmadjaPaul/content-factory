# API HTTP Content Factory (PRD-212)

> **Statut : contrat cible.** Cette tranche livre les identités
> (`content_factory/identity.py`) et les événements et webhooks
> (`content_factory/events.py`). Le noyau `Api.handle`, `GET /v1/openapi.json`
> et `tests/test_api_parcours.py` décrits ci-dessous ne sont pas encore dans le
> dépôt (reste de PRD-212).

Surface HTTP de la Content Factory : workspaces, productions, assets, tâches,
permissions. Elle est **agnostique** du framework : le noyau
(`content_factory.api.Api.handle`) reçoit une méthode, un chemin, des en-têtes
et un corps, et renvoie une réponse ; un adaptateur `http.server` ou ASGI
s'y branche sans toucher au domaine.

Le contrat complet et vivant est publié en `GET /v1/openapi.json` : il est
construit à partir des routes réellement enregistrées, donc il ne peut pas
diverger du routage.

## Authenticité et permissions

| Sujet | Jeton | Peut |
|---|---|---|
| Humain | OIDC (Authentik), HS256 | tout, selon son rôle |
| Agent (Rakazo, workers) | jeton technique | produire, transitionner, traiter |

Le jeton se porte dans l'en-tête `Authorization: Bearer <jeton>`. Le jeton
OIDC doit porter `exp` et `iat` numériques (`nbf` vérifié s'il est présent) ;
tout jeton mal formé est refusé (`TokenError`), jamais une erreur 500. HS256
est une étape de POC : la cible est RS256 avec les clés JWKS d'Authentik
(`kid`) et un secret distinct de celui des agents. Un jeton
d'agent **ne peut jamais** approuver une publication : `HumanPrincipal` et
`AgentPrincipal` sont distincts et la conversion d'un agent en humain est
refusée. L'approbation n'est exigée pour publier que si le workspace est réglé
sur `approbation_publication: obligatoire` (décision de Paul du 23/12/2026,
[publication Postiz](publication-postiz.md)).

Les groupes OIDC portent les droits : `identity.groups_to_roles` déduit le
rôle d'un workspace à partir d'un dictionnaire groupe → rôle.

### Rôles

| Rôle | Peut |
|---|---|
| `viewer` | lire |
| `editor` | + créer production, média, version, tâche ; transitionner |
| `reviewer` | + commenter, approuver |
| `publisher` | + préparer une publication |
| `owner` | + gérer les membres, abonner un webhook |

L'appartenance à un workspace passe par `Membership` (workspace, sujet, rôle).
Un membre d'un workspace ne voit **rien** des deux autres.

## Isolation entre workspaces

C'est une règle structurante, pas uneoption :

- une ressource nommée (production, média, tâche, version) qui appartient à un
  autre workspace renvoie **404**, jamais 403 : l'existence de la ressource
  n'est pas divulguée ;
- un workspace qui existe mais où le sujet n'est pas membre renvoie **403** ;
- un agenda (audit, événements) d'un workspace où le sujet n'est pas membre
  renvoie **404** : l'agenda n'existe pas pour ce sujet ;
- les écritures dans un workspace où le sujet n'a pas le rôle requis
  renvoient **403**.

Les tests négatifs de `tests/test_api_parcours.py` démontrent l'isolation entre
**trois** workspaces distincts.

## Erreurs

Corps uniforme, toujours JSON :

```json
{"code": "forbidden", "error": "rôle 'viewer' insuffisant (attendu : owner, editor)", "status": 403}
```

| Code HTTP | `code` | Signification |
|---|---|---|
| 400 | `invalid_request` | corps illisible |
| 401 | `unauthorized` | jeton absent, inconnu ou expiré |
| 403 | `forbidden` | rôle insuffisant, ou agent tentant d'approuver |
| 404 | `not_found` | ressource inconnue **ou hors d'atteinte** |
| 405 | `method_not_allowed` | méthode non supportée |
| 409 | `conflict` | slug déjà pris, membre déjà présent, état incompatible |
| 422 | `invalid_request` / `unprocessable` | champ manquant ou document non conforme |
| 500 | `internal_error` | filet de sécurité |

## Idempotence

Les écritures acceptent l'en-tête `Idempotency-Key` :

- la même clé avec le même corps renvoie **le résultat initial** (même
  identifiant, même code HTTP) et l'en-tête `Idempotency-Replayed: true` ;
- la même clé avec un corps différent renvoie **409** ;
- sans clé, chaque appel crée une ressource distincte.

La clé est portée dans l'événement d'audit (`idempotency_key`), ce qui permet
de rapprocher une requête et son rejeu.

## Cycle de vie

```
draft → ingest → analysis → edit → review → approved → published
```

`POST /v1/productions/{id}/transitions` applique une transition ; une étape
inconnue est refusée (422), une transition interdite par le cycle est refusée
(409). Une version de montage ne peut être déposée qu'en étape `edit`.

## Surfaces

### Workspaces et membres

| Route | Effet |
|---|---|
| `GET /v1/workspaces` | workspaces du sujet |
| `POST /v1/workspaces` | crée un workspace (`name`, `slug`) |
| `GET /v1/workspaces/{id}` | lit un workspace et le rôle du sujet |
| `GET /v1/workspaces/{id}/members` | liste les membres |
| `POST /v1/workspaces/{id}/members` | ajoute un membre (`owner` seulement) |
| `DELETE /v1/workspaces/{id}/members/{subject}` | retire un membre (`owner` seulement) |

### Productions

| Route | Effet |
|---|---|
| `GET /v1/workspaces/{id}/productions` | liste les productions |
| `POST /v1/workspaces/{id}/productions` | crée une production (`title`, `target_ratio`, `target_duration_ms`) |
| `GET /v1/productions/{id}` | lit une production |
| `POST /v1/productions/{id}/transitions` | change d'étape (`to_stage`) |
| `POST /v1/productions/{id}/approvals` | décision humaine (`edit_version_id`, `decision`) |
| `GET /v1/productions/{id}/assets` | médias de la production |
| `GET/POST /v1/productions/{id}/tasks` | tâches de la production |
| `GET/POST /v1/productions/{id}/edit-versions` | versions de montage |
| `GET/POST /v1/productions/{id}/review-comments` | commentaires de revue |
| `GET/POST /v1/productions/{id}/publications` | publications préparées |

### Médias et tâches

| Route | Effet |
|---|---|
| `GET /v1/workspaces/{id}/assets` | médias référencés |
| `POST /v1/workspaces/{id}/assets` | enregistre un média (`media`, `object_ref`, `provenance`) |
| `GET /v1/assets/{id}` | lit un média |
| `GET/POST /v1/assets/{id}/renditions` | renditions du média |
| `GET /v1/tasks/{id}` | lit une tâche |
| `POST /v1/tasks/{id}/lease` | prend une tâche en charge (`assignee`) |
| `POST /v1/tasks/{id}/complete` | termine une tâche (`state`, `output_refs`, `error`) |

### Journal, événements et webhooks

| Route | Effet |
|---|---|
| `GET /v1/workspaces/{id}/audit` | journal d'audit (acteur, action, ressource, version) |
| `GET /v1/workspaces/{id}/events` | événements de workflow |
| `GET /v1/workspaces/{id}/webhooks` | webhooks abonnés |
| `POST /v1/workspaces/{id}/webhooks` | abonne un webhook (`owner` seulement) |

## Médias : jamais de binaire

Un média est décrit par ses **métadonnées** et une **référence d'objet** ;
le binaire reste dans le stockage objet (R2/ZFS). L'API refuse une charge
qui porte des données binaires : c'est la règle AGENTS.md appliquée au
niveau HTTP, pas seulement au niveau base.

```json
{
  "media": {"duration_ms": 300000, "fps": 25.0, "width": 1920, "height": 1080},
  "object_ref": {"bucket": "cf-originals", "key": "originals/ws_…/asset_…/cam-a.mov"},
  "provenance": {"source": "upload", "sha256": "a943…"}
}
```

## Audit

Chaque écriture produit un événement d'audit append-only : `actor`, `action`,
`subject` (ressource), `payload` (détail), `at`, `workspace_id`,
`production_id`, `idempotency_key`. Le journal est la trace de sécurité ;
l'événement de workflow est la trace de coordination.

## Webhooks sortants

Un webhook est une URL `https://` abonnée à des types d'événements, avec un
secret d'au moins 32 octets (jamais affiché). À l'abonnement **et** à chaque
livraison (rebinding DNS ; le client HTTP doit aussi se connecter à l'adresse
validée pour fermer la fenêtre), l'hôte, littéral ou résolu, doit ne donner que des
adresses publiques : loopback, réseaux privés et du cluster, link-local (dont
`169.254.169.254`), NAT64, multicast, réservées et `localhost` sont refusés, de même
que les identifiants dans l'URL. Les redirections ne sont pas suivies.

Le corps envoyé est la forme canonique JSON de l'événement. La signature est
horodatée : `X-Content-Factory-Signature: t=<unix>,v1=<hex>`, où `<hex>` est
le HMAC-SHA256 de `<t>.<corps>`. Le destinataire refuse une signature hors
d'une fenêtre de 300 secondes, puis dédoublonne sur
`X-Content-Factory-Event-Id` (ou sur la signature, `events.verify(..., seen=...)`)
contre le rejeu dans la fenêtre. La livraison est reprise jusqu'à trois fois
sur échec réseau ou HTTP 5xx ; un 3xx ou un 4xx est un échec définitif.

## Exemple

```bash
# Créer un workspace
curl -X POST https://api.content-factory.local/v1/workspaces \
  -H "Authorization: Bearer $JETON" -H "Content-Type: application/json" \
  -d '{"name": "Atelier", "slug": "atelier"}'

# Y créer une production (idempotent)
curl -X POST https://api.content-factory.local/v1/workspaces/$WS/productions \
  -H "Authorization: Bearer $JETON" -H "Idempotency-Key: prod-episode-12" \
  -H "Content-Type: application/json" \
  -d '{"title": "Rencontre clients — épisode 12", "target_ratio": "9:16", "target_duration_ms": 300000}'
```

## Limites connues

- Le stockage est en mémoire (`content_factory.entities.Store`) : il sera
  remplacé par PostgreSQL, l'API ne change pas de forme.
- La publication réelle (Postiz) n'est pas branchée : l'API prépare la
  publication, l'envoi reste hors périmètre du POC.
- L'adaptateur HTTP (`http.server`) n'est pas encore écrit ; le noyau
  `Api.handle` est agnostique et prêt à être branché.
