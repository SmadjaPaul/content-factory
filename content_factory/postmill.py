"""Médiathèque Postmill : dépôt d'un export (PLT-1075), liste et import de vidéos (PLT-1083).
Rien n'est publié.

API publique de Postmill v2.0.0 : ``POST /api/public/v1/upload`` (champ ``file``),
clé brute dans l'en-tête ``Authorization``. Voir ``docs/depot-postmill.md``.

Elle ne liste aucun média. La liste passe par son serveur MCP (``/api/mcp``, clé en
``Bearer``), outil ``filesSearch``. Les fichiers sont servis par un autre hôte, public,
donné par le réglage du serveur : la clé n'y est jamais envoyée.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlsplit

from .errors import ContentFactoryError, IntegrityError, InvalidRequest

CHEMIN = "/api/public/v1/upload"
#: Plafond par défaut de Postmill pour une vidéo (``UPLOAD_VIDEO_MAX_BYTES``).
TAILLE_MAX = 1024**3
HOTES_LOCAUX = ("localhost", "127.0.0.1", "::1")
_BLOC = 1 << 20
_REPONSE_MAX = 1_000_000
CHEMIN_MCP = "/api/mcp"
#: 50 vidéos par page : ce que rend ``filesSearch`` au plus.
PAR_PAGE = 50
PAGES_MAX = 20
_LISTE_MAX = 4_000_000
_LISTE_DELAI_S = 60
_PROTOCOLE_MCP = "2025-06-18"
NON_ACTIVE = "import depuis Postmill non activé"


def _adresse(valeur: str, nom: str) -> tuple[type, str, int, str]:
    """Adresse de réglage : https (http pour un hôte local). Rend classe, hôte, port, chemin."""
    try:
        url = urlsplit(valeur)
        port = url.port
    except ValueError:
        raise InvalidRequest(f"{nom} illisible") from None
    if url.username or url.password or url.query or url.fragment or not url.hostname:
        raise InvalidRequest(f"{nom} : adresse simple attendue, sans identifiant ni paramètre")
    if url.scheme == "https":
        classe = http.client.HTTPSConnection
    elif url.scheme == "http" and url.hostname in HOTES_LOCAUX:
        classe = http.client.HTTPConnection
    else:
        raise InvalidRequest(f"{nom} : https obligatoire, sauf pour un hôte local")
    return classe, url.hostname, port or classe.default_port, url.path.rstrip("/")


def _resoudre(adresse: tuple, fin: float) -> list:
    """``getaddrinfo`` sous l'échéance. Il ne s'interrompt pas : son fil est abandonné s'il dépasse."""
    trouve: list = []

    def chercher() -> None:
        try:
            trouve.append(socket.getaddrinfo(*adresse, type=socket.SOCK_STREAM))
        except OSError as echec:
            trouve.append(echec)

    fil = threading.Thread(target=chercher, daemon=True)
    fil.start()
    fil.join(max(0, fin - time.monotonic()))
    if not trouve:
        raise TimeoutError("résolution du nom trop longue")
    if isinstance(trouve[0], OSError):
        raise trouve[0]
    return trouve[0]


def _echeance(connexion: http.client.HTTPConnection, delai_s: float) -> tuple[threading.Timer, float, list]:
    """Borne toute la durée d'une connexion : DNS, TCP, TLS, en-têtes et corps.

    Le délai d'un socket ne vaut que par lecture. À l'échéance, un minuteur coupe la connexion par
    une copie du descripteur, prise avant TLS. Rend le minuteur, l'échéance et les copies.
    """
    fin, copies = time.monotonic() + delai_s, []

    def couper() -> None:
        for copie in list(copies):
            try:
                copie.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def ouvrir(adresse, delai, source=None):
        erreur: OSError = TimeoutError()
        for famille, genre, protocole, _, cible in _resoudre(adresse, fin):
            reste = fin - time.monotonic()
            if reste <= 0:
                break
            prise = socket.socket(famille, genre, protocole)
            try:
                prise.settimeout(min(reste, delai))
                prise.connect(cible)
            except OSError as echec:
                prise.close()
                erreur = echec
                continue
            prise.settimeout(delai)
            copies.append(prise.dup())
            if time.monotonic() >= fin:  # le minuteur est passé avant la copie
                couper()
            return prise
        raise erreur

    connexion._create_connection = ouvrir  # point d'entrée de http.client, avant l'habillage TLS
    minuteur = threading.Timer(delai_s, couper)
    minuteur.daemon = True
    minuteur.start()
    return minuteur, fin, copies


class Postmill:
    """Adresse et clé d'un utilisateur Postmill. La clé n'est ni journalisée ni renvoyée."""

    def __init__(self, url: str = "", cle: str = "", *, medias: str = "", delai_s: float = 600) -> None:
        """``medias`` : adresse de base des fichiers (réglage du serveur) ; vide = pas d'import."""
        self._url, self._cle, self.delai_s = url.strip(), cle.strip(), delai_s
        self._medias = medias.strip()

    @classmethod
    def depuis_env(cls, env: Mapping[str, str]) -> "Postmill":
        return cls(env.get("POSTMILL_URL", ""), env.get("POSTMILL_API_KEY", ""),
                   medias=env.get("CF_POSTMILL_MEDIAS", ""))

    def _connexion(self, route: str = CHEMIN, delai_s: float | None = None) -> tuple[http.client.HTTPConnection, str]:
        """Contrôle la configuration ; rend la connexion et le chemin de la route."""
        if not self._url:
            raise InvalidRequest("Postmill non configuré : POSTMILL_URL absente")
        if not self._cle:
            raise InvalidRequest("Postmill non configuré : POSTMILL_API_KEY absente")
        if not self._cle.isascii() or not self._cle.isprintable():
            raise InvalidRequest("POSTMILL_API_KEY illisible")
        classe, hote, port, base = _adresse(self._url, "POSTMILL_URL")
        return classe(hote, port, timeout=delai_s or self.delai_s), base + route

    # -- Médiathèque ------------------------------------------------------------

    def _rpc(self, connexion: http.client.HTTPConnection, chemin: str, message: Mapping[str, object],
             session: str = "") -> tuple[object, str]:
        """Un message MCP ; rend ``result`` (``None`` pour une notification) et la session."""
        entetes = {"Authorization": f"Bearer {self._cle}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": _PROTOCOLE_MCP}
        if session:
            entetes["Mcp-Session-Id"] = session
        try:
            connexion.request("POST", chemin, json.dumps({"jsonrpc": "2.0", **message}).encode(), entetes)
            reponse = connexion.getresponse()
            statut, corps = reponse.status, reponse.read(_LISTE_MAX + 1)
            session = reponse.getheader("Mcp-Session-Id") or session
        except (OSError, http.client.HTTPException):
            raise ContentFactoryError("Postmill injoignable ou réponse interrompue") from None
        if statut not in (200, 202):  # ni redirection suivie, ni corps recopié
            raise ContentFactoryError(f"Postmill a refusé la liste des médias (HTTP {statut})")
        if "id" not in message:
            return None, session
        if len(corps) > _LISTE_MAX:
            raise ContentFactoryError("réponse de Postmill trop grosse")
        try:
            texte = corps.decode("utf-8")
            if not texte.lstrip().startswith("{"):  # flux SSE
                texte = next(ligne[5:] for ligne in texte.splitlines()
                             if ligne.startswith("data:") and '"id"' in ligne)
            return json.loads(texte)["result"], session
        except (ValueError, KeyError, TypeError, StopIteration, RecursionError):
            raise ContentFactoryError("réponse de Postmill illisible") from None

    def _pages(self, premiere: int, derniere: int):
        """Les pages ``premiere`` à ``derniere`` des vidéos, dans une seule session MCP.

        Une seule échéance pour le tout, DNS compris.
        """
        delai_s = min(self.delai_s, _LISTE_DELAI_S)
        connexion, chemin = self._connexion(CHEMIN_MCP, delai_s)
        minuteur, fin, copies = _echeance(connexion, delai_s)
        try:
            _, session = self._rpc(connexion, chemin, {"id": 1, "method": "initialize", "params": {
                "protocolVersion": _PROTOCOLE_MCP, "capabilities": {},
                "clientInfo": {"name": "content-factory", "version": "1"}}})
            self._rpc(connexion, chemin, {"method": "notifications/initialized"}, session)
            for page in range(premiere, derniere + 1):
                resultat, _ = self._rpc(connexion, chemin, {"id": page + 1, "method": "tools/call", "params": {
                    "name": "filesSearch", "arguments": {"type": "video", "page": page}}}, session)
                fichiers = _fichiers(resultat)
                yield fichiers
                if len(fichiers) < PAR_PAGE:
                    return
        except ContentFactoryError:
            if time.monotonic() >= fin:
                raise ContentFactoryError("délai de la liste des médias Postmill dépassé") from None
            raise
        finally:
            minuteur.cancel()
            connexion.close()
            for copie in copies:
                copie.close()

    def lister_videos(self, page: int = 1) -> dict[str, object]:
        """Une page de vidéos, les plus récentes d'abord. Aucune adresse n'est rendue."""
        self._source()  # import non activé : rien à lister, aucun appel
        page = min(max(int(page), 1), PAGES_MAX)
        with contextlib.closing(self._pages(page, page)) as pages:
            fichiers = next(pages)
        return {"medias": [{"media_id": str(f["id"]), "nom": str(f.get("name", ""))[:200],
                            "type": str(f.get("type", ""))[:50]} for f in fichiers[:PAR_PAGE]],
                "page": page, "suite": len(fichiers) >= PAR_PAGE and page < PAGES_MAX}

    def localiser(self, media_id: str) -> str:
        """Chemin du fichier sur l'hôte des médias ; refus si l'adresse désigne un autre hôte."""
        _, hote, port, base = self._source()
        adresse = None
        with contextlib.closing(self._pages(1, PAGES_MAX)) as pages:
            for fichiers in pages:
                adresse = next((f.get("path") for f in fichiers if str(f["id"]) == media_id), None)
                if adresse is not None:
                    break
        if adresse is None:
            raise InvalidRequest(f"média introuvable parmi les {PAGES_MAX * PAR_PAGE} vidéos les plus récentes")
        refus = InvalidRequest("adresse du média refusée : elle ne vient pas de l'hôte des médias configuré")
        if not isinstance(adresse, str) or not re.fullmatch(r"[!-~]{1,2048}", adresse) or "\\" in adresse:
            raise refus
        try:
            url = urlsplit(adresse)
            autre = url.port
        except ValueError:
            raise refus from None
        schema = urlsplit(self._medias).scheme
        if (url.scheme != schema or url.hostname != hote or (autre or (443 if schema == "https" else 80)) != port
                or url.username is not None or url.password is not None or url.query or url.fragment
                or not url.path.startswith(base + "/") or ".." in url.path.split("/")):
            raise refus
        return url.path

    def _source(self) -> tuple[type, str, int, str]:
        if not self._medias:
            raise InvalidRequest(f"{NON_ACTIVE} : CF_POSTMILL_MEDIAS absente")
        try:
            return _adresse(self._medias, "CF_POSTMILL_MEDIAS")
        except InvalidRequest as erreur:
            raise InvalidRequest(f"{NON_ACTIVE} : {erreur}") from None

    def telecharger(self, chemin: str, destination: Path, *, taille_max: int = TAILLE_MAX,
                    place: Callable[[int], None] = lambda reste: None) -> None:
        """Copie le fichier ``chemin`` (rendu par :meth:`localiser`). Aucune clé n'est envoyée,
        aucune redirection suivie ; taille et durée totale bornées. ``place`` reçoit les octets
        restant à écrire, avant le premier puis avant chaque bloc, et lève pour arrêter."""
        classe, hote, port, _ = self._source()
        connexion = classe(hote, port, timeout=self.delai_s)
        minuteur, fin, copies = _echeance(connexion, self.delai_s)
        depasse = "délai de téléchargement dépassé"
        try:
            self._recevoir(connexion, chemin, destination, taille_max, place)
        except ContentFactoryError:
            # L'horloge, pas le minuteur : le délai TLS du socket peut tomber juste avant lui.
            if time.monotonic() >= fin:
                raise ContentFactoryError(depasse) from None
            raise
        finally:
            minuteur.cancel()
            connexion.close()
            for copie in copies:
                copie.close()

    def _recevoir(self, connexion: http.client.HTTPConnection, chemin: str, destination: Path,
                  taille_max: int, place: Callable[[int], None]) -> None:
        coupure = ContentFactoryError("téléchargement du média interrompu")
        try:
            connexion.request("GET", chemin, headers={"Accept-Encoding": "identity"})
            reponse = connexion.getresponse()
        except (OSError, http.client.HTTPException):
            raise ContentFactoryError("hôte des médias injoignable") from None
        if reponse.status != 200:
            raise ContentFactoryError(f"l'hôte des médias a refusé le fichier (HTTP {reponse.status})")
        annonce = reponse.getheader("Content-Length", "")
        if not annonce.isdigit():
            raise ContentFactoryError("taille du média non annoncée : téléchargement refusé")
        if int(annonce) > taille_max:
            raise InvalidRequest(f"média trop gros ({taille_max} octets au plus)")
        place(int(annonce))
        recu = 0
        with open(destination, "wb") as sortie:
            while True:
                try:
                    bloc = reponse.read1(_BLOC)
                except (OSError, http.client.HTTPException):
                    raise coupure from None
                if not bloc:
                    break
                recu += len(bloc)
                if recu > int(annonce):  # envoi par morceaux : http.client ignore la taille annoncée
                    raise ContentFactoryError("média plus gros que la taille annoncée : téléchargement refusé")
                place(int(annonce) - recu + len(bloc))
                sortie.write(bloc)
        if recu != int(annonce):
            raise coupure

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


def _fichiers(resultat: object) -> list[dict]:
    """La liste ``output`` de ``filesSearch`` : ``structuredContent``, sinon le texte JSON."""
    try:
        if resultat.get("isError"):
            raise ContentFactoryError("Postmill a refusé la recherche de médias")
        donnees = resultat.get("structuredContent") or json.loads(resultat["content"][0]["text"])
        fichiers = donnees["output"]
        if not isinstance(fichiers, list) or not all(isinstance(f, dict) and f.get("id") for f in fichiers):
            raise ValueError
    except (AttributeError, ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise ContentFactoryError("réponse de Postmill illisible") from None
    return fichiers
