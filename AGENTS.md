# content-factory — point d'entrée agent

Spécifications et, plus tard, code de Content Factory : production de vidéo sociale (ingestion de rushes, transcription whisper.cpp, agent éditorial, montage, revue humaine, publication via Postiz, API et OIDC). Ce dépôt ne contient ni déploiement ni manifest Kubernetes : ils vivent dans kube-ops.

Domaine : aucun adapté dans `taxonomy.yaml` (pas de domaine « contenu ») ; produit servi : `professionnel` (le plus proche). Projet Linear : « Content Factory ».

## Prendre un ticket

Les tickets Linear passent par le skill `harness-core:take-ticket` de
[agent-harness](https://github.com/SmadjaPaul/agent-harness). Charger le contexte Atlas avec
`python3 scripts/ticket_context.py --domain agents --system professionnel` depuis
[Atlas](https://github.com/SmadjaPaul/Atlas), puis revenir ici. Les règles communes
(worktree depuis `origin/main`, une branche `claude/<sujet>` et une PR par ticket, commits en
français, aucun secret, politique de merge) vivent dans le `CLAUDE.md` du harness ; elles ne
sont pas répétées ici.

Tickets : PRD-207 (POC vertical, coordonne les lots), PRD-208 (modèle de production et contrat de montage), PLT-870 (ingestion média), PLT-871 à PLT-873 et PRD-209 à PRD-213.

## Commandes

- Pile : Python 3.12, bibliothèque standard uniquement ; extras optionnels dans `pyproject.toml` (la CI installe `.[mcp]`).
- Tests : `python3 -m unittest discover -s tests -t .` (sans extra, les tests qui en dépendent sont ignorés ; exécutés par le check `ci`).
- Lint : aucun linter n'est disponible dans le pod ; le contrôle disponible est `python3 -m compileall -q content_factory tests`.

## Carte du dépôt

- `content_factory/` : domaine métier (ports et adaptateurs : stockage objet, métadonnées, média, Immich, rétention) et contrats (entités, cycle de vie, contrat de montage, commandes idempotentes) ; schémas versionnés dans `content_factory/schemas/v1/`.
- `tests/` : tests `unittest` (ingestion, fondation, import Immich) et fixtures de référence (vidéo de 5 minutes).
- `docs/` : contrat d'ingestion média (PLT-870), modèle de production, contrat de montage (décision JSON vs OTIO, mapping MakeMyClip et HyperFrames), API de commandes, correction par messages (PRD-209), fixtures.

## Règles propres au dépôt

- Publication sociale : approbation réglée par workspace (`approbation_publication`, `facultative` par défaut ou `obligatoire`, modifiable par un humain `owner`). Un agent ne fabrique jamais une approbation ; une version rejetée ne part pas (décision de Paul du 23/12/2026).
- Aucun achat payant (SaaS, API, licence) sans besoin prouvé par le POC.
- Aucun service permanent avant le POC PRD-207.
- Aucun média binaire dans PostgreSQL : métadonnées et références d'objets seulement (stockage objet R2/ZFS). Originaux immuables, SHA-256 et provenance conservés.
- Immich est opt-in, par album ou asset choisi explicitement ; jamais de lecture globale.
- Le déploiement se fait dans kube-ops (GitOps), pas dans ce dépôt.
- Un seul dépôt pour Content Factory : ne pas en créer d'autres sans accord de Paul.
- Le contrat de montage reste indépendant des moteurs (MakeMyClip, HyperFrames) ; décision de format (JSON ou OTIO) dans PRD-208.

## Communication

Comptes rendus, handoffs et PR suivent
[STE80](https://github.com/SmadjaPaul/Atlas/blob/main/policies/communication-style.md).
Comptes rendus à Paul en français, conclusion d'abord.
