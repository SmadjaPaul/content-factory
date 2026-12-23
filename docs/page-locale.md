# Page web locale (PRD-211)

Une page dans le navigateur pour déposer un rush, lancer le montage, demander des
corrections par écrit, comparer les versions, valider, exporter et télécharger.
Code : `content_factory/web.py` et `content_factory/page/`. Bibliothèque standard,
aucune ressource externe.

## Lancer

Depuis la racine du dépôt, avec les outils vidéo (ffmpeg, whisper, MakeMyClip,
voir `moteur-montage.md`) :

```sh
source /chemin/outils/env.sh
export CF_VERROU=/chemin/outils/verrou.sh   # un seul rendu à la fois sur la machine
mise exec node@24 python@3.12 -- python3 -m content_factory.web
```

La commande affiche l'adresse (`http://127.0.0.1:8765/`). Elle prépare les trois
utilisateurs de test (Alice, Bruno, Chloé), un espace chacun. `Ctrl+C` arrête.

| Réglage | Défaut | Rôle |
|---|---|---|
| `--racine`, `CF_WEB_RACINE` | `~/.content-factory` | données |
| `--port`, `CF_WEB_PORT` | `8765` | port sur 127.0.0.1 |
| `CF_ENVOI_MAX` | 2 Go | taille maximale d'un rush, en octets |
| `CF_AGENT_COMMANDE` | `claude -p …` | commande d'agent |
| `CF_CLAUDE` | `claude` | chemin de la CLI quand elle n'est pas dans le `PATH` |
| `CF_AGENT_DELAI` | 600 | délai de l'agent, en secondes |
| `CF_MCP_PYTHON` | ce Python | Python du serveur MCP (avec l'extra `mcp`) |

## Ce n'est pas une authentification

Le choix d'un utilisateur de test ne demande aucune preuve. Toute personne qui
utilise le navigateur, et tout programme de la machine qui appelle le port, peut
choisir n'importe quel utilisateur. L'isolement protège les espaces **entre
sessions** ; il ne protège pas contre la personne devant l'écran ni contre un autre
compte de la machine. N'exposez jamais ce port (pas de tunnel, pas de proxy).

## Protections

- Écoute sur `127.0.0.1` seulement. `Host` exact (`127.0.0.1:<port>` ou
  `localhost:<port>`) ; `Origin` identique, obligatoire en `POST`.
- Cookie signé (HMAC-SHA256), `HttpOnly`, `SameSite=Strict`, 12 h. Jeton
  anti-CSRF lié à la session sur chaque `POST`.
- CSP `default-src 'none'`, scripts et styles du serveur seulement. La page écrit
  tout texte avec `textContent`.
- Envoi écrit sur le disque par blocs, taille annoncée obligatoire et bornée.
  Le nom envoyé ne sert qu'à lire l'extension ; le fichier prend un nom au hasard,
  puis son SHA-256.
- Aucun chemin interne dans les réponses. Le détail technique va dans le terminal.
- Chaque objet est cherché dans l'espace de l'utilisateur ; celui d'un autre
  répond « introuvable », comme un objet absent.

## Demandes de correction

La page enregistre la demande (`<racine>/web/travaux.sqlite3`). Un seul fil traite
les montages, vidéos, exports et demandes, un par un. Le serveur n'interprète pas
la demande :

1. il crée une délégation au nom de l'utilisateur, pour la durée du délai plus une
   minute, sans publication, création ni import ;
2. il écrit la configuration MCP (contrat de `ARCHITECTURE`, section 7) dans un
   dossier temporaire ;
3. il lance l'agent sans shell, la consigne et la demande sur l'entrée standard ;
4. il révoque la délégation, puis regarde si cet agent a créé une version.

Commande par défaut : `claude -p` avec `--tools ""` (aucun outil intégré),
`--strict-mcp-config`, `--setting-sources ""`, `--permission-mode dontAsk` et
`--allowedTools` limité à `lire_montage`, `corriger`, `revenir_a` et
`lister_versions` du serveur `content_factory`.

`CF_AGENT_COMMANDE` remplace toute la commande (découpée comme par un shell, sans
shell). `{mcp_config}` y désigne le fichier de configuration MCP ; les variables
`CF_MCP_CONFIG` et `CF_PRODUCTION` sont posées. **Les limites d'outils sont alors
à la charge de cette commande.**

| État | Sens |
|---|---|
| En attente, En cours | dans la file |
| Terminé | une nouvelle version existe |
| En attente d'un agent | agent ou serveur MCP absent ; bouton « Relancer » |
| Échec | erreur, délai dépassé ou aucune nouvelle version ; la raison est affichée |

Au redémarrage, un travail interrompu passe en échec (sauf une demande qui avait
déjà créé sa version) et les demandes en attente d'agent repartent.

La CLI `claude` doit être connectée (`claude` puis `/login` dans un terminal) et la
page lancée depuis ce terminal : un programme lancé depuis une session de
l'application Claude n'utilise pas sa connexion. La page affiche alors « agent non
connecté ».

La validation reste un geste humain dans la page : aucun outil d'agent ne l'offre.

## Tests

`python3 -m unittest tests.test_web` : moteur et agent factices. Ils couvrent les
trois utilisateurs sur chaque route qui désigne un objet, `Host`, `Origin`, cookie,
CSRF, traversée de chemin, `Range`, texte hostile et envois trop gros.

## Limites

- Un seul serveur par dossier de données.
- Se déconnecter remplace le cookie ; une copie de l'ancien reste valable jusqu'à
  son expiration.
- Pas de suppression de vidéo ni de publication depuis la page.
- Le paquet installé par `pip` n'inclut pas `content_factory/page/` : lancer
  depuis le dépôt.
