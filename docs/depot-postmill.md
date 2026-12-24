# Dépôt d'un export dans Postmill (PLT-1075)

La V1 garde le montage vidéo : Postmill v2.0.0 n'exporte pas de vidéo par MCP et son
rendu s'arrête à 180 s. L'outil MCP `deposer_dans_postmill` envoie un export terminé
(16:9 ou 9:16) dans la médiathèque Postmill. **Il ne publie rien** et ne crée aucun
brouillon : la suite se fait dans Postmill.

## Configurer

| Variable | Contenu |
|---|---|
| `POSTMILL_URL` | adresse de Postmill (sans `/api`), en `https` ; `http` seulement pour `localhost`, `127.0.0.1`, `::1` |
| `POSTMILL_API_KEY` | clé d'API de la personne dans Postmill (Doppler, jamais dans Git) |

Les déclarer dans l'environnement du serveur MCP. Il retire la clé de son environnement
au démarrage : ffmpeg, node et whisper ne l'héritent pas. Un serveur sert une personne :
chacune a son lancement et sa clé.

## Usage

`exporter(production_id, ratio)`, puis `deposer_dans_postmill(production_id, ratio,
version?)`. Réponse : `version`, `ratio`, `sha256`, `fichier_id` et `url` dans Postmill.

Refus : aucun export terminé pour cette version et ce format ; production d'un autre
espace ; délégation sans `publication.enqueue` ; version refusée ; publication de cet export
refusée (même si une autre est approuvée) ; si l'espace exige l'approbation, aucune publication
de cet export approuvée (`preparer_publication` avec ce `ratio`, puis accord humain) ; variable absente ; adresse non `https` ; réponse HTTP autre
que 200 ou 201 (aucune redirection suivie) ; fichier de plus de 1 Gio.

## Limites

- L'envoi ne porte que le fichier. Avec une voix off, le résultat donne `attribution` : la coller dans
  le texte de la publication dans Postmill (CC BY 4.0).
- L'approbation est contrôlée au dépôt seulement. Une fois dans Postmill, le fichier
  peut y être publié sans repasser par l'atelier.
- Si l'espace exige l'approbation (`approbation_publication = obligatoire`, `facultative` par
  défaut), l'accord se donne dans la page locale, publication par publication (voir
  `page-locale.md`). La page ne liste que les publications de la version courante.
- Refuser une publication a deux effets. La version est refusée : aucun de ses exports n'est
  déposé avant un nouvel accord sur elle (« Valider cette version », ou l'accord d'une
  publication). Le contenu refusé reste bloqué : son export n'est déposé qu'après un accord
  sur ce même contenu, depuis la publication marquée « Refusée ».
- Après une nouvelle version du montage, la page ne propose plus de lever un refus sur
  l'ancienne.
- Une version approuvée mais dépassée par une plus récente peut encore être déposée ;
  l'envoi Postiz, lui, la refuse.
- En mode facultatif, après une nouvelle approbation sur la même version, un export refusé puis
  régénéré avec un autre contenu n'hérite pas du refus.
- Le dépôt n'est pas inscrit au journal d'audit de l'atelier.
- Un second dépôt du même fichier dans les 24 h rend le premier enregistrement
  (`Idempotency-Key`), même si la personne l'a supprimé entre-temps dans Postmill.
- L'envoi vers Postiz (`preparer_publication`, `publier`) reste en place, inchangé.

## Essai réel

`.github/workflows/e2e-postmill-depot.yml` (machine GitHub) : serveur MCP de la V1,
MakeMyClip, whisper.cpp `large-v3-turbo-q5_0`, Postmill v2.0.0 jetable. 45 s de
« Paris2024 - Virginie Chénier » par TVA Nouvelles, CC BY 3.0, via Wikimedia Commons
(modifiée) ; aucun média n'est gardé ni commité.
