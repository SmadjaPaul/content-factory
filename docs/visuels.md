# Visuels fixes (PLT-1083)

Une image PNG pour une publication, faite d'après un gabarit unique : signature (facultative),
titre, filet, texte, et une photo en haut (facultative).

## Outils MCP

| Outil | Arguments | Effet |
|---|---|---|
| `creer_visuel` | `titre` (120 au plus), `texte` (400), `format` (`1:1`, `4:5`, `9:16`), `signature`, `photo` | PNG sous `<espace>/visuels/<sha256>.png` |
| `deposer_visuel` | `fichier` (résultat de `creer_visuel`) | envoi dans la médiathèque Postmill ; rien n'est publié |

Une session limitée à une production n'a aucun des deux.

## Règles

- Rendu par le `ffmpeg` de l'image et les polices Liberation : aucun navigateur, aucun réseau.
- Le texte est écrit tel quel. Trop long : réduit jusqu'à 68 %, puis refusé. Jamais coupé.
- Les caractères absents de la police (emojis) sont refusés.
- `photo` : nom relatif d'un PNG ou JPEG du dossier de dépôt (20 Mio, 40 mégapixels au plus). Elle
  est recadrée au centre.
- Droits : créer demande `media.register`, déposer `publication.enqueue`. Si l'espace exige
  l'approbation, le dépôt est refusé : un visuel ne peut pas encore être approuvé.
- Bornes : 3 visuels en attente, un seul travail lourd à la fois, 60 s par rendu, 200 fichiers par
  espace.
- Couleurs : style par défaut de `house_style.py`. Il n'y a pas de fichier de logo.
