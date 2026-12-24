"""Dépôt d'un export dans la médiathèque Postmill (PLT-1075). Rien n'est publié.

API publique de Postmill v2.0.0 : ``POST /api/public/v1/upload`` (champ ``file``),
clé brute dans l'en-tête ``Authorization``. Voir ``docs/depot-postmill.md``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import uuid
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .errors import ContentFactoryError, IntegrityError, InvalidRequest

CHEMIN = "/api/public/v1/upload"
#: Plafond par défaut de Postmill pour une vidéo (``UPLOAD_VIDEO_MAX_BYTES``).
TAILLE_MAX = 1024**3
HOTES_LOCAUX = ("localhost", "127.0.0.1", "::1")
_BLOC = 1 << 20
_REPONSE_MAX = 1_000_000


class Postmill:
    """Adresse et clé d'un utilisateur Postmill. La clé n'est ni journalisée ni renvoyée."""

    def __init__(self, url: str = "", cle: str = "", *, delai_s: float = 600) -> None:
        self._url, self._cle, self.delai_s = url.strip(), cle.strip(), delai_s

    @classmethod
    def depuis_env(cls, env: Mapping[str, str]) -> "Postmill":
        return cls(env.get("POSTMILL_URL", ""), env.get("POSTMILL_API_KEY", ""))

    def _connexion(self) -> tuple[http.client.HTTPConnection, str]:
        """Contrôle la configuration ; rend la connexion et le chemin de la route."""
        if not self._url:
            raise InvalidRequest("dépôt Postmill non configuré : POSTMILL_URL absente")
        if not self._cle:
            raise InvalidRequest("dépôt Postmill non configuré : POSTMILL_API_KEY absente")
        if not self._cle.isascii() or not self._cle.isprintable():
            raise InvalidRequest("POSTMILL_API_KEY illisible")
        try:
            url = urlsplit(self._url)
            port = url.port
        except ValueError:
            raise InvalidRequest("POSTMILL_URL illisible") from None
        if url.username or url.password or url.query or url.fragment or not url.hostname:
            raise InvalidRequest("POSTMILL_URL : adresse simple attendue, sans identifiant ni paramètre")
        if url.scheme == "https":
            classe = http.client.HTTPSConnection
        elif url.scheme == "http" and url.hostname in HOTES_LOCAUX:
            classe = http.client.HTTPConnection
        else:
            raise InvalidRequest("POSTMILL_URL : https obligatoire, sauf pour un hôte local")
        return classe(url.hostname, port, timeout=self.delai_s), url.path.rstrip("/") + CHEMIN

    def deposer(self, fichier: Path, nom: str, sha256: str) -> dict[str, str]:
        """Envoie le MP4 ``fichier`` (empreinte ``sha256``) ; rend ``fichier_id`` et ``url``.

        Aucune redirection n'est suivie : la clé ne part que vers l'adresse configurée.
        """
        connexion, chemin = self._connexion()
        nom = re.sub(r"[^A-Za-z0-9._-]+", "-", nom)[-100:]
        with open(fichier, "rb") as flux:
            taille = os.fstat(flux.fileno()).st_size
            if taille > TAILLE_MAX:
                raise InvalidRequest("export trop gros pour Postmill (1 Gio au plus)")
            empreinte = hashlib.sha256()
            while bloc := flux.read(_BLOC):
                empreinte.update(bloc)
            if empreinte.hexdigest() != sha256:
                raise IntegrityError("export modifié depuis son rendu")
            flux.seek(0)
            limite = uuid.uuid4().hex
            avant = (f"--{limite}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{nom}\"\r\n"
                     "Content-Type: video/mp4\r\n\r\n").encode()
            apres = f"\r\n--{limite}--\r\n".encode()
            try:
                connexion.putrequest("POST", chemin)
                for entete, valeur in (
                        ("Authorization", self._cle),
                        ("Content-Type", f"multipart/form-data; boundary={limite}"),
                        ("Content-Length", str(len(avant) + taille + len(apres))),
                        # Un rappel après coupure rend la première réponse (24 h), sans doublon.
                        ("Idempotency-Key", f"cf-{sha256}")):
                    connexion.putheader(entete, valeur)
                connexion.endheaders()
                try:
                    connexion.send(avant)
                    while bloc := flux.read(_BLOC):
                        connexion.send(bloc)
                    connexion.send(apres)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # refus avant la fin de l'envoi : la réponse dit pourquoi
                reponse = connexion.getresponse()
                statut, corps = reponse.status, reponse.read(_REPONSE_MAX)
            except (OSError, http.client.HTTPException):
                raise ContentFactoryError("Postmill injoignable ou envoi interrompu") from None
            finally:
                connexion.close()
        if statut not in (200, 201):  # le corps n'est pas recopié : il ne vient pas de nous
            raise ContentFactoryError(f"Postmill a refusé le dépôt (HTTP {statut})")
        try:
            enregistre = json.loads(corps)
            return {"fichier_id": str(enregistre["id"]), "url": str(enregistre["path"])}
        except (ValueError, KeyError, TypeError):
            raise ContentFactoryError("réponse de Postmill illisible") from None
