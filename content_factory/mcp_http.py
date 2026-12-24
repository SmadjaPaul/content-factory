"""Le serveur MCP de l'atelier en « streamable HTTP », pour plusieurs personnes (PLT-1083).

Mêmes outils et mêmes droits que ``mcp_serveur`` (stdio). Seul change le principal :
le jeton porteur désigne un accès du fichier monté (personne, espace, agent,
délégation), jamais un argument d'outil. Voir ``docs/deploiement.md``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import uvicorn
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .atelier import PERMISSIONS_AGENT, Atelier, creer_espace
from .identity import AgentPrincipal, HumanPrincipal
from .mcp_serveur import Serveur, _sonder, construire
from .moteurs import MakeMyClip
from .postmill import Postmill

#: Les arguments d'outil sont du texte court : aucune vidéo ne passe par HTTP.
CORPS_MAX = 1024**2
#: Attente avant « en_cours » : un appel HTTP ne reste pas ouvert pendant un rendu.
ATTENTE_HTTP_S = 5.0
_EMPREINTE = re.compile(r"[0-9a-f]{64}")
#: Droits d'un agent par HTTP : il prépare, un humain met en file. Un livreur branché plus tard sur
#: les mêmes données n'enverrait donc rien qu'un agent aurait décidé seul.
PERMISSIONS_HTTP = tuple(p for p in PERMISSIONS_AGENT if p != "publication.publish")
_CHAMPS = ("nom", "jeton_sha256", "workspace_id", "agent", "delegation_id", "depot")


@dataclass(frozen=True)
class Acces:
    """Un jeton : qui agit, dans quel espace, d'où il importe, avec quelle clé Postmill."""

    nom: str
    jeton_sha256: str
    workspace_id: str
    agent: str
    delegation_id: str
    depot: Path
    cle_postmill: str = ""


def lire_acces(fichier: Path) -> list[Acces]:
    """Lit le fichier monté ; refuse de démarrer au moindre doute."""
    try:
        entrees = json.loads(Path(fichier).read_text("utf-8"))["acces"]
        acces = []
        for entree in entrees:
            inconnus = set(entree) - {*_CHAMPS, "postmill_cle_fichier"}
            if inconnus or not all(isinstance(entree.get(c), str) and entree[c] for c in _CHAMPS):
                raise ValueError(f"accès mal formé (champs attendus : {', '.join(_CHAMPS)})")
            cle = ""
            if entree.get("postmill_cle_fichier"):
                cle = Path(entree["postmill_cle_fichier"]).read_text("ascii").strip()
                if not cle:
                    raise ValueError("fichier de clé Postmill vide")
            acces.append(Acces(**{c: entree[c] for c in _CHAMPS if c != "depot"},
                               depot=Path(entree["depot"]).resolve(), cle_postmill=cle))
    except (OSError, ValueError, KeyError, TypeError) as erreur:
        # Le type seulement : le message d'origine pourrait citer le contenu d'un secret.
        detail = str(erreur) if type(erreur) is ValueError else type(erreur).__name__
        raise SystemExit(f"fichier d'accès refusé : {detail}") from None
    if not acces:
        raise SystemExit("fichier d'accès refusé : aucun accès")
    if not all(_EMPREINTE.fullmatch(a.jeton_sha256) for a in acces):
        raise SystemExit("fichier d'accès refusé : jeton_sha256 = 64 caractères hexadécimaux minuscules")
    if len({a.jeton_sha256 for a in acces}) != len(acces) or len({a.nom for a in acces}) != len(acces):
        raise SystemExit("fichier d'accès refusé : nom ou jeton en double")
    for a in acces:
        for b in acces:
            if a.workspace_id == b.workspace_id:
                continue
            if a.depot.is_relative_to(b.depot):
                raise SystemExit(f"fichier d'accès refusé : {a.nom} et {b.nom} partagent un dossier de dépôt")
            if a.cle_postmill and a.cle_postmill == b.cle_postmill:
                raise SystemExit(f"fichier d'accès refusé : {a.nom} et {b.nom} partagent une clé Postmill")
    return acces


def _serveur(racine: Path, a: Acces, postmill_url: str, medias: str, attente_s: float, moteur: Any,
             sonde: Any) -> Serveur:
    principal = AgentPrincipal(a.agent, scopes=PERMISSIONS_HTTP, delegation_id=a.delegation_id)
    moteur = moteur or MakeMyClip()

    def fabrique() -> Atelier:
        return Atelier(racine, moteur, principal, depot=a.depot, workspace_id=a.workspace_id,
                       sonde=_sonder(sonde))

    return Serveur(fabrique, attente_s=attente_s, dossiers=(racine, a.depot),
                   postmill=Postmill(postmill_url, a.cle_postmill, medias=medias))


class _Porte:
    """``/mcp`` : le jeton choisit le gestionnaire MCP, avant de lire le corps de la demande."""

    def __init__(self, gestionnaires: list[tuple[str, StreamableHTTPSessionManager]]) -> None:
        self.gestionnaires = gestionnaires

    def choisir(self, entetes: list[tuple[bytes, bytes]]) -> Optional[StreamableHTTPSessionManager]:
        valeurs = [v for n, v in entetes if n.lower() == b"authorization"]
        if len(valeurs) != 1:
            return None
        schema, _, jeton = valeurs[0].partition(b" ")
        if schema.lower() != b"bearer" or not jeton.strip():
            return None
        empreinte = hashlib.sha256(jeton.strip()).hexdigest()
        choisi = None
        for attendue, gestionnaire in self.gestionnaires:  # toutes comparées, à temps constant
            if hmac.compare_digest(empreinte, attendue):
                choisi = gestionnaire
        return choisi

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        gestionnaire = self.choisir(scope["headers"])
        if gestionnaire is None:
            await Response("jeton refusé", 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        await gestionnaire.handle_request(scope, receive, send)


def application(racine: Path, acces: list[Acces], *, hotes: list[str], origines: list[str] = [],
                postmill_url: str = "", postmill_medias: str = "", attente_s: float = ATTENTE_HTTP_S, moteur: Any = None,
                sonde: Any = None) -> Starlette:
    """L'application ASGI. ``moteur`` et ``sonde`` ne servent qu'aux tests."""
    racine = Path(racine).resolve()
    securite = TransportSecuritySettings(allowed_hosts=hotes, allowed_origins=origines)
    gestionnaires = []
    for a in acces:
        serveur = _serveur(racine, a, postmill_url, postmill_medias, attente_s, moteur, sonde)
        # Sans état : aucune session à voler ni à perdre au redémarrage.
        gestionnaires.append((a.jeton_sha256, StreamableHTTPSessionManager(
            app=construire(serveur), stateless=True, json_response=True, security_settings=securite,
            max_request_body_size=CORPS_MAX)))

    async def sante(requete: Any) -> Response:
        modele = os.environ.get("MAKEMYCLIP_WHISPER_MODEL")
        if not os.access(racine, os.W_OK) or (modele and not Path(modele).is_file()):
            return PlainTextResponse("indisponible", 503)
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def vie(_: Any):
        async with contextlib.AsyncExitStack() as pile:
            for _empreinte, gestionnaire in gestionnaires:
                await pile.enter_async_context(gestionnaire.run())
            yield

    return Starlette(routes=[Route("/sante", sante), Route("/mcp", _Porte(gestionnaires))], lifespan=vie)


def _liste(texte: str) -> list[str]:
    return [v.strip() for v in texte.split(",") if v.strip()]


def servir(env: Mapping[str, str], *, moteur: Any = None, sonde: Any = None) -> None:
    logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")
    manquantes = [v for v in ("CF_RACINE", "CF_HTTP_ACCES", "CF_HTTP_HOTES") if not env.get(v)]
    if manquantes:
        raise SystemExit(f"variables absentes : {', '.join(manquantes)}")
    app = application(
        Path(env["CF_RACINE"]), lire_acces(Path(env["CF_HTTP_ACCES"])), hotes=_liste(env["CF_HTTP_HOTES"]),
        origines=_liste(env.get("CF_HTTP_ORIGINES", "")), postmill_url=env.get("POSTMILL_URL", ""),
        postmill_medias=env.get("CF_POSTMILL_MEDIAS", ""),
        attente_s=float(env.get("CF_HTTP_ATTENTE") or ATTENTE_HTTP_S), moteur=moteur, sonde=sonde)
    # Ni journal des requêtes, ni en-têtes écrits : aucun jeton dans les journaux.
    uvicorn.run(app, host=env.get("CF_HTTP_ECOUTE") or "127.0.0.1", port=int(env.get("CF_HTTP_PORT") or 8000),
                access_log=False, log_level="warning", server_header=False, proxy_headers=False,
                limit_concurrency=64, timeout_graceful_shutdown=10)


def amorcer(racine: Path, sujet: str, agent: str, expire_le: str, *, nom: str = "",
            espace: str = "") -> dict[str, str]:
    """Geste d'administration, à la console : espace (si absent) et délégation d'une personne."""
    espace = espace or creer_espace(racine, nom or sujet, sujet)
    atelier = Atelier(racine, MakeMyClip(), HumanPrincipal(sujet), workspace_id=espace)
    try:
        return {"workspace_id": espace, "agent": agent,
                "delegation_id": atelier.deleguer(agent, expire_le=expire_le, permissions=PERMISSIONS_HTTP)}
    finally:
        atelier.fermer()


def main(argv: Optional[list[str]] = None) -> None:
    lecteur = argparse.ArgumentParser(prog="python -m content_factory.mcp_http", description=__doc__)
    commandes = lecteur.add_subparsers(dest="commande")
    commandes.add_parser("servir", help="lancer le serveur (défaut ; réglé par l'environnement)")
    commandes.add_parser("sonde", help="interroger /sante sur ce serveur")
    amorce = commandes.add_parser("amorcer", help="créer l'espace et la délégation d'une personne")
    amorce.add_argument("--racine", type=Path, default=os.environ.get("CF_RACINE"), required="CF_RACINE" not in os.environ)
    amorce.add_argument("--sujet", required=True, help="identifiant de la personne")
    amorce.add_argument("--agent", required=True, help="sujet de l'agent délégué")
    amorce.add_argument("--expire-le", required=True, help="fin de la délégation (ISO 8601, UTC)")
    amorce.add_argument("--espace", default="", help="espace existant (pour un second agent)")
    options = lecteur.parse_args(argv)
    if options.commande == "amorcer":
        print(json.dumps(amorcer(options.racine, options.sujet, options.agent, options.expire_le,
                                 espace=options.espace)))
    elif options.commande == "sonde":
        port = int(os.environ.get("CF_HTTP_PORT") or 8000)
        ouvreur = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ouvreur.open(f"http://127.0.0.1:{port}/sante", timeout=5).close()
    else:
        # Les clés des autres services ne restent pas dans l'environnement hérité par les outils.
        for variable in [v for v in os.environ if v.upper().startswith(("POSTIZ_", "POSTMILL_API_KEY"))]:
            del os.environ[variable]
        servir(os.environ)


if __name__ == "__main__":
    main()
