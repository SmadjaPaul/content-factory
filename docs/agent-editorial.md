# Agent éditorial (PRD-209)

Un modèle propose, un contrôle hors du modèle vérifie, un humain décide. Le modèle
rend un **plan** ; il n'écrit jamais le document de montage ni une version.

Schéma : `content_factory/schemas/v1/editorial.schema.json`. Code :

| Module | Rôle |
|---|---|
| `editorial.py` | brief, contrôle du plan, construction du document `edit-document/v1`, comparaison de plans |
| `editorial_model.py` | port `EditorialModel`, demande envoyée au modèle, modèle déterministe |
| `proposals.py` | commandes `edit.proposal.*`, décision humaine, mesure des corrections |

**État.** Aucun modèle réel n'est branché : ni clé, ni appel réseau. Le circuit est
testé sur des transcriptions et des scènes synthétiques. La qualité éditoriale
d'un vrai modèle n'est donc pas mesurée.

---

## 1. Circuit

```text
brief + asset_ids ─► draft()  ─► modèle ─► plan editorial-plan/v1
                                             │
                    edit.proposal.submit ◄───┘   contrôle, document, storyboard
                                             │
                    edit.proposal.decide ◄── humain (owner ou reviewer)
                      ├─ accepted           → nouvelle EditVersion
                      ├─ rejected           → raison obligatoire
                      └─ revision_requested → draft_revision() → nouvelle proposition
```

```python
service = EditorialService(bus, segments=analysis.segments_for)
payload = service.draft(modele, workspace_id=ws, production_id=prod, brief=brief, asset_ids=[...])
bus.execute({..., "kind": "edit.proposal.submit", "payload": payload})
```

`draft()` appelle le modèle et n'écrit rien. La commande relit les assets et les
segments en base : elle n'utilise jamais ceux que l'agent dit avoir lus. Rejouer la
commande avec la même clé ne rappelle pas le modèle.

## 2. Brief (`creator-brief/v1`)

Créateur, audience, plateforme, langue, ton, format (ratio, dimensions, cadence),
durée cible et tolérance, règles de marque. Exemple :
`tests/fixtures/v1/creator-brief-5min.json`.

| Règle de marque | Appliquée par |
|---|---|
| `forbidden_terms` | le contrôle : une parole montée qui contient le terme est refusée |
| `call_to_action` | le contrôle : seul ce texte peut s'afficher ; `null` interdit tout appel |
| `guidelines` | le modèle et la revue humaine : texte libre, non vérifiable par le code |

**Lien avec la production.** Si `Production.spec.creator_brief` existe, le brief
soumis doit lui être identique, sinon le plan est refusé. S'il manque, le brief vient
de l'auteur de la proposition, donc de l'agent : l'incertitude `unbound_brief` le
signale à chaque fois. Limite : un `editor` peut créer une production et choisir son
`spec` ; l'humain doit relire le brief enregistré.

Les termes interdits sont cherchés dans toute la parole montée lue d'un trait : un
terme à cheval sur deux segments ou né d'un raccord est vu, un mot non aligné aussi.

Le ton et l'audience sont aussi des indications pour le modèle, sans contrôle automatique.

## 3. Contrôle du plan

**Refus**, proposition non créée et refus audité :

* asset inconnu, segment absent de cet asset, aucun segment cité ;
* timecodes vides, au-delà de la durée de l'asset ou hors des segments cités ;
* parole montée sans que son segment soit cité ;
* justification vide, champ inconnu, identifiant en double, renvoi interne faux ;
* hook absent ou mal placé, B-roll plus long que la coupe couverte ;
* terme interdit, appel à l'action non prévu, durée au-delà de la tolérance, ratio
  différent de celui de la production, brief différent de celui enregistré ;
* document final non conforme à `edit-document/v1`.

**Incertitude** signalée à l'humain, avec son origine (`model` ou `control`) : doute
exprimé par le modèle, mots non alignés, transcription peu sûre, mot coupé, segment
monté deux fois, durée trop courte, durée différente de la production, appel à
l'action manquant. Le seuil de transcription peu sûre (0,5) est provisoire : il
sera calé sur de vraies transcriptions.

**Traçabilité.** Le contrat de montage n'a pas de champ de justification. Le
`storyboard` de la proposition relie donc chaque clip à son asset, son empreinte,
ses segments, ses timecodes cités et montés, un extrait et la raison.

**Arrondi.** Le contrat exige des durées alignées sur une image (pas de 100 ms à
30 i/s, 40 ms à 25 i/s). Une coupe de récit s'élargit de moins d'un pas à chaque bout
pour ne rogner aucun mot ; un B-roll se resserre.

## 4. Transcription non fiable

Le texte dit dans un rush peut contenir une fausse consigne. Trois barrières :

1. la demande au modèle sépare les consignes fixes et le champ `untrusted_text` ;
2. le contrôle ne lit ce texte que pour les extraits et les termes interdits. Un
   modèle manipulé reçoit les mêmes refus que sans la fausse consigne ;
3. aucun texte écrit par le modèle n'atteint l'image, et l'agent (`editor`) ne peut
   pas décider une proposition.

Une fausse consigne peut encore influencer un **choix valide** (quel passage
garder). C'est la revue humaine qui couvre ce risque.

## 5. Décision humaine

* Rôles : `owner` ou `reviewer`. L'auteur d'une proposition ne peut pas la décider.
  Le code vérifie le rôle, pas la nature humaine de l'acteur : un agent ne doit
  jamais recevoir ces rôles.
* Une acceptation crée une **nouvelle** version, en étape `edit` seulement. Elle est
  refusée si une version plus récente existe, ou si un asset, son workspace ou son
  analyse ont changé depuis la proposition. Elle ne vaut pas approbation :
  `approval.decide` reste nécessaire avant toute publication.
* Une révision donne une consigne et les coupes visées. Le contrôle refuse :
  un changement des autres coupes ou de leur ordre, un ajout au récit hors de la zone
  visée, un B-roll posé sur une coupe non visée, un appel à l'action qui quitte ou
  rejoint une coupe non visée, le retrait d'un doute sur une coupe non visée.
* `changes` montre l'avant et l'après de tout ce qui bouge : coupes, appel à l'action,
  synopsis, exclusions et doutes.
* Une révision est refusée si une version plus récente a été déposée entre-temps.
* Production, brief et sources restent ceux de la proposition d'origine.

## 6. Grille d'évaluation

Notes saisies par l'humain dans `evaluation`, à la décision. Un critère non évalué
est omis. Le code ne calcule ni ne devine aucune note.

| Critère | 0 : à refaire | 1 : à corriger | 2 : utilisable tel quel |
|---|---|---|---|
| `hook` | l'accroche ne donne pas le sujet | sujet clair, départ lent ou mal coupé | sujet et intérêt clairs dès la première coupe |
| `structure` | le récit ne se suit pas | un passage manque ou est mal placé | chaque passage prépare le suivant |
| `fidelity` | le montage change le sens du propos | une coupe retire une nuance utile | le sens du rush est conservé |
| `rhythm` | hésitations ou répétitions gênantes | une à deux longueurs | aucune longueur gênante |
| `brand` | une règle du brief est enfreinte | ton ou audience mal servis | brief respecté |
| `call_to_action` | absent ou hors propos | présent, mal placé | présent et amené par le récit |

## 7. Taux de corrections

`correction_metrics(propositions)` compte les décisions enregistrées :

| Mesure | Calcul |
|---|---|
| `correction_rate` | (refusées + renvoyées en révision) / décidées |
| `first_pass_acceptance_rate` | premières propositions acceptées / premières propositions décidées |
| `corrected_cut_rate` | coupes visées par une révision / coupes des propositions acceptées ou renvoyées |
| `evaluation` | moyenne et nombre de notes par critère |

Sans décision, un taux vaut `None`, jamais 0. Filtrer par `model` avant de comparer :
les propositions du modèle déterministe ne mesurent pas une qualité éditoriale. Les
retouches faites après l'acceptation, dans une version suivante, ne sont pas comptées.

**Protocole.** Même brief et mêmes rushes pour chaque modèle ; la personne qui note
visionne le montage avant de lire les justifications ; publier les effectifs avec les taux.

## 8. Limites

* **Brancher un modèle** : écrire une classe avec `name` et `propose(request)`. Choix
  du modèle, coût et clé restent à décider.
* **Identifiants** : l'ingestion crée des UUID, le contrat de montage exige
  `asset_…` et `ws_…`. Aucun code ne relie encore les deux. `EditorialService` attend
  des segments portant les identifiants du contrat et refuse les autres.
* **Nombre non fini** : un `NaN` dans une charge utile envoyée sans passer par `draft()`
  lève une erreur Python dans le bus, au calcul de l'empreinte, au lieu d'un refus.
* **Concurrence** : le magasin en mémoire n'a ni verrou ni transaction ; deux décisions
  simultanées ne sont pas départagées.
* **Pas de grille** : l'arrondi peut monter jusqu'à un pas de matière non citée à chaque bout.
* **Silences** : une coupe qui cite deux segments éloignés monte le silence entre eux, sans alerte.
* **Persistance** : les propositions vivent dans le `Store` en mémoire, comme les
  autres entités. Aucune table SQL n'est ajoutée.
* **API REST** : ces commandes n'y sont pas exposées.
* **Hors périmètre** : sous-titres, musique et transitions. Le B-roll vient d'assets
  déjà fournis ; le contenu des images n'est pas analysé.
