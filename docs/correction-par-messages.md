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
lire_montage(document, mots) -> {"duree_ms", "phrases", "plans", "mots", "sous_titres"}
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
| `scinder_plan` | `avant_mot` (premier mot du second plan) |
| `ajouter_pause` | `avant_mot`, `duree_ms` (100 à 2000, arrondie à l'image supérieure ; 0 = retirer) |
| `deplacer_mots` | `premier_mot`, `dernier_mot`, `avant_mot` (`null` = à la fin) |
| `corriger_sous_titre` | `sous_titre_id` (id d'un mot du sous-titre), `texte` (une ligne) |
| `corriger_texte` | `premier_mot`, `dernier_mot`, `texte` (à cheval sur plusieurs lignes) |
| `activer_sous_titres` | `actif` |
| `volume` | `clip_id` (`null` = tous), `gain_db` (-60 à 20) |
| `cadrer` | `clip_id` (`null` = tous), `x`, `y` (0 à 1, 0,5 = centre) |

## Par phrases

- `lire_montage` donne `phrases` dans l'ordre de lecture : `texte`, `mots`, `plans`,
  `sous_titres`, `mots_suspects`. Une phrase finit à la ponctuation, ou là où l'ordre change.
- Un mot est suspect s'il dure 60 ms ou moins, ou moins de 25 ms par caractère : la
  transcription l'a probablement mal daté. Une coupe à côté de lui est signalée dans le résumé.
- Le résumé nomme les plans créés.
- `scinder_plan` fait deux plans jointifs, sans changement audible. `retablir_mots` ne les
  refusionne pas.
- `deplacer_mots` scinde au besoin ; le passage doit se suivre à l'écoute. Les sous-titres suivent
  le nouvel ordre.
- `corriger_texte` redécoupe ensemble les lignes que la correction enjambe. Une zone déjà
  corrigée se reprend en entier.
- `corriger_sous_titre` avertit quand la ligne ne couvre qu'une partie de la phrase.

## Marquer un temps

`rallonger` ne rend que de la source retirée. `ajouter_pause` crée un temps qui n'existe pas : le plan est
scindé au besoin, et le clip qui commence à `avant_mot` porte `pause_avant_ms`. Au rendu, sa première
image est figée pendant cette durée, avec le fond sonore de la pièce (le silence mesuré le plus proche,
répété) ou un silence s'il n'y en a pas. `start_ms` et les sous-titres suivants sont décalés d'autant ;
une ligne à cheval reste affichée pendant la pause. Une ligne dite d'un seul côté ne
déborde pas sur la pause, quitte à rester brève. Quand les deux mots s'enchaînent sans creux, la
coupe tombe dans la voix (le résumé le dit) et les lignes voisines peuvent perdre une image ou se
regrouper autrement, comme avec `scinder_plan`.

- La pause précède un plan, et le suit : déplacée avec lui, retirée avec lui. Si le début du plan change
  (mots retirés ou rétablis au début, `raccourcir` ou `rallonger` au début), la pause reste au début du
  plan et précède donc un autre mot. Le résumé dit toujours l'un ou l'autre.
- Une seconde demande au même mot remplace la durée ; `duree_ms: 0` retire la pause (le plan reste scindé).
- Contrat : champ facultatif des clips, `start_ms` venant après la pause. Les montages sans pause sont
  inchangés ; un moteur qui ignore le champ voit un trou et doit le refuser.
- Choix écarté : ralentir un extrait (`speed`), qui mêle la durée de la pause aux bornes de la source.

## Contrôles après chaque opération

Sinon la demande est refusée : aucun mot entendu deux fois, ordre de lecture inchangé sauf
déplacement demandé, aucune plage de la source jouée deux fois (`rallonger` s'arrête au plan
voisin et dit la durée obtenue), chaque scission conservée (`correction.scissions` : ids des mots qui ouvrent un
plan). Un texte corrigé s'affiche ; une coupe ou un déplacement qui le sépare est dit dans le
résumé, et les mots reprennent leur texte d'origine. Corriger ensuite une ligne qui touche cette
correction masquée, ou `corriger_texte` sur ces mots, l'abandonne en entier ; le résumé le dit aussi.

Un fuzz vérifie ces contrôles avec un oracle à part, sur les dates d'une vraie transcription
(fixture sans texte réel) : `python3 -m tests.test_correction_fuzz 2400`. La suite en joue 40
séquences, plus une sur la transcription entière.

« Annuler » est une nouvelle version identique à une ancienne : c'est le service d'application
qui le fait.

## Règles

- Les plans (`plan-N`, son `son-N`) sont recollés sans trou. Un id n'est jamais réutilisé.
  Une coupe au milieu garde l'id à gauche.
- `fps` vaut 25 (par défaut) ou 50 : une image dure un nombre entier de millisecondes.
- Cadrage (partie de l'image gardée, surtout en 9:16) :
  `document["correction"]["cadrage"][clip_id] = {"x": …, "y": …}`, où `clip_id` est l'id du clip
  de la piste vidéo. Un plan absent est centré. `lire_montage` donne `x` et `y` par plan.
- `retablir_mots` ne fusionne deux plans que si volume et cadrage sont identiques ; sinon les
  deux plans restent jointifs.
- Un bord tombe dans la pause voisine, aligné sur une image. `rallonger` reprend en entier un mot
  entamé ; `raccourcir` le retire en entier.
- Sous-titres : 42 caractères et 6 s au plus. Leurs limites viennent de la transcription entière,
  donc une coupe ailleurs ne les déplace pas.
- Un sous-titre dure au moins 0,7 s : il prend la place libre voisine, sinon il rejoint la ligne
  voisine dont la parole est la plus proche, seulement si le tout tient en 42 caractères (sinon les
  deux lignes restent, dont une brève). Un texte invisible (espaces de largeur nulle) est refusé.
- Une correction de sous-titre garde seulement les zones qui diffèrent de la transcription
  (`document["correction"]["texte"]` : `{"mots": [ids], "texte"}`). Une zone s'affiche si tous ses
  mots sont montés et se suivent. Si une coupe l'entame, les mots restants reprennent leur texte d'origine et le
  résumé le dit ; rétablir les mots ramène la correction. Une parole montée a toujours un
  sous-titre.
- Texte corrigé : 200 caractères au plus, sans caractère de contrôle ni marque de direction.
- Le résumé cite les paroles retirées ou rétablies, pas des numéros de mots ni de plans.
- Toute entrée mal formée lève `InvalidRequest`.

## Limites

- Un bord ne passe jamais le milieu d'un mot : chaque mot garde son plan. Sans image dans la
  pause, il entame le mot retiré ; il entre dans un mot conservé quand les deux côtés sont gardés
  ou quand le mot retiré est trop court. Le résumé le dit. S'il n'existe aucune image entre les
  milieux des deux mots, la demande est refusée.
- Un montage fait par une version antérieure peut contenir un son répété : certaines corrections du
  plan touché sont alors refusées. Une correction de texte qu'il affichait au milieu d'un mot rétabli
  est masquée à la première opération, et le résumé le dit.
- Les bords suivent les dates de la transcription : un mot mal daté reste mal coupé.
- Seuls les documents faits par `document_initial` sont corrigeables : ni transitions, ni
  overlays, ni vitesse modifiée.
- La limite de 42 caractères par ligne ne s'applique pas à un texte corrigé, qui peut donc rester à l'écran plus de 6 s.
- `rallonger` ne répète ni un mot ni une image déjà montés, et ne traverse pas une scission.
- `retablir_mots` recoupe les silences d'au moins `couper_ms`, même gardés au départ grâce aux
  `pauses`.
- Les opérations par phrases sont essayées en mémoire sur les mots d'une vraie vidéo, sans
  rendu ni écoute.
