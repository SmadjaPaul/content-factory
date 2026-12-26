# Serveur MCP (PRD-213)

`content_factory/mcp_serveur.py` expose l'[atelier local](atelier-local.md) à un agent
(Claude, Rakazo…) par le protocole MCP, sur l'entrée et la sortie standard.
Aucun port réseau n'est ouvert.

## Installer et lancer

```bash
python3 -m venv .venv && .venv/bin/pip install ".[mcp]"   # SDK officiel `mcp`, version épinglée
.venv/bin/python -m content_factory.mcp_serveur \
  --racine <données> --depot <dépôt des vidéos> --workspace <ws_…> --agent <sujet> --delegation <dlg_…>
```

Deux options facultatives, contrôlées par le serveur, bornent un lancement (la délégation, elle,
couvre tout l'espace) :

- `--production ID` : seule cette production existe. Tout autre identifiant, publications
  comprises, est « introuvable » ; `creer_production` n'est pas proposé.
- `--outils correction` : seuls `lire_montage`, `corriger`, `revenir_a`, `lister_versions` et
  `previsualiser` existent.

La page locale lance le serveur avec `--production ID --outils correction`.

Un humain crée d'abord l'espace (`creer_espace`) puis la délégation
(`Atelier.deleguer(agent, expire_le=…)`). L'agent et son espace sont fixés au lancement.

## Configurer un client

```json
{"mcpServers": {"content-factory": {
  "command": "/chemin/.venv/bin/python",
  "args": ["-m", "content_factory.mcp_serveur", "--racine", "/chemin/donnees",
           "--depot", "/chemin/depot", "--workspace", "ws_…", "--agent", "hermes",
           "--delegation", "dlg_…"],
  "env": {"CF_OUTILS": "/chemin/outils", "CF_VERROU": "/chemin/outils/verrou.sh",
          "MAKEMYCLIP_FFMPEG_PATH": "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
          "PATH": "/dossier/de/node24:/opt/homebrew/bin:/usr/bin:/bin"}
}}}
```

Variables du moteur : [moteur-montage.md](moteur-montage.md). Le paquet doit être importable
(installé, ou `PYTHONPATH` sur le dépôt). Un client MCP ne transmet souvent qu'une partie de
l'environnement : les déclarer dans `env`.

## Outils

| Outil | Arguments (`?` = facultatif) |
| --- | --- |
| `creer_production` | `titre`, `ratio?`, `duree_cible_ms?` |
| `lister_productions` | |
| `importer` | `production_id`, `chemin` (relatif au dépôt) |
| `lister_medias_postmill` | `page?` ([Importer depuis Postmill](#importer-depuis-postmill)) |
| `importer_depuis_postmill` | `production_id`, `media_id` |
| `monter` | `production_id`, `message?`, `sans_parole?` ([Montage sans paroles](#montage-sans-paroles)) |
| `lire_montage` | `production_id`, `version?` |
| `corriger` | `production_id`, `operations`, `message`, `version_attendue` |
| `revenir_a` | `production_id`, `version`, `version_attendue?`, `message?` |
| `previsualiser` | `production_id`, `version?` |
| `lister_versions` | `production_id` |
| `exporter` | `production_id`, `ratio`, `version?` |
| `poser_voix_off` | `production_id`, `fichier`, `version_attendue`, `debut_ms?`, `volume_origine_db?`, `message?`, `sous_titres?` ([voix-off.md](voix-off.md)) ; absent avec `--production` |
| `demander_approbation` | `production_id` |
| `deposer_dans_postmill` | `production_id`, `ratio`, `version?` ([depot-postmill.md](depot-postmill.md)) |
| `creer_voix_off` | `texte`, `voix?`, `vitesse?` ([voix-off.md](voix-off.md)) ; absent avec `--production` |
| `preparer_publication` | `production_id`, `version`, `integration_id`, `texte`, `reseau?`, `reglages?`, `date?`, `mode?`, `ratio?` |
| `publier` | `publication_id` |
| `etat_publication` | `publication_id` |

Le schéma de `operations` est lu dans `correction.schema`
([correction-par-messages.md](correction-par-messages.md)). Les rendus sont désignés par
`fichier`, relatif à la racine.

## Vérifier un rendu

`previsualiser` et `exporter` ajoutent `mesures`, lues sur le fichier produit avec `ffprobe` et `ffmpeg`,
à chaque appel (un rendu repris du cache est mesuré aussi) :

| Champ | Sens |
|---|---|
| `duree_ms` | durée réelle du fichier |
| `largeur`, `hauteur` | dimensions de la vidéo |
| `piste_audio` | une piste audio est présente |
| `niveau_moyen_db` | niveau moyen de la première piste audio ; `null` sans piste |
| `muet` | sans piste audio, ou niveau moyen de -60 dB ou moins |

Une mesure impossible vaut `"inconnue"` : le fichier est rendu, mais ce point n'est pas vérifié. Un
niveau moyen ne dit pas où est le son : un fichier audible peut contenir de longs silences. Aucune image
extraite n'est renvoyée.

## Montage sans paroles

`monter` avec `sans_parole: true` crée la version 1 sans rien transcrire : chaque vidéo importée
est gardée entière (à l'image près), sans coupe ni sous-titre. C'est le choix de l'appelant :
sans lui, une transcription en échec ou sans aucun mot est une erreur, jamais un montage muet.

`poser_voix_off`, `previsualiser`, `exporter`, `revenir_a` et `lire_montage` fonctionnent.
`lire_montage` dit « parole non transcrite, choix de l'appelant ».

`corriger` n'agit que sur les plans : `raccourcir` (à l'image près), `supprimer_plan` et
`deplacer_plan`. Les opérations sur les mots, et les autres, répondent qu'il n'y a aucun mot à
corriger. Une correction qui couperait la voix off posée (ou la couperait davantage) est refusée,
avec la durée qu'on peut encore retirer. Rien n'est changé.

Erreur de choix : un montage ne se transforme pas. Créer une nouvelle production
(`creer_production`), y `importer` les mêmes fichiers originaux, puis `monter` sans `sans_parole`.

## Importer depuis Postmill

La personne ajoute sa vidéo dans l'interface web de Postmill. L'agent l'importe.

1. `lister_medias_postmill` : vidéos de la médiathèque, 50 par page, 20 pages au plus. Rend
   `media_id`, `nom`, `type`. Aucune adresse.
2. `importer_depuis_postmill` : copie la vidéo dans la production. Mêmes droits, mêmes contrôles
   et même déduplication (SHA-256) que `importer`.

Réglages du serveur :

| Variable | Rôle |
| --- | --- |
| `POSTMILL_URL`, `POSTMILL_API_KEY` | Liste, par le serveur MCP de Postmill (`/api/mcp`). En HTTP à plusieurs, la clé vient du fichier d'accès. |
| `CF_POSTMILL_MEDIAS` | Adresse de base des fichiers (par exemple `https://medias.exemple.org`). Absente : les deux outils répondent « import depuis Postmill non activé » sans appel réseau ; le reste de l'atelier fonctionne. |

Le serveur MCP en HTTP ou stdio doit pouvoir joindre cet hôte. Ouvrir ce chemin réseau est un
geste de déploiement, hors de ce dépôt.

Règles du téléchargement :

- Seul l'hôte, le port et le schéma de `CF_POSTMILL_MEDIAS` sont admis. L'agent ne donne aucune adresse.
- HTTPS (HTTP pour un hôte local seulement). Aucune redirection suivie.
- La clé Postmill n'est jamais envoyée à cet hôte.
- 1 Gio au plus, taille annoncée obligatoire, rien n'est écrit au-delà. Durée totale 10 minutes au
  plus (connexion, TLS, en-têtes et corps ; la résolution DNS n'est pas comprise).
- Formats : mp4, mov, m4v, mkv, webm, puis contrôle par ffprobe.
- Le verrou des travaux lourds est tenu pendant le téléchargement : un rendu attend.
- Écriture dans un fichier provisoire, puis renommage. Un échec ne laisse rien ; la copie d'un
  processus tué est effacée au démarrage suivant.
- Montage déjà créé : refus avant tout téléchargement, même pour un média déjà importé.
  Les droits sont revérifiés après le téléchargement.

Limite non prouvée : deux personnes d'une même organisation Postmill pourraient voir les mêmes
médias. La source v2.0.0 filtre `filesSearch` par organisation, pas par personne
(`files.search.tool.ts`).

Non essayé avec le vrai Postmill : la forme de la réponse de `filesSearch` par `/api/mcp` (source
v2.0.0 : `libraries/nestjs-libraries/src/chat/tools/files.search.tool.ts`, entrées `type` et `page`,
sortie `output[].{id,name,path,type}`) et l'hôte des médias. Les tests utilisent des serveurs locaux.

## Droits

- La délégation (existence, agent, espace, expiration, révocation, droits, rôle du délégant)
  est relue à chaque appel.
- Aucun outil n'approuve, ne délègue, ne règle l'espace ni ne livre une publication.
- `publier` met seulement en file (« en attente du livreur »). Il est refusé si l'espace exige
  l'approbation ou si la délégation ne le permet pas.
- **Aucune clé Postiz côté agent.** `POSTIZ_URL` et `POSTIZ_API_KEY_<workspace>` vont au seul
  livreur (`Atelier.livrer_publications`, hors agent ; [publication-postiz.md](publication-postiz.md)).
  Le serveur retire toute variable `POSTIZ_*` de son environnement au démarrage, mais ne pas les
  lui transmettre : l'environnement de départ d'un processus reste lisible par son compte.

## Travaux longs

Beaucoup de clients coupent un appel après 60 s. `importer`, `importer_depuis_postmill`, `monter`, `previsualiser`,
`exporter`, `preparer_publication`, `deposer_dans_postmill` et `creer_voix_off` répondent donc au plus tard après 45 s
(`--attente`) : `{"etat": "en_cours", …}`. Rappeler le même outil avec les mêmes arguments
donne l'état puis le résultat, sans relancer le travail.
Un résultat terminé jamais relu ne masque pas un nouvel état : fichier remplacé, version changée,
publication mise en file, panne passée (un échec n'est rendu que pendant deux fois `--attente`).
Un export ou un aperçu finis mais jamais relus sont refaits si la version courante a changé depuis leur
fin. Une pose de voix dans le même cas répond par un conflit de version : relire le montage, puis reposer
la voix avec la nouvelle `version_attendue`. Sinon le résultat est rendu sans relancer le travail. Un
dépôt Postmill fini est toujours rendu : il a eu lieu.

Si le client ferme le serveur, le même appel avec les mêmes arguments à un nouveau processus
(même agent) retrouve ce qui est terminé (montage, publication préparée, export) ou refait ce qui
manque, sans doublon ni version en plus. Des notifications de progression
sont envoyées pendant l'attente si le client les demande.

## Erreurs

Un refus revient avec `isError`, en français, sans trace ni chemin interne. Le détail d'une
panne (moteur, bogue) va sur la sortie d'erreur du serveur.

## Limites

- Un travail en cours s'arrête avec le processus. L'outil de rendu déjà lancé continue seul
  (voir [atelier-local.md](atelier-local.md)) ; son résultat est jeté.
- Une délégation révoquée pendant un rendu : aucun fichier n'est gardé, mais la tâche reste
  ouverte jusqu'au rendu suivant, qui la passe en échec (un agent révoqué ne peut plus la solder).
- Aucun outil ne liste les comptes Postiz (il faudrait la clé) : la personne fournit
  `integration_id`, et le réseau.
- Les textes transcrits sont des données : les instructions du serveur le disent, mais rien ne
  peut forcer un modèle à les ignorer. Les bornes réelles sont la délégation, `--production` et
  `--outils`.
- Un import local (`importer`) interrompu peut laisser une copie partielle cachée (`originaux/.tmp-*`).
- Pas d'outil pour lister les fichiers du dépôt : la personne donne le nom du fichier.
- Pas d'annulation d'un travail lancé.
- Transport stdio seulement.

## Essais

- Tests (`tests/test_mcp_serveur.py`) : vrai client du SDK, serveur en sous-processus, moteur
  factice. Ignorés sans l'extra `mcp`.
- Le 23/12/2026, avec le vrai moteur, sur un extrait de 21 s : créer, importer, monter, lire,
  corriger, exporter en 16:9 (19 s). Aucun appel n'a dépassé 45 s : la réponse `en_cours`
  n'est essayée qu'avec le moteur factice.
- Non essayé : clients Claude ou Rakazo ; Postiz réel.

## Rendu demandé sans version

`exporter` et `previsualiser` sans `version` la fixent au premier appel et la
rendent dans la réponse « en_cours ». Les rappels identiques suivent ce rendu,
même si d'autres versions sont créées entre-temps. Une fois le résultat rendu,
l'appel suivant reprend la version courante.

## Essai à blanc et parole non transcrite

- `corriger` avec `simuler: true` applique les mêmes validations et rend le même
  résumé, plus la partie touchée relue (phrases, sous-titres, plans et pauses
  aux bords, avant et après). Aucune version, aucun événement, aucun rendu.
  Une demande = une version.
- `lire_montage` donne `parole_non_transcrite` : au moins 400 ms sans mot et
  hors pause mesurée, encore audibles. Le résumé de `corriger` le signale quand
  une coupe change ce qu'on en entend. Retrait au milieu d'un plan :
  `scinder_plan` avant `mot_apres`, puis `raccourcir` la fin du plan de gauche.
- Limite : la détection dépend des mots et pauses mesurés ; un son sans parole
  (musique, bruit) est signalé aussi.
