# Fixtures de référence (vidéo de 5 minutes)

Les exemples sont dans `tests/fixtures/v1/`. Ils décrivent une production
sociale de **5 minutes** (300 000 ms) à 30 fps, ratio 9:16,montée à partir
d'un rush caméra et d'un fond musical.

| Fichier | Entité | Contenu |
|---|---|---|
| `production-5min.json` | `Production` | épisode 12, étape `review`, cible 9:16 / 300 s |
| `media-asset-5min.json` | `MediaAsset` | rush caméra 312 s, 1920×1080, référence objet + SHA-256 |
| `edit-document-5min.json` | document `edit-document/v1` | 3 clips vidéo, 2 clips audio, 3 cues FR, 1 overlay, 1 transition, mixage, rendu 1080×1920 |
| `edit-version-5min.json` | `EditVersion` | version 1 du document ci-dessus, avec son `digest` |
| `review-comment-5min.json` | `ReviewComment` | remarque de revue ancrée sur un timecode |
| `approval-5min.json` | `Approval` | décision humaine `approved` |
| `publication-5min.json` | `Publication` | diffusion Postiz/Reels à l'état `published` |
| `audit-event-5min.json` | `AuditEvent` | trace du dépôt de version |
| `creator-brief-5min.json` | `CreatorBrief` | brief de créateur 9:16, 300 s ± 15 s, règles de marque (PRD-209) |
| `commandes.json` | charges utiles d'exemple | payloads des commandes (production, approbation, publication) utilisés par les tests |

## Cohérence des exemples

* Les empreintes `sha256` des sources sont reprises à l'identique dans
  `provenance.sources_sha256` du document de montage.
* Les timecodes `HH:MM:SS:FF` correspondent exactement aux millisecondes des
  clips, et toutes les durées sont alignées sur une image (à 30 fps : multiples
  de 100 ms).
* Le `digest` de `edit-version-5min.json` est le SHA-256 de la forme canonique
  de `edit-document-5min.json`.
* Les identifiants sont des identifiants factices mais **valides** (préfixe +
  32 hexadécimaux), pour que les fixtures passent les schémas.

## Régénérer la fixture de version

Le digest ne s'écrit pas à la main. Après toute modification du document de
montage :

```bash
python3 - <<'PY'
import json, pathlib, sys
sys.path.insert(0, ".")
from content_factory.canonical import digest

base = pathlib.Path("tests/fixtures/v1")
document = json.loads((base / "edit-document-5min.json").read_text(encoding="utf-8"))
version = json.loads((base / "edit-version-5min.json").read_text(encoding="utf-8"))
version["document"] = document
version["digest"] = digest(document)
(base / "edit-version-5min.json").write_text(
    json.dumps(version, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
)
print(version["digest"])
PY
```

## Ce que les tests vérifient dessus

* chaque fixture est conforme au schéma versionné
  (`content_factory/schemas/v1/entities.schema.json` pour les entités,
  `edit-document.schema.json` pour le document de montage) ;
* le schéma versionné est la **seule** source de vérité : aucune forme
  d'entité n'est dupliquée dans le code (`additionalProperties: false`,
  champs obligatoires vérifiés) ;
* le document de montage respecte les invariants métier (alignement image,
  timecodes, chevauchements, rendu) ;
* une `EditVersion` reconstituée depuis le document a **le même digest** que la
  fixture : le contrat est reproductible.
