# Essai réel sur Mac : protocole d'une page

But : savoir si une personne non technicienne peut finir seule un vlog préparé par un agent.
Les résultats de l'essai en conteneur sont dans [essai-editeurs.md](essai-editeurs.md).

> Depuis la décision de Paul du 22/12/2026 (MakeMyClip, correction par messages), ce protocole de correction
> à la souris et l'ordre « OpenChatCut d'abord » sont dépassés. Il n'a pas été déroulé.

## Avant la séance (opérateur technique, sans le créateur)

1. Prendre 6 à 10 plans réels du téléphone, 5 minutes au total. Demander l'accord des personnes filmées.
2. Copier les plans dans un dossier local. Garder les originaux ailleurs. Noter les empreintes : `shasum -a 256 *.mov *.mp4 > avant.txt`.
3. Installer l'outil au commit indiqué dans le compte rendu. Ne saisir aucune clé et ne créer aucun compte.
4. Installer un modèle de transcription local. Choisir le français avant la première transcription.
5. Faire préparer le montage par l'agent : reprises ratées retirées, pauses réduites, sous-titres.
   Avec OpenChatCut : couper la vidéo par segments, jamais par le texte, et poser un fond derrière les
   plans verticaux. Garder le Mac connecté à Internet pour la transcription et les sous-titres.
6. Exporter une fois en 16:9 et une fois en 9:16. Si l'un des deux échoue, reporter la séance.

## Séance avec le créateur (45 minutes au plus)

| Étape | Limite | Consigne donnée | À noter |
|---|---|---|---|
| Prise en main | 15 min | « Regarde le montage et essaie les boutons. » Montrer une seule fois : lire, couper, annuler, exporter. | Nombre de questions, mots anglais non compris |
| Correction | 20 min | « 1. Rallonge la fin d'une phrase coupée trop tôt. 2. Retire une phrase. 3. Échange deux plans. 4. Corrige un mot dans les sous-titres. » | Temps par tâche, aide demandée, retour en arrière réussi ou non |
| Export | 5 min | « Fais la version YouTube et la version téléphone. » | Réussi seul ou non, durée du rendu |
| Avis | 5 min | « Le referais-tu seul la semaine prochaine ? » | Réponse mot pour mot |

L'opérateur ne touche pas à la souris. Il répond aux questions et les compte.

## Après la séance

1. Fermer l'outil, redémarrer le Mac et rouvrir le projet. Les corrections doivent être présentes.
2. Vérifier les originaux : `shasum -a 256 -c avant.txt`.
3. Regarder les deux exports en entier, au casque. Noter chaque mot coupé, chaque trou et chaque saut de son.
4. Importer le FCPXML dans Final Cut Pro ou DaVinci Resolve. Vérifier un plan vertical et un plan tourné au téléphone.

## Décision

Réussite si **tout** est vrai :

- les quatre corrections sont faites en 20 minutes au plus, avec 2 aides au plus ;
- les deux exports sont faits sans aide ;
- aucun mot n'est coupé et aucune correction n'est perdue ;
- les originaux sont inchangés ;
- le créateur répond oui à la dernière question.

Un seul critère manqué : échec pour cet outil. Ne pas le corriger pendant la séance. Noter la cause.

Faire OpenChatCut d'abord, puis MakeMyClip un autre jour, avec d'autres plans. Sinon, le créateur
connaît déjà le montage et la comparaison est fausse.
