# content-factory

Production de vidéo sociale assistée par agents : ingestion de rushes, transcription, plan de montage, revue humaine, publication (approbation humaine réglée par workspace). Dépôt public, en POC (PRD-207).

PRD-208 pose les contrats métier et le format intermédiaire de montage (`edit-document/v1`), indépendant des moteurs de rendu :

- [Modèle de production](docs/modele-production.md) — entités, cycle de vie, permissions, provenance, audit.
- [Contrat de montage](docs/contrat-montage.md) — document d'édition, décision JSON vs OpenTimelineIO, mapping MakeMyClip et HyperFrames, limites explicites.
- [API de commandes](docs/api-commandes.md) — commandes idempotentes pour l'agent (Rakazo) et les workers.
- [Serveur MCP](docs/serveur-mcp.md), [page locale](docs/page-locale.md) (`lancer.sh`) et [déploiement de l'image](docs/deploiement.md).
- [Correction par messages](docs/correction-par-messages.md) — premier montage depuis la transcription, puis opérations typées (PRD-209).
- [Fixtures](docs/fixtures.md) — exemples de référence pour une vidéo de 5 minutes.

PLT-870 pose le contrat d'ingestion média : [Ingestion média](docs/ingestion-media.md).

PLT-872 pose le backend de composition et de rendu (moteur open source
HyperFrames, worker conteneurisé, house styles versionnés) :
[Moteur de rendu](docs/moteur-rendu.md).

PLT-996 pose le socle de l'analyse (contrat `analysis/v1`, rapport technique
FFprobe, index de segments, jobs idempotents) :
[Pipeline d'analyse](docs/pipeline-analyse.md). PLT-998 y ajoute la détection de
scènes (PySceneDetect, extra optionnel `scenes`) et l'export des timecodes. La parole est
transcrite par le moteur de montage (whisper.cpp) : [Moteur de montage](docs/moteur-montage.md).

PLT-1075 dépose les exports terminés dans la médiathèque Postmill, sans publier :
[Dépôt Postmill](docs/depot-postmill.md).

Les schémas versionnés sont dans `content_factory/schemas/v1/`, l'implémentation dans `content_factory/`.

Tests (bibliothèque standard, aucune dépendance à installer) :

```bash
python3 -m unittest discover -s tests -t .
```

Le test de détection sur vidéo synthétique est sauté si l'extra `scenes` est absent
(`pip install '.[scenes]'` pour le lancer).

Point d'entrée des agents : [AGENTS.md](AGENTS.md).
