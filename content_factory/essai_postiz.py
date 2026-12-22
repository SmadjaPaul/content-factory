"""Essai réel sur une instance Postiz : brouillon, vérification, suppression.

    python3 -m content_factory.essai_postiz                      # liste les intégrations
    python3 -m content_factory.essai_postiz ID_INTEGRATION FICHIER.mp4 ['{"title": "essai", "type": "private"}']

Variables : ``POSTIZ_URL``, ``POSTIZ_API_KEY``, et ``POSTIZ_HTTP_HOST`` si l'URL
est en http sur un hôte interne. Le type est toujours ``draft`` : rien n'est publié.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .publication import TYPES_MIME, PostizClient, iso_utc, texte_compare


def essai(client: PostizClient, integration_id: str, fichier: Path, settings: dict) -> str:
    """Crée un brouillon, le retrouve, le supprime et vérifie qu'il a disparu."""
    maintenant = datetime.now(timezone.utc)
    bornes = iso_utc(maintenant - timedelta(days=1)), iso_utc(maintenant + timedelta(days=3))
    texte = f"essai Content Factory {uuid.uuid4().hex[:8]} & à supprimer"
    suffixe = fichier.suffix.lower()
    media = client.televerser(f"essai{suffixe}", fichier.read_bytes(), TYPES_MIME[suffixe])
    print("média envoyé :", media["id"])
    post_id = client.creer_post(mode="draft", date=iso_utc(maintenant + timedelta(days=1)),
                                integration_id=integration_id, texte=texte, media=media, settings=settings)
    print("brouillon créé :", post_id)
    try:
        trouve = next(p for p in client.lister_posts(*bornes) if p["id"] == post_id)
        print("relu :", json.dumps({c: trouve.get(c) for c in ("state", "publishDate", "content")}, ensure_ascii=False))
        assert trouve["state"] == "DRAFT", trouve["state"]
        # Le rapprochement du livreur repose sur cette égalité.
        assert texte_compare(trouve["content"]) == texte, "texte relu différent du texte envoyé"
        assert trouve["integration"]["id"] == integration_id
    finally:
        client.supprimer_post(post_id)
        print("brouillon supprimé")
    assert all(p["id"] != post_id for p in client.lister_posts(*bornes)), "le brouillon existe encore"
    return "PASS"


def main(arguments: list[str]) -> int:
    base, cle = os.environ.get("POSTIZ_URL"), os.environ.get("POSTIZ_API_KEY")
    if not base or not cle:
        print("NOT_TESTED : POSTIZ_URL et POSTIZ_API_KEY sont obligatoires", file=sys.stderr)
        return 2
    client = PostizClient(base, cle, hote_http=os.environ.get("POSTIZ_HTTP_HOST", ""))
    if not arguments:
        for i in client.integrations():
            print(i.get("id"), i.get("identifier"), i.get("name"))
        return 0
    settings = json.loads(arguments[2]) if len(arguments) > 2 else {}
    print(essai(client, arguments[0], Path(arguments[1]), settings))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
