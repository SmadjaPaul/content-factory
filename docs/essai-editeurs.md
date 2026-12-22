# Essai de deux éditeurs : OpenChatCut et MakeMyClip

Essai du 22 décembre 2026, en conteneur Linux (4 cœurs, sans GPU). Médias synthétiques seulement.
Protocole pour l'essai réel : [essai-editeurs-protocole-mac.md](essai-editeurs-protocole-mac.md).

> **Décision de Paul du 22/12/2026** (PRD-207, le soir, après cet essai) : **MakeMyClip est retenu**,
> derrière un adaptateur remplaçable, avec **correction par messages**. HyperFrames fait l'habillage.
> Pourquoi : cet essai conseillait OpenChatCut pour la correction à la souris, qui n'est plus le besoin ;
> et OpenChatCut exige un onglet ouvert et 11 Go au rendu.
> Le verdict ci-dessous et le protocole Mac (ordre des outils) sont donc dépassés. Les mesures restent valables.
> L'isolation des utilisateurs par la plateforme reste une hypothèse NOT_TESTED.

## Verdict (dépassé, voir la décision ci-dessus)

**Aucun des deux pour un service partagé de 50 personnes.** Les deux sont des outils locaux, pour une
personne, sans compte ni séparation des projets.

Pour l'essai réel sur Mac avec un créateur : **essayer OpenChatCut d'abord, sans rien construire
dessus**. Son interface est la seule où une personne non technicienne peut corriger une coupe : elle
tire le bord du plan et la suite se recolle. Dans MakeMyClip, la même correction laisse un trou qui
bloque l'export.

MakeMyClip est meilleur pour la préparation par l'agent : plus léger, hors ligne, transcription plus
juste, son mis à niveau. S'il faut un plan B, il prépare le montage et exporte un FCPXML, que l'on
finit dans un logiciel de montage du commerce. Cette suite n'est pas encore testée.

Ni l'un ni l'autre n'a d'interface en français. C'est le premier risque de l'essai réel.

## Tableau comparatif

PASS : vu fonctionner dans cet essai. FAIL : essayé, ne marche pas ou ne suffit pas. NOT_TESTED : pas essayé.

| Critère | OpenChatCut | MakeMyClip |
|---|---|---|
| Installation sans GPU | **PASS** : 28 s, 1,9 Go | **PASS** avec réglages : 4 s, 387 Mo, mais FFmpeg et whisper.cpp à installer à la main |
| Image Docker | NOT_TESTED (pas de démon Docker) | NOT_TESTED (aucune fournie) |
| Import (H.264, HEVC, rotation) | **PASS** : 8 plans en 1,4 s | **PASS** : 0,4 s par plan |
| Transcription française | **PASS** avec réserves : exige jsDelivr au premier chargement, français à choisir à la main | **PASS** : 84 s pour 218 s de plans, hors ligne |
| Erreur de mots, 5 plans calmes | 5,2 % | 2,6 % |
| Erreur de mots, plan bruyant | 14,3 % | 12,7 % |
| Montage par agent | **PASS** en calculant les coupes ; **FAIL** par le texte (voir plus bas) | **PASS** |
| Reprise ratée retirée automatiquement | NOT_TESTED | **FAIL** : `remove-retakes` répond « Nothing to cut » |
| Reprise ratée retirée par l'agent | **PASS** | **PASS** (`cut-words`) |
| Coupes en pleine parole, réglage par défaut | sans objet : l'agent choisit les marges | **FAIL** : 9 bords sur 48 |
| Coupes en pleine parole, réglage ajusté | **PASS** : 0 sur 61 (marge de 0,4 s avant) | **PASS** à une près : 1 sur 44, 26 ms |
| Correction d'une seule coupe | **PASS** : 1 segment modifié sur 32, la suite se recolle | **FAIL** : laisse un trou qui bloque l'export |
| Annulation par l'agent | **FAIL** : efface tout le montage, sans rétablir | **PASS** |
| Reprise manuelle | **PASS** : bord du plan tiré à la souris, la suite se recolle | **PASS** avec réserves : secondes à taper, trou à refermer à la main |
| Interface en français | **FAIL** : en, it, ko, ru, th, zh | **FAIL** : anglais seulement |
| Persistance après redémarrage | **PASS** (SQLite) | **PASS** (fichiers JSON) |
| Export 16:9 | **PASS** avec réserve : 379 s pour 137 s, damier visible derrière les plans verticaux | **PASS** : 290 s pour 147 s de vidéo |
| Export 9:16 | **PASS** : 466 s environ, recadré au centre | **PASS** : 350 s, recadré au centre |
| Sous-titres incrustés | **FAIL** hors ligne ; NOT_TESTED avec réseau | **PASS** |
| Niveau sonore | **FAIL** : ignore le son des vidéos | **PASS** : de −26,3 à −14,1 LUFS |
| Réduction du bruit | **PASS** : bruit −7 dB, voix −0,7 dB (un plan) | **FAIL** : absente |
| FCPXML bien formé | **PASS** : 32 segments | **PASS**, à exporter avant tout recadrage |
| FCPXML ouvert dans Final Cut ou Resolve | NOT_TESTED | NOT_TESTED |
| Originaux inchangés (SHA-256) | **PASS** | **PASS** |
| Plusieurs utilisateurs | **FAIL** | **FAIL** |

## Mesures

| Mesure | OpenChatCut | MakeMyClip |
|---|---|---|
| Commit | `bc6aaaf4f94914d997b1c20452a11bba00301091` (21/12/2026) | `c1873ff7c2737f5a90311c73d1d63085acde40b4` (16/12/2026) |
| Mémoire au repos | serveur 1,8 Go, et l'onglet du navigateur | sans objet (commande) |
| Mémoire maximale, transcription | onglet 4,4 à 5,8 Go | 0,9 Go |
| Mémoire maximale, rendu | 11,2 Go au total (serveur, onglet et rendu) | 0,65 Go |
| Durée du montage | 137 s, 32 segments | 147 s, 24 segments |
| Modèle « small » | 1,28 Go à télécharger | 0,49 Go |
| Outils MCP | 134 (275 Ko de schémas), 46 sans navigateur | 9 (44 Ko) |

Les rendus des deux outils ont tourné en partie pendant d'autres travaux. Leur durée est donc une borne haute.
Le son de l'export 16:9 d'OpenChatCut correspond au montage voulu sur les 32 segments (corrélation ≥ 0,947).

## Ce qui n'a pas marché

### OpenChatCut

- **Couper par le texte ne coupe pas la vidéo.** `apply_script` sans la reprise ratée répond
  `ok:true` et annonce 19 mots supprimés. `clean_script` aussi. L'export contient toujours « Non,
  pardon, je recommence ». Le code n'applique ces coupes qu'aux clips audio
  (`src/transcript/edit.ts`, `itemWindow`). Seule la fiche de `delete_text` le dit : « deleting its
  words cuts NOTHING ». Le README annonce pourtant des « text-based cuts ».
- Après ces fausses coupes, `find_transcript` donne des positions fausses sur la timeline.
- `apply_script` a aussi retiré le plan d'ambiance entier, que l'agent n'avait pas touché, et a
  laissé un trou de 6 s.
- `undo_last_change` a annulé le dernier changement du projet, pas le brouillon de l'agent. Les 32
  clips ont disparu. `redo_last_change` répond `nothing to redo`. Un historique des versions existe,
  mais il n'a pas été essayé.
- Transcription hors ligne : `no available backend found […] Failed to fetch`. Le moteur est chargé
  depuis `cdn.jsdelivr.net`, malgré le nom « local ». Pour continuer hors ligne, l'essai a servi le
  même fichier depuis `node_modules`.
- `transcribe_track` sur 7 plans : `cancelled` après 180 s. Le travail continuait pourtant et a abouti.
- Les clips ajoutés ensuite n'héritent pas de la transcription. Chaque segment est retranscrit, à
  environ 33 s l'un.
- `normalize_loudness` : `normalized: []`, avec une note en chinois disant qu'il n'y a pas de clip audio.
- L'export 16:9 incruste le **damier gris de l'éditeur** derrière les plans verticaux
  (`GRID`, `src/editor/TimelineComposition.tsx:298`). Il faut penser à poser un fond sur chaque plan.
- `remove_silence` est désactivé par défaut. Une fois activé, il ne trouve rien à −26 dB et 16,6 s à −20 dB.
- Une session MCP perdue verrouille le projet : `An edit session is already active`. Recharger la page
  ne suffit pas, il a fallu redémarrer le serveur.
- Transcription, rendu et export exigent un onglet ouvert. Un agent ne peut pas travailler seul la nuit.
- Dès qu'il y a des sous-titres, l'export hors ligne échoue : `Failed to fetch`. Le rendu charge les
  polices depuis `fonts.gstatic.com`. Sans sous-titres, l'export hors ligne marche.
- Une correction dans l'interface rend périmée la session de l'agent, qui doit se reconnecter.
- Le FCPXML déclare aussi les plans verticaux en 1920×1080. Leur sens est à vérifier.
- Plusieurs messages restent en chinois avec l'interface en anglais.

### MakeMyClip

- `clip timeline trim` ne décale pas la suite. L'export est alors refusé : `Timeline gap between […]
  positioned gaps/overlaps are not supported yet`. Même résultat dans l'interface. Avec 24 segments,
  il faut déplacer un à un tous les clips qui suivent.
- `clip timeline silence` au réglage par défaut coupe des mots, par exemple « réservez vite ». À 0,2 il
  n'en coupe plus. Il ne trouve aucune pause dans le plan bruyant.
- L'interface refuse les médias hors du dossier de travail : `Refusing to read […] outside the
  workspace`. La ligne de commande, elle, les accepte.
- Le FFmpeg fourni pour Linux n'a pas `drawtext` : ni titre ni sous-titre sans FFmpeg du système.
- L'export FCPXML est refusé après un recadrage, un fond flou ou un zoom.
- Le plan de téléphone tourné est déclaré en 1920×1080 dans le FCPXML. Son sens est à vérifier.
- Un plan sans parole produit du texte inventé. Il faut l'écarter avant les sous-titres.

### Limites de l'essai

- Sous-titres d'OpenChatCut avec réseau : le navigateur de rendu a refusé le certificat du proxy du
  conteneur (`ERR_CERT_AUTHORITY_INVALID`). C'est une limite de l'essai, pas de l'outil.
- L'auto-recadrage qui suit le sujet (`auto_reframe`) et les serveurs derrière un vrai proxy OIDC : NOT_TESTED.
- La page des versions de whisper.cpp et sourceforge.net ont répondu 403. Rien n'a été contourné :
  whisper.cpp v1.9.2 a été compilé depuis ses sources.
- Voix de synthèse et images de mire : le son réel d'une salle sera plus dur.
- L'agent était piloté par des scripts. La qualité des choix d'un agent autonome n'est pas mesurée.
- Transcription d'OpenChatCut sans GPU. Un Mac, ou l'application de bureau, devrait être plus rapide.

## Écarts constatés sur Mac (23/12/2026)

Mac M1 à 8 Go. Relevés à l'installation des outils pour la V1 locale, hors de cet essai. MakeMyClip est au
même commit (`c1873ff7`), HyperFrames à la même version (0.10.60).

- **Horodatages Whisper** (whisper.cpp 1.9.6, modèle « small ») : sans détection de voix (VAD), jusqu'à
  environ 2 s d'erreur après une pause. La VAD Silero corrige l'essentiel. Le premier mot après une pause
  peut encore être daté avant elle, et un mot peut « avaler » la pause. Contrôler les coupes à l'écoute.
- Whisper supprime les hésitations (« euh ») : on ne peut pas les couper par les mots.
- `timeline check` n'a signalé aucune coupe sur les essais : il ne suffit pas à valider un montage.
- **FFmpeg Homebrew** : la formule `ffmpeg` n'a ni `drawtext` ni `subtitles`. Installer `ffmpeg-full`
  (keg-only) et vérifier que le `ffmpeg` du `PATH` est celui-là. `fabrique_jeu_essai.py` en a besoin.
- Annulation : utiliser `clip timeline undo`. `clip undo` (journal de session) a retiré l'import d'un média.
- `clip timeline remove` laisse aussi un trou, comme `trim`. `cut-words` et `silence` referment.

## Licence, sécurité et exploitation

| Point | OpenChatCut | MakeMyClip |
|---|---|---|
| Licence | AGPL-3.0-or-later : une version modifiée offerte par le réseau doit publier ses sources | MIT |
| Dépendances à surveiller | Remotion (non libre), `@github/copilot` (propriétaire), un paquet `UNLICENSED`, FFmpeg GPL | FFmpeg GPLv3 ; version « nonfree » sur Mac Apple Silicon, non redistribuable |
| Télémétrie | aucun envoi trouvé. L'agent intégré note les frictions dans le navigateur, avec consigne de ne pas le dire | aucune trouvée |
| Appels sortants | GitHub (version), Google Fonts au rendu, jsDelivr, modèles ; fournisseurs d'IA si une clé est saisie | aucun trouvé |
| Clés | aucune avec un agent MCP externe ; une clé pour l'agent intégré | aucune |
| Proxy OIDC | possible par proxy local, mais tout utilisateur voit tous les projets et reçoit le jeton MCP | l'API répond 403 si l'hôte n'est pas `localhost` ; il faut réécrire l'hôte |
| Activité | depuis le 20/07/2026, 1 285 commits, environ 15 contributeurs, un auteur à 75 % ; édition Pro payante | depuis le 27/05/2026, 533 commits, 522 par une seule personne |

Les deux projets ont moins de six mois. Pour 50 personnes, il faudrait une instance isolée par personne.

### Remotion

Conditions lues dans `LICENSE.md` (4.0.542) et sur remotion.dev le 22/12/2026 :

- Gratuit pour une personne seule, une entreprise de 3 salariés au plus, une association à but non
  lucratif ou une évaluation.
- Le seuil compte **l'effectif de l'organisation**, pas le nombre d'utilisateurs de l'outil. Cinquante
  utilisateurs ne créent donc pas à eux seuls une obligation. C'est le statut de l'exploitant qui compte.
- Au-delà : 25 $ par mois et par poste (Creators), ou 0,01 $ par rendu avec 100 $ par mois au minimum
  (Automators). Un éditeur vidéo mis à disposition relève d'Automators. Enterprise : dès 500 $ par mois.
- Organismes publics, écoles et groupements professionnels : autorisation écrite nécessaire.
- La version 5.0 compte aussi fondateurs et prestataires, et rend obligatoire la déclaration d'usage
  pour Automators.

La compatibilité entre l'AGPL et la licence de Remotion est une question juridique ouverte.

## HyperFrames : charte, miniature, image LinkedIn

**PASS.** Une feuille `charte.css` et deux pages HTML donnent une miniature 1280×720 et une image
LinkedIn 1200×627. Chaque image prend 2,5 s et 0,4 Go. Sources :
[`scripts/essai-editeurs/charte/`](../scripts/essai-editeurs/charte/).

- Version 0.10.60, Apache-2.0, installée en 5,5 s (118 Mo).
- **Télémétrie active par défaut** vers PostHog, après un premier lancement sans envoi. Mettre
  `HYPERFRAMES_NO_TELEMETRY=1` ou lancer `hyperframes telemetry disable`.
- Sans `index.html`, l'outil affiche « No composition found » puis produit quand même l'image.
- L'outil remplace les polices par les siennes. Fixer les fichiers de police de la compagnie dans la charte.
- L'intégration animée dans un éditeur (titres, génériques) : NOT_TESTED.

## Reproduire

```bash
python3 scripts/essai-editeurs/fabrique_jeu_essai.py --help
python3 scripts/essai-editeurs/mesure_coupes.py <jeu> <segments.json>
cd scripts/essai-editeurs/charte
HYPERFRAMES_NO_TELEMETRY=1 npx hyperframes@0.10.60 snapshot miniature.html --at 0 --no-end -o sortie
```

Jeu d'essai : 8 plans, 288 s, 93 Mo, fabriqué en 50 s. Il contient deux plans HEVC, un plan tourné par
métadonnée, un plan vertical, un plan bruyant, un plan inutile, une ambiance et une reprise ratée.
Voix Piper 1.9.2 : siwis (CC BY 4.0), upmc (CC BY-SA 4.0), gilles (CC0). Images et bruits calculés par
FFmpeg. Aucun média n'est dans Git. Les coupes sont comparées à la voix pure, pas à la transcription.

Installation, dans un dossier jetable et sans secret :

```bash
# OpenChatCut, Node ≥ 24.22.1
ONNXRUNTIME_NODE_INSTALL=skip npm ci --registry=https://registry.npmjs.org/ --replace-registry-host=always
# MakeMyClip, Node ≥ 24 ; ensuite MAKEMYCLIP_FFMPEG_PATH et MAKEMYCLIP_WHISPER_PATH
pnpm install --frozen-lockfile && pnpm build
```

## Décisions pour Paul (tranchées ou sans objet)

Liste gardée telle qu'au moment de l'essai. Depuis la décision du 22/12 au soir :
1 sans objet (MakeMyClip est retenu) ; 2 tranchée (plateforme à 3 personnes, puis 10 à 20, qui sépare
les utilisateurs) ; 3 et 4 sans objet tant qu'OpenChatCut n'est pas utilisé. L'interface en anglais de
MakeMyClip n'est pas jugée : la correction se fait par messages.

1. Lancer l'essai réel sur Mac avec OpenChatCut ? Recommandation : oui, avec un seul créateur.
2. Abandonner pour l'instant l'idée d'un service partagé à 50 ? Recommandation : oui. Il faudrait une
   instance par personne, donc du code et de l'exploitation.
3. Quel est le statut de l'organisation qui exploitera l'outil : association, entreprise, effectif ?
   La licence Remotion en dépend.
4. L'interface en anglais est-elle acceptable pour le créateur ? Si non, aucun des deux ne convient.
