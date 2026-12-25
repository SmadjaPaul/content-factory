# Déployer l'atelier en HTTP (PLT-1083)

L'image (`Dockerfile`) sert les outils de [serveur-mcp.md](serveur-mcp.md) en MCP
« streamable HTTP » sur `POST /mcp`. Elle n'est publiée nulle part : ce dépôt la construit
et l'essaie, le déploiement vit dans kube-ops.

## Accès

Un jeton = une personne, un espace, un agent, une délégation. Le jeton ne sort pas du client ;
le serveur ne lit que son empreinte.

```bash
openssl rand -hex 32                       # le jeton, à remettre au client (Doppler)
printf %s "$JETON" | sha256sum             # son empreinte, pour le fichier d'accès
docker run --rm -v <données>:/donnees <image> amorcer \
  --sujet <personne> --agent <agent> --expire-le 2027-01-01T00:00:00.000Z
```

`amorcer` crée l'espace et la délégation et rend `workspace_id` et `delegation_id`. Pour un
second agent du même espace : ajouter `--espace <workspace_id>`.

`/config/acces.json` :

```json
{"acces": [{"nom": "alice-rakazo", "jeton_sha256": "…", "workspace_id": "ws_…",
            "agent": "rakazo", "delegation_id": "dlg_…", "depot": "/donnees/depot/alice",
            "postmill_cle_fichier": "/secrets/postmill-alice"}]}
```

Le serveur refuse de démarrer si le fichier est vide ou mal formé, si un jeton est en double,
ou si deux espaces partagent un dépôt ou une clé Postmill. Il lit ce fichier au démarrage :
redémarrer après un changement. La délégation, elle, est relue à chaque appel.

## Variables

| Variable | Rôle | Valeur dans l'image |
|---|---|---|
| `CF_HTTP_HOTES` | `Host` acceptés, séparés par des virgules (`atelier.ns.svc:8000`) | **à fournir** |
| `CF_HTTP_ORIGINES` | `Origin` acceptées ; vide : toute requête avec `Origin` est refusée | vide |
| `POSTMILL_URL` | adresse de Postmill, en `https` (ou `http` sur l'hôte local) | vide |
| `CF_HTTP_ATTENTE` | secondes avant de répondre « en_cours » | 5 |
| `CF_HTTP_ECOUTE`, `CF_HTTP_PORT` | adresse et port | `0.0.0.0`, 8000 |
| `CF_IMPORT_MARGE_MO` | Mio gardés libres sur le volume par les imports | 2048 |
| `CF_RACINE`, `CF_HTTP_ACCES` | données, fichier d'accès | `/donnees/racine`, `/config/acces.json` |
| `MAKEMYCLIP_WHISPER_MODEL` | modèle de transcription | `/modeles/ggml-large-v3-turbo-q5_0.bin` |

## Volumes

| Montage | Accès | Contenu |
|---|---|---|
| `/donnees` | écriture | `racine/` (base SQLite, originaux, transcriptions, rendus) et `depot/<personne>/` |
| `/modeles` | lecture | `ggml-large-v3-turbo-q5_0.bin`, 574 041 195 octets ; adresse et SHA-256 dans `e2e-image-http.yml` |
| `/config` | lecture | `acces.json` |
| `/secrets` | lecture | un fichier de clé Postmill par personne (`postmill-<personne>`) |
| `/tmp` | écriture | dossier temporaire (tmpfs, 512 Mio) |

Le reste du système de fichiers est en lecture seule. Le processus tourne sous le compte
10001 (`fsGroup: 10001` sur Kubernetes).

## Santé, arrêt, ressources

- `GET /sante` (sans jeton) : 200 si les données sont inscriptibles et le modèle présent.
- `SIGTERM` : arrêt propre. Un travail en cours est abandonné ; rappeler le même outil avec les
  mêmes arguments le relance ou rend ce qui est fini.
- Mesures en CI du 24/12/2026 (conteneur limité à 2 processeurs et 4 Gio, 45 s de rush) :

| | amd64 | arm64 |
|---|---|---|
| Transcription et montage | 161 s, pic 1,14 Go | 254 s, pic 0,97 Go |
| Rendu 1080p d'environ 43 s | 51 s, pic 1,13 Go | 58 s, pic 1,02 Go |
| Taille de l'image (hors modèle) | 0,86 Go | 0,81 Go |

  Prévoir au départ 2 processeurs et 2 Gio. Une vidéo longue demande plus de disque et de temps ;
  elle n'est pas mesurée ici.

## Sauvegarde

Sauvegarder `/donnees/racine` : la base et les originaux ne se reconstruisent pas. Prendre un
instantané du volume, ou arrêter le conteneur avant de copier (base SQLite en mode WAL).

## Limites

- Un seul réplica : la base SQLite et le verrou des travaux lourds sont sur le volume.
- HTTP sans TLS : placer le serveur derrière une passerelle TLS ou le limiter au cluster.
- Les vidéos ne passent pas par HTTP : les déposer dans `/donnees/depot/<personne>/`.
  Aucun outil ne télécharge un export ; il sort par `deposer_dans_postmill`.
- Mettre une publication en file est réservé à une décision humaine : par HTTP, `publier` est
  toujours refusé à un agent. Il prépare et demande l'accord. L'image n'a ni page de validation
  ni livreur Postiz : rien ne part d'ici. Le mode local (stdio) ne change pas.
- Rappel : en mode `facultative` (défaut), un agent peut exporter et déposer dans Postmill sans
  accord humain ; le dépôt ne publie rien. En mode `obligatoire`, le dépôt est refusé sans accord,
  et aucun accord ne peut être donné depuis cette image.
- Les fichiers de `/secrets` sont lisibles par les outils de montage (même compte).
- Pas de limite de débit par jeton.

## Place sur le volume

- Au plus 3 imports en cours par accès, `importer` et `importer_depuis_postmill` ensemble.
- Une seule copie d'import à la fois par racine : la suivante attend au plus 10 s, puis est refusée (« un autre import est en cours »).
  Un import du dossier de dépôt lancé pendant un téléchargement Postmill n'attend donc pas sa fin : il est refusé
  après ces 10 s. Un import depuis Postmill attend aussi au plus 10 s un rendu, une transcription, une voix ou un
  autre import Postmill, puis est refusé (« occupé… réessaie ») avant tout téléchargement : le relancer plus tard.
- Une vidéo du dossier de dépôt déjà importée est rendue même sous la marge (rien n'est copié).
- Un import est refusé si la vidéo laisse moins de `CF_IMPORT_MARGE_MO` libres ; la place est revérifiée
  pendant la copie. Le refus ne laisse aucun fichier partiel. Aucune vidéo existante n'est supprimée.
- La marge ne borne pas les autres écritures (voix, rendus, envoi par la page locale).
