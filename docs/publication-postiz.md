# Publication Postiz (PLT-873)

État au 23/12/2026 : code et tests unitaires écrits. **Essai sur une instance
réelle : NOT_TESTED** (aucune instance n'existe ; déploiement prévu par kube-ops).

## Fonctionnement

1. `publication.enqueue` : version, `export_sha256`, cible, texte, `date?`,
   `mode` (`draft` par défaut, `schedule`, `now`). La cible est
   `{"integration_id": "…", "network": "youtube", "settings": {…}}`.
2. `publication.publish` : contrôle les droits et met en file (`queued`). Aucun
   appel réseau.
3. `Livreur` (`content_factory/publication.py`), hors agent : relit les règles,
   vérifie que le fichier a le SHA-256 annoncé, envoie le média, relit les
   règles, crée le post. Chaque publication est livrée à part : une erreur sur
   l'une n'arrête pas la file.

### Export exigé

`export_sha256` doit figurer dans les sorties d'une tâche `render` réussie de la
production, avec `edit_version_id` égal à la version publiée (format de l'atelier
local, PR #24 : `output_refs[].sha256` et `.edit_version_id`). Une rendition ne
porte pas de version : elle ne compte pas.

### Revu avant chaque envoi

Version courante, refus, export, production non `failed`, réglage
d'approbation actuel et, pour une mise en file par un agent, sa délégation (non
révoquée, non expirée, droit et rôle du délégant). En `obligatoire`, une mise
en file par un agent ne part pas.

| État | Sens |
|---|---|
| `draft` | préparée, pas demandée |
| `queued` | en file. `error` dit pourquoi elle attend (sans clé : « en attente de configuration Postiz ») |
| `sending` | envoi commencé |
| `uncertain` | sort inconnu : **aucun nouvel envoi** |
| `sent_draft`, `scheduled`, `published` | Postiz a confirmé (brouillon, programmé, publication demandée) |
| `failed` | rien créé ; `publication.publish` peut relancer |

`published` veut dire que Postiz a accepté une demande `now`, pas que le réseau
a publié. L'état réel (`PUBLISHED`, `ERROR`) n'est pas encore relu.

### Approbation

Réglage par workspace `approbation_publication`, modifiable par un `owner`
humain (`workspace.settings`). Décision de Paul du 23/12/2026.

* `facultative` (défaut) : un agent dont la délégation porte
  `publication.publish` publie la version courante. L'audit note
  `sans_approbation: true`.
* `obligatoire` : approbation humaine du contenu exact (version, export, cible,
  texte, date, mode). Toute différence l'annule. Un agent ne publie pas.
* Dans les deux cas : un agent ne peut pas faire `approval.decide`, et une
  version dont la dernière décision est `rejected` ou `changes_requested` ne
  part pas.
* Un refus visant une publication bloque la même version, le même export, le
  même compte (`integration_id`) et le même texte (espaces, casse et Unicode
  NFKC ignorés), quels que soient la date, le mode et les réglages. Seule une
  approbation ensuite du contenu exact (date et mode compris) lève le refus,
  pour ce contenu.
  Limite : un texte réellement réécrit (un mot, une ponctuation), un autre export
  ou un autre compte est un nouveau contenu.

### Jamais deux envois

L'API publique ne documente pas de clé d'idempotence (NOT_PROVEN). L'état
`sending` est écrit avant l'appel. Après une coupure, le livreur cherche le post
par `GET /posts` et ne l'adopte que si tout concorde : intégration, texte, état
(`DRAFT` ; `QUEUE` ou `PUBLISHED` pour une programmation ; `PUBLISHED` pour
`now`), date, et création dans les 15 minutes après le début de l'envoi (5 s de
dérive d'horloge tolérées). Un seul résultat : il l'adopte. Sinon :
`uncertain`, et un humain vérifie dans Postiz avant `publication.debloquer`
(aussi permis sur un envoi `sending` de plus de 15 minutes).

`GET /posts` ne renvoie pas de date de création : elle est lue dans
l'identifiant (`cuid()`, schéma Prisma de la v2.30.1). Ce format n'est pas
garanti par l'API ; s'il change, le rapprochement répond `uncertain`.

Seules les demandes dont on sait qu'elles n'ont rien créé repassent en file
(429, connexion refusée, échec du téléversement), 5 fois au plus. Le livreur ne
temporise pas : l'appelant choisit le rythme.

### Secrets et réseau

* `POSTIZ_URL` : adresse de base, avec le chemin `/public/v1`.
* `POSTIZ_API_KEY_<workspace_id>` : une clé par workspace. Une clé ouvre tous
  les comptes de son organisation Postiz : **deux workspaces = deux
  organisations**, avec chacune sa clé.
* `POSTIZ_HTTP_HOST` : un seul nom d'hôte interne accepté en http, en plus de
  `127.0.0.1`. Sinon https. Hôte et port simples (pas d'IPv6).
* Réponse lue à 1 Mo au plus.
* Aucune redirection suivie, proxy d'environnement ignoré, clé absente des
  erreurs, de l'audit et des états.

## Brancher une instance

1. Déployer Postiz (kube-ops, hors de ce dépôt).
2. Créer le compte et l'organisation dans Postiz, puis lire la clé dans les
   réglages. La ranger dans Doppler.
3. Connecter les réseaux dans Postiz. Chaque réseau exige une application
   développeur chez la plateforme (variables `YOUTUBE_CLIENT_ID`,
   `LINKEDIN_CLIENT_ID`, etc. de l'instance).
4. Lister les intégrations, puis faire l'essai.

```bash
export POSTIZ_URL=https://<hôte-postiz>/api/public/v1   # auto-hébergé, image officielle
# en http interne : export POSTIZ_HTTP_HOST=<hôte>
export POSTIZ_API_KEY   # valeur fournie par Doppler, jamais tapée dans un fichier

# 1. liste les intégrations (lecture seule)
python3 -m content_factory.essai_postiz
# 2. crée un brouillon, le relit, le supprime, vérifie la suppression
python3 -m content_factory.essai_postiz <integration_id> <export.mp4> '{"title": "essai", "type": "private"}'
```

Le dernier argument contient les réglages propres au réseau (ici YouTube ;
`{}` suffit pour LinkedIn). Postiz valide ces réglages même pour un brouillon.
La commande finit par `PASS` ou par une erreur.

## Testé et non testé

| Point | État |
|---|---|
| Règles d'approbation, rejet, droits agent | testé (unitaire) |
| Requête de création, erreurs 401/429/500, délai, réponse perdue, double appel, coupure | testé avec un transport injecté, pas contre Postiz |
| Contenu modifié après approbation, export différent, clé absente, 3 workspaces | testé (unitaire) |
| Toute réponse d'une vraie instance | **NOT_TESTED** |
| Rendu des retours à la ligne et des caractères `&`, `>` sur chaque réseau | NOT_PROVEN |
| Export lié à un rendu de la version | testé. Limite : un agent qui a `task.enqueue` et `task.complete` peut déclarer un faux rendu ; en `obligatoire`, l'humain approuve l'empreinte |
| Deux livreurs simultanés sur SQLite | NOT_TESTED |
| Livreur branché à l'atelier local (`livrer_publications`) | testé (transport injecté ; essai local sans clé : en attente) |
| Branchement au serveur web | non fait |

Limites : un seul média par publication (MP4, PNG, JPEG), lu en mémoire ; une
publication non brouillon clôt la production, donc les autres réseaux doivent
être mis en file avant le premier envoi.

## Sources

Consultées le 23/12/2026. Documentation sans numéro de version ; code lu au tag
[`v2.30.1`](https://github.com/gitroomhq/postiz-app/releases/tag/v2.30.1) (22/12/2026).

* <https://docs.postiz.com/public-api/introduction> : authentification
  (`Authorization: <clé>`), erreurs, limite horaire sur la création de post.
  La page annonce 90 (100 en cloud) ; `.env.example` et `docker-compose.yaml`
  posent `API_LIMIT=30`.
* <https://docs.postiz.com/public-api/uploads/upload-file> : `POST /upload`,
  champ `file`, types acceptés.
* <https://docs.postiz.com/public-api/integrations/list> : `GET /integrations`.
* <https://docs.postiz.com/public-api/posts/create> : `POST /posts`, `type`
  `draft` / `schedule` / `now`.
* <https://docs.postiz.com/public-api/posts/list> : `GET /posts`, états
  `QUEUE`, `PUBLISHED`, `ERROR`, `DRAFT`.
* <https://docs.postiz.com/public-api/posts/delete> : `DELETE /posts/{id}`,
  supprime tout le groupe.
* Code : [public.integrations.controller.ts](https://github.com/gitroomhq/postiz-app/blob/v2.30.1/apps/backend/src/public-api/routes/v1/public.integrations.controller.ts)
  et [posts.service.ts](https://github.com/gitroomhq/postiz-app/blob/v2.30.1/libraries/nestjs-libraries/src/database/prisma/posts/posts.service.ts) :
  réponse de création `[{"postId", "integration"}]`, réglages validés aussi en
  brouillon. [sanitize.post.content.ts](https://github.com/gitroomhq/postiz-app/blob/v2.30.1/libraries/helpers/src/utils/sanitize.post.content.ts) :
  le texte est nettoyé comme du HTML.
