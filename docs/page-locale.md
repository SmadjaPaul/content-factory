# Page web locale (PRD-211)

Une page dans le navigateur pour déposer un rush, lancer le montage, demander des
corrections par écrit, comparer les versions, valider, exporter et télécharger.
Code : `content_factory/web.py` et `content_factory/page/`. Bibliothèque standard,
aucune ressource externe.

## Lancer

Depuis la racine du dépôt, une commande :

```sh
./lancer.sh            # options : --port 8765, --racine ~/.content-factory
```

`lancer.sh` crée au besoin un environnement Python avec le paquet `mcp`
(`~/.content-factory/venv`, téléchargé de PyPI), charge `$CF_OUTILS/env.sh` et
lance la page. La commande affiche l'adresse (`http://127.0.0.1:8765/`) et prépare
les trois utilisateurs de test (Alice, Bruno, Chloé). `Ctrl+C` arrête.

| Réglage | Défaut | Rôle |
|---|---|---|
| `CF_OUTILS` | `../content-factory-nuit/outils` | MakeMyClip, modèle, `env.sh`, `verrou.sh` (voir `moteur-montage.md`) |
| `CF_NODE`, `CF_PYTHON` | par `mise` | Node 24 ; Python 3.11+ |
| `CF_VERROU` | `$CF_OUTILS/verrou.sh` | un seul rendu à la fois sur la machine |
| `CF_VENV` | `~/.content-factory/venv` | environnement avec `mcp` |
| `--racine`, `CF_WEB_RACINE` | `~/.content-factory` | données |
| `--port`, `CF_WEB_PORT` | `8765` | port sur 127.0.0.1 |
| `CF_ENVOI_MAX` | 2 Go | taille maximale d'un rush, en octets |
| `CF_AGENT_COMMANDE` | `claude -p …` | commande d'agent |
| `CF_CLAUDE` | `PATH`, puis l'application Claude (macOS) | chemin de la CLI |
| `CF_AGENT_MODELE` | `sonnet` | modèle de l'agent |
| `CF_AGENT_DELAI` | 600 | délai maximal d'une exécution de l'agent, en secondes |
| `CF_MCP_PYTHON` | le Python de `CF_VENV` | Python du serveur MCP |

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

## Accord sur une publication

Pour chaque publication préparée de la version courante, sans accord, la page montre le
format, le compte, les réglages, le texte, la date, le mode et la vidéo dont le SHA-256 est
lié à la publication. Deux gestes : « Approuver » et « Refuser » (motif obligatoire).

- Commande `approval.decide` : humain seulement, rôle `owner` ou `reviewer`. Si la
  production est encore en montage, l'accord la passe d'abord en relecture (`owner` ou
  `editor`) : un `reviewer` attend donc la demande d'approbation.
- L'accord est refusé si le contenu affiché ou le fichier vidéo a changé.
- Approuver une publication valide aussi la version. Refuser une publication refuse aussi
  la version jusqu'à un nouvel accord : « Valider cette version » redevient actif.
- Une publication refusée reste affichée avec son motif. « Approuver » lève le refus de ce
  contenu exact. Les décisions précédentes sont conservées.
- La vidéo liée est vérifiée (SHA-256 du fichier entier) à chaque requête, `Range` comprise :
  la lecture d'un gros fichier est plus lente.

## Demandes de correction

La page enregistre la demande (`<racine>/web/travaux.sqlite3`). Un fil traite les
demandes, un autre les montages, vidéos et exports : un agent lent ne retient pas
les rendus. Les demandes passent une par une, tous utilisateurs confondus. Le serveur n'interprète pas la demande :

1. il crée une délégation au nom de l'utilisateur, pour la durée du délai plus une
   minute, sans publication, création ni import ;
2. il écrit la configuration MCP (contrat de `ARCHITECTURE`, section 7), avec
   `--production <id> --outils correction` ;
3. il lance l'agent sans shell, dans un dossier vide, la demande sur l'entrée
   standard, sans aucune variable `*POSTIZ*` ;
4. il révoque la délégation, vérifie dans le journal d'audit que seule cette vidéo a
   changé, puis regarde si une version a été créée.

Commande par défaut : `claude -p --model sonnet --tools "" --strict-mcp-config
--setting-sources "" --permission-mode dontAsk`, avec `--allowedTools` limité à
`lire_montage`, `corriger`, `revenir_a` et `lister_versions`. `CLAUDE.md` et la
mémoire personnelle sont coupés (`CLAUDE_CODE_DISABLE_CLAUDE_MDS`,
`CLAUDE_CODE_DISABLE_AUTO_MEMORY`). Le flux de chaque appel (outils chargés, refus,
réponse) est gardé dans `<racine>/web/journaux/<demande>.jsonl`.

`CF_AGENT_COMMANDE` remplace toute la commande (découpée comme par un shell, sans
shell). `{mcp_config}` y désigne le fichier de configuration MCP ; les variables
`CF_MCP_CONFIG` et `CF_PRODUCTION` sont posées. **Les limites d'outils sont alors
à la charge de cette commande.**

| État | Sens |
|---|---|
| En attente, En cours | dans la file |
| Terminé | une nouvelle version existe |
| En attente d'un agent | CLI absente ou non connectée, ou paquet `mcp` absent ; bouton « Relancer » |
| Non réalisable | l'agent a fini sans rien changer ; son explication est affichée |
| Échec | panne : erreur, délai dépassé, outils absents, ni version ni explication, ou autre vidéo touchée ; la raison est affichée |

Une demande qui a déjà créé une version ne se relance pas. Au plus 10 travaux et, à part,
10 aperçus attendent par utilisateur ; au-delà, « Préparer la vidéo » se refait plus tard.

La page vérifie la connexion avec `claude auth status` et affiche la commande
`… auth login` à taper. Elle ne se connecte jamais elle-même.

## Arrêt

L'agent tourne sous une garde (`content_factory/garde.py`) : il meurt avec le serveur, même tué par
`SIGKILL`, et au plus tard 30 s après `CF_AGENT_DELAI`, même si le serveur ne répond plus.

`Ctrl+C`, `SIGTERM` et `SIGHUP` arrêtent l'agent avec le serveur. Après `SIGKILL` (ou une panne), le
démarrage suivant arrête aussi tout reste noté (PID **et** heure
de démarrage) avec son serveur MCP (commande exacte et sujet unique), révoque sa
délégation, marque la demande « interrompu » et efface les envois à moitié faits de
`depots/` et les dossiers `web/agent-*`. Entre les deux, sa délégation expire seule.

Un rendu déjà lancé peut finir seul après l'arrêt du serveur ; son export est marqué
« interrompu » au démarrage suivant.

La validation reste un geste humain dans la page : aucun outil d'agent ne l'offre.

## Tests

`python3 -m unittest tests.test_web` : moteur et agent factices. Ils couvrent les
trois utilisateurs sur chaque route qui désigne un objet, `Host`, `Origin`, cookie,
CSRF, traversée de chemin, `Range`, texte hostile et envois trop gros.

## Limites

- La liste des vidéos attend l'état de la CLI, relu au plus toutes les 30 s.
- `lancer.sh` lit un `--racine` relatif depuis le dépôt : donner un chemin absolu.
- Un seul serveur par dossier de données.
- Se déconnecter remplace le cookie ; une copie de l'ancien reste valable jusqu'à
  son expiration.
- Pas de suppression de vidéo, ni de préparation, d'envoi ou de suppression de publication
  depuis la page.
