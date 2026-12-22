# Correction par messages (PRD-209)

La version de montage est un document `edit-document/v1` immuable. Une correction applique des
opérations typées au dernier document et produit un nouveau document, à déposer avec
`edit.version.commit`. L'agent comprend le message ; `content_factory/correction.py` n'exécute
que des opérations. Il est pur : aucune entrée-sortie, aucun modèle, aucun réseau.

## API

```python
document_initial(mots, sources, pauses=None, *, production_id, ratio="16:9", fps=25,
                 couper_ms=700, marge_ms=160, titre=None) -> document
appliquer(document, mots, operations) -> (document, resume)
lire_montage(document, mots) -> {"duree_ms", "plans", "mots", "sous_titres"}
schema  # schéma JSON des arguments {"operations": [...]}
```

- `mots` : `{"id", "source_id", "texte", "debut_ms", "fin_ms"}`, triés, ids stables.
- `sources` : sources du contrat de montage.
- `pauses` : `{"source_id", "debut_ms", "fin_ms"}`. Avec elles, seul un silence mesuré est coupé.
  Sans elles, l'écart entre deux mots fait foi.
- Une demande impossible lève `InvalidRequest`. Le document source ne change jamais. Une liste
  d'opérations passe entièrement ou pas du tout.

## Opérations

| `op` | champs |
| --- | --- |
| `supprimer_mots`, `retablir_mots` | `premier_mot`, `dernier_mot` (ordre de la transcription, bornes incluses) |
| `rallonger`, `raccourcir` | `clip_id`, `bord` (`debut` ou `fin`), `ms` |
| `supprimer_plan` | `clip_id` |
| `deplacer_plan` | `clip_id`, `position` (1 = début) |
| `corriger_sous_titre` | `sous_titre_id` (id d'un mot du sous-titre), `texte` |
| `activer_sous_titres` | `actif` |
| `volume` | `clip_id` (`null` = tous), `gain_db` (-60 à 20) |

« Annuler » est une nouvelle version identique à une ancienne : c'est le service d'application
qui le fait.

## Règles

- Les plans (`plan-N`, son `son-N`) sont recollés sans trou. Un id n'est jamais réutilisé.
  Une coupe au milieu garde l'id à gauche.
- Un bord tombe dans la pause voisine, aligné sur une image. `rallonger` reprend en entier un mot
  entamé ; `raccourcir` le retire en entier.
- Sous-titres : 42 caractères et 6 s au plus. Leurs limites viennent de la transcription entière,
  donc une coupe ailleurs ne les déplace pas.
- Un texte corrigé est réparti mot par mot dans `document["correction"]["texte"]`. Il survit aux
  coupes, aux déplacements et à la désactivation. Retirer un mot retire sa part.

## Limites

- Si deux mots sont séparés par moins d'une image, le bord peut entrer d'une demi-image
  (20 ms à 25 images par seconde) dans un mot.
- Seuls les documents faits par `document_initial` sont corrigeables : ni transitions, ni
  overlays, ni vitesse modifiée.
- La limite de 42 caractères ne s'applique pas à un texte corrigé.
- `rallonger` ne répète jamais un mot déjà monté.
- `retablir_mots` recoupe les silences d'au moins `couper_ms`, même gardés au départ grâce aux
  `pauses`.
- Essais sur des transcriptions synthétiques seulement : aucune vraie vidéo, aucun rendu.
