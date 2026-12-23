# Atelier local persistant (PRD-212)

`content_factory/atelier.py` est le service commun au serveur MCP et au serveur
web. `content_factory/persistance.py` garde l'état du `CommandBus` dans SQLite.

## Utiliser

```python
from content_factory.atelier import Atelier, creer_espace
from content_factory.identity import HumanPrincipal
from content_factory.moteurs import MakeMyClip

creer_espace(racine, "Alice", "alice")                      # une fois
atelier = Atelier(racine, MakeMyClip(), HumanPrincipal("alice"), depot=depot)
prod = atelier.creer_production("Démo", ratio="16:9")["production_id"]
atelier.importer(prod, "rush.mp4")                          # depuis `depot` seulement
atelier.monter(prod)                                        # version 1
atelier.corriger(prod, operations, "message d'origine", 1)  # version 2
atelier.exporter(prod, "9:16")
atelier.demander_approbation(prod)
atelier.approuver(prod, 2)                                  # humain seulement
```

L'agent reçoit un `AgentPrincipal(nom, scopes=PERMISSIONS_AGENT, delegation_id=…)` ;
un humain crée la délégation avec `atelier.deleguer(nom, expire_le=…)`.
Une instance porte un principal et un workspace (déduit, ou `workspace_id=`).

## Publier

```python
pub = atelier.preparer_publication(prod, 2, "<integration_id>", "Texte")  # exporte, n'envoie rien
atelier.publier(pub["publication_id"])      # met en file (droit publication.publish)
atelier.livrer_publications()               # humain ou tâche locale, jamais l'agent
atelier.etat_publication(pub["publication_id"])
```

Règles d'approbation, états et configuration Postiz : `docs/publication-postiz.md`.
Sans clé, la publication reste `queued` avec « en attente de configuration
Postiz ». Si le workspace impose l'approbation, un humain approuve la version,
puis le contenu exact : `approuver(prod, 2, publication_id=…)`.

## Sur disque

```text
<racine>/atelier.sqlite3                entités, audit, refus, clés d'idempotence
<racine>/<workspace>/<production>/
    originaux/<sha256>.<ext>            0400, empreinte vérifiée avant et après chaque rendu
    transcriptions/<sha256>.json        empreinte gardée en `rendition.register`
    rendus/v<version>-<ratio>.mp4       écrit d'un coup, réutilisé
```

## Règles

- Toute écriture du domaine passe par `CommandBus.execute`. `creer_espace` fait
  exception : aucune commande ne crée un workspace ni un membre.
- Une commande = une transaction `BEGIN IMMEDIATE` (WAL). Une opération à
  plusieurs commandes (version + note) est d'un seul tenant.
- `cle=` rend une opération rejouable : même clé, même résultat, aucun doublon.
- `corriger` exige la version lue (`version_attendue`) ; sinon `ConflictError`.
- La note d'une version (message, résumé) est un `review.comment.add` avec
  `anchor.type = "version"`.
- Un rendu est une tâche `render` (`task.enqueue`, `task.complete`).
- Un verrou de fichier sur la racine laisse passer une seule transcription ou un
  seul rendu à la fois.
- Un rendu n'est réutilisé que si une tâche `render` réussie porte son
  SHA-256, la version et le format ; sinon il est refait.
- Une correction passe pendant un rendu : le rendu garde sa version.
- La racine est en 0700 et ses fichiers sans accès pour les autres comptes. Le
  dépôt et la racine ne sont jamais imbriqués.
- Un message fait 2 000 caractères au plus.

## Processus tué pendant un rendu

Le verrou est libéré par le système. Le rendu suivant passe la tâche restée
`pending` en `failed`, efface les fichiers partiels et recommence. Au démarrage,
un `Atelier` efface aussi ces fichiers si aucun rendu ni aucune transcription
n'est en cours. Un disque plein donne « espace disque insuffisant ». L'outil de
rendu lancé par le processus tué (node, ffmpeg) continue seul jusqu'à sa fin :
avec `CF_VERROU`, le rendu suivant l'attend ; sans lui, les deux se chevauchent.

## Limites

- Pas d'aperçu réduit : `previsualiser` rend en pleine taille au format de la
  production (le fichier sert ensuite à `exporter`). L'adaptateur tire la taille
  de `RATIOS` ; il lui manque un paramètre, par exemple
  `rendre(..., echelle=1/3)`, qui réduit largeur et hauteur (les sous-titres
  suivent, leur taille est proportionnelle à la hauteur).
  Mesure sur 20 s de montage (M1) : 13 s en 1920×1080, 8 s en 640×360. Le
  temps d'attente du verrou (autre rendu ou transcription en cours) s'ajoute.
- Le 9:16 est recadré au centre sauf cadrage porté par le document
  (opération `cadrer`, lue par l’adaptateur MakeMyClip).
- La cadence du montage est 25 images/s, ou 50 pour une source à 49 images/s ou plus.
- Après le premier montage, on ne peut plus importer de média : ajouter une
  source à un document déjà corrigé (plans, identifiants des mots) demande une
  opération dans `correction.py`, qui n'existe pas. Créer une nouvelle production.
- Les chemins des rendus sont locaux ; rien n'est servi par réseau.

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
