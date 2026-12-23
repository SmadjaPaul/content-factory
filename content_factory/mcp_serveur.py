"""Serveur MCP (stdio) : fine couche au-dessus de :class:`~content_factory.atelier.Atelier` (PRD-213).

Le principal est un agent sous délégation, fixé au lancement ; aucun outil ne le
change, n'approuve, ne délègue ni ne règle l'espace. La délégation est revérifiée
à chaque appel. Voir ``docs/serveur-mcp.md``. Dépendance optionnelle : ``.[mcp]``.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Optional

import anyio
import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import correction
from .atelier import PERMISSIONS_AGENT, Atelier
from .canonical import digest
from .errors import ContentFactoryError, DependencyMissing, InvalidRequest
from .hyperframes import RATIOS
from .identity import AgentPrincipal
from .moteurs import ErreurMoteur, MakeMyClip
from .publication import MODES
from .schema import validate_instance

journal = logging.getLogger("content_factory.mcp")

#: Sous le délai de 60 s que beaucoup de clients MCP appliquent à un appel d'outil.
ATTENTE_S = 45.0
#: Outils qui transcrivent, rendent ou copient : lancés à part, leur état se relit par le même appel.
LONGS = frozenset({"importer", "monter", "previsualiser", "exporter", "preparer_publication"})
SUITE = ("Travail en cours. Rappeler ce même outil avec exactement les mêmes arguments "
         "pour obtenir son état puis son résultat.")

INSTRUCTIONS = (
    "Atelier de montage vidéo en français. Ordre habituel : creer_production, importer, monter, "
    "lire_montage, corriger, exporter. Avant chaque correction, relire le montage : les identifiants "
    "des mots, plans et sous-titres servent aux opérations. Un résultat « en_cours » se relit en "
    "rappelant le même outil avec les mêmes arguments. L'approbation est réservée à un humain.")

_TEXTE = {"type": "string", "minLength": 1}
_PRODUCTION = {**_TEXTE, "description": "identifiant donné par creer_production ou lister_productions"}
_VERSION = {"type": "integer", "minimum": 1}
_VERSION_LUE = {**_VERSION, "description": "version lue par lire_montage ; refus si elle n'est plus la courante"}
_RATIO = {"type": "string", "enum": sorted(RATIOS)}
_PUBLICATION = {**_TEXTE, "description": "identifiant donné par preparer_publication"}


def _objet(obligatoires: dict[str, Any], facultatifs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(obligatoires),
            "properties": {**obligatoires, **(facultatifs or {})}}


def _schema_corriger() -> dict[str, Any]:
    """Le schéma des opérations vient de :data:`correction.schema`, lu à chaque demande."""
    schema = copy.deepcopy(correction.schema)
    schema["properties"].update(production_id=_PRODUCTION, version_attendue=_VERSION_LUE,
                                message={**_TEXTE, "description": "la demande d'origine, telle qu'écrite"})
    schema["required"] = [*schema["required"], "production_id", "message", "version_attendue"]
    return schema


def _outils() -> dict[str, tuple[str, dict[str, Any]]]:
    """Nom -> (description, schéma des arguments)."""
    production = {"production_id": _PRODUCTION}
    return {
        "creer_production": (
            "Crée un projet vidéo vide. « ratio » fixe le format principal (16:9 paysage, 9:16 vertical).",
            _objet({"titre": _TEXTE}, {"ratio": _RATIO, "duree_cible_ms": {"type": "integer", "minimum": 1}})),
        "lister_productions": ("Liste les projets vidéo de cet espace, avec leur étape.", _objet({})),
        "importer": (
            "Copie dans le projet une vidéo du dossier de dépôt autorisé. « chemin » est relatif à ce "
            "dossier (mp4, mov, m4v, mkv, webm). À faire avant monter.",
            _objet({**production, "chemin": _TEXTE})),
        "monter": (
            "Transcrit les vidéos importées et crée le premier montage (version 1) : silences coupés, "
            "sous-titres. Long (plusieurs minutes possibles).",
            _objet(production, {"message": _TEXTE})),
        "lire_montage": (
            "Lit le montage : plans, mots (avec « visible ») et sous-titres, chacun avec son identifiant, "
            "et le numéro de version. À appeler avant toute correction.",
            _objet(production, {"version": _VERSION})),
        "corriger": (
            "Applique des opérations typées à la version courante et crée une nouvelle version. "
            "Tout ou rien. Les identifiants viennent de lire_montage ; « position » commence à 1. "
            "Traduire soi-même la demande de la personne en opérations et la recopier dans « message ».",
            _schema_corriger()),
        "revenir_a": (
            "Annule : crée une nouvelle version identique à une version antérieure.",
            _objet({**production, "version": _VERSION},
                   {"version_attendue": _VERSION_LUE, "message": _TEXTE})),
        "previsualiser": (
            "Rend la vidéo au format principal du projet et donne le fichier. Long.",
            _objet(production, {"version": _VERSION})),
        "lister_versions": (
            "Historique des versions : message d'origine, résumé des changements, durée, approbation.",
            _objet(production)),
        "exporter": (
            "Rend la vidéo finale au format « ratio » (version courante par défaut). Long.",
            _objet({**production, "ratio": _RATIO}, {"version": _VERSION})),
        "demander_approbation": (
            "Soumet la version courante à la relecture d'un humain. N'approuve rien.",
            _objet(production)),
        "preparer_publication": (
            "Exporte la version courante et prépare sa publication sur un compte Postiz. Rien n'est "
            "envoyé. « date » (ISO 8601) est exigée avec le mode « schedule ». Long.",
            _objet({**production, "version": _VERSION_LUE, "integration_id": _TEXTE, "texte": _TEXTE},
                   {"reseau": _TEXTE, "reglages": {"type": "object"}, "date": _TEXTE,
                    "mode": {"type": "string", "enum": list(MODES)}, "ratio": _RATIO})),
        "publier": (
            "Met en file une publication préparée ; un livreur hors agent l'envoie plus tard (ce n'est "
            "pas encore publié). Refusé si l'espace exige une approbation humaine ou si la délégation "
            "ne le permet pas.",
            _objet({"publication_id": _PUBLICATION})),
        "etat_publication": ("Donne l'état d'une publication.", _objet({"publication_id": _PUBLICATION})),
    }


def _executer(atelier: Atelier, nom: str, a: dict[str, Any]) -> dict[str, Any]:
    # Même agent et mêmes arguments = même demande : après un redémarrage, l'atelier rend le
    # résultat déjà enregistré au lieu d'un refus ou d'un doublon. L'import et les rendus sont
    # déjà réutilisés d'après leur empreinte.
    cle = "mcp:" + digest([atelier.principal.subject, nom, a])
    if nom == "creer_production":
        return atelier.creer_production(a.pop("titre"), **a)
    if nom == "lister_productions":
        return {"productions": atelier.lister_productions()}
    if nom == "importer":
        return atelier.importer(a["production_id"], a["chemin"])
    if nom == "monter":
        return atelier.monter(a.pop("production_id"), cle=cle, **a)
    if nom == "lire_montage":
        return atelier.lire_montage(a["production_id"], a.get("version"))
    if nom == "corriger":
        return atelier.corriger(a["production_id"], a["operations"], a["message"], a["version_attendue"])
    if nom == "revenir_a":
        return atelier.revenir_a(a.pop("production_id"), a.pop("version"), **a)
    if nom in ("previsualiser", "exporter"):
        resultat = getattr(atelier, nom)(a.pop("production_id"), **a)
        # Le chemin absolu reste au serveur : la page et le client connaissent la racine.
        resultat["fichier"] = Path(resultat.pop("chemin")).relative_to(atelier.racine).as_posix()
        return resultat
    if nom == "lister_versions":
        return {"versions": atelier.lister_versions(a["production_id"])}
    if nom == "demander_approbation":
        return atelier.demander_approbation(a["production_id"])
    if nom == "preparer_publication":
        cible = {"integration_id": a["integration_id"]}
        if "reseau" in a:
            cible["network"] = a["reseau"]
        if "reglages" in a:
            cible["settings"] = a["reglages"]
        return atelier.preparer_publication(a["production_id"], a["version"], cible, a["texte"],
                                            a.get("date"), a.get("mode", "draft"), ratio=a.get("ratio"), cle=cle)
    if nom == "publier":
        return {**atelier.publier(a["publication_id"]), "message": "en attente du livreur"}
    return atelier.etat_publication(a["publication_id"])


class Serveur:
    """Un principal, un espace. Chaque appel ouvre son atelier : la délégation est relue."""

    def __init__(self, fabrique: Callable[[], Atelier], *, attente_s: float = ATTENTE_S) -> None:
        self.fabrique, self.attente_s = fabrique, attente_s
        self.travaux: dict[str, Future] = {}

    def _avec_atelier(self, action: Callable[[Atelier], Any]) -> Any:
        atelier = self.fabrique()  # lève PermissionDenied si la délégation ne vaut plus
        try:
            return action(atelier)
        finally:
            atelier.fermer()

    def _cle(self, nom: str, arguments: dict[str, Any]) -> str:
        """Vérifie le droit, fige la version « courante » et désigne le travail."""

        def cle(atelier: Atelier) -> str:
            if nom in ("previsualiser", "exporter") and "version" not in arguments:
                versions = atelier.lister_versions(arguments["production_id"])
                if versions:
                    arguments["version"] = versions[-1]["version"]
            return json.dumps([nom, arguments], sort_keys=True)

        return self._avec_atelier(cle)

    def _lancer(self, nom: str, arguments: dict[str, Any]) -> Future:
        travail: Future = Future()

        def faire() -> None:
            try:
                travail.set_result(self._avec_atelier(lambda atelier: _executer(atelier, nom, arguments)))
            except BaseException as erreur:  # rendu à l'appelant, jamais perdu avec le fil
                travail.set_exception(erreur)

        threading.Thread(target=faire, daemon=True).start()
        return travail

    async def appeler(self, nom: str, arguments: dict[str, Any], progres: Callable[..., Any]) -> dict[str, Any]:
        if nom not in LONGS:
            return await anyio.to_thread.run_sync(
                self._avec_atelier, lambda atelier: _executer(atelier, nom, arguments))
        cle = await anyio.to_thread.run_sync(self._cle, nom, arguments)
        travail = self.travaux.get(cle)
        if travail is None:
            travail = self.travaux[cle] = self._lancer(nom, arguments)
        debut = signale = anyio.current_time()
        while not travail.done() and anyio.current_time() - debut < self.attente_s:
            await anyio.sleep(0.1)
            if anyio.current_time() - signale >= 5:
                signale = anyio.current_time()
                await progres(signale - debut, message=f"{nom} : en cours")
        if not travail.done():
            return {"etat": "en_cours", "message": SUITE}
        self.travaux.pop(cle, None)
        return travail.result()


def _sans_chemin(texte: str) -> str:
    return re.sub(r"(?<![\w.])/(?:[^\s'\"/:]+/)+[^\s'\":]*", "<fichier>", texte)


def _erreur(erreur: BaseException) -> str:
    """Message pour l'appelant : ni trace ni chemin ; le détail reste sur la sortie d'erreur."""
    if isinstance(erreur, DependencyMissing):
        journal.error("%s", erreur)
        return "l'outil de montage n'est pas configuré sur ce serveur (détail dans son journal)"
    if isinstance(erreur, ErreurMoteur):
        journal.error("%s", erreur)
        return "l'outil de montage a échoué (détail dans le journal du serveur)"
    if isinstance(erreur, ContentFactoryError):
        return _sans_chemin(str(erreur))
    journal.error("erreur interne", exc_info=erreur)
    return "erreur interne du serveur (détail dans son journal)"


def construire(serveur: Serveur) -> Server:
    """Le serveur MCP : liste des outils et appels."""

    async def lister(contexte: Any, parametres: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=nom, description=description, input_schema=schema)
            for nom, (description, schema) in _outils().items()])

    async def appeler(contexte: Any, parametres: types.CallToolRequestParams) -> types.CallToolResult:
        nom, arguments = parametres.name, dict(parametres.arguments or {})
        try:
            outil = _outils().get(nom)
            if outil is None:
                raise InvalidRequest("outil inconnu")
            schema = copy.deepcopy(outil[1])
            if nom == "corriger":  # le détail des opérations est validé par correction.appliquer
                schema["properties"]["operations"] = {"type": "array"}
            anomalies = validate_instance(arguments, schema)
            if anomalies:
                raise InvalidRequest("arguments refusés : " + " ; ".join(anomalies[:5])[:500])
            resultat = await serveur.appeler(nom, arguments, contexte.session.report_progress)
        except Exception as erreur:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_erreur(erreur))], is_error=True)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(resultat, ensure_ascii=False))],
            structured_content=resultat)

    return Server("content-factory", instructions=INSTRUCTIONS, on_list_tools=lister, on_call_tool=appeler)


def main(argv: Optional[list[str]] = None, *, moteur: Any = None, sonde: Any = None) -> None:
    """``moteur`` et ``sonde`` ne servent qu'aux tests."""
    lecteur = argparse.ArgumentParser(prog="python -m content_factory.mcp_serveur", description=__doc__)
    lecteur.add_argument("--racine", required=True, type=Path, help="racine des données de l'atelier")
    lecteur.add_argument("--depot", required=True, type=Path, help="seul dossier d'où importer")
    lecteur.add_argument("--workspace", required=True)
    lecteur.add_argument("--agent", required=True, help="sujet de l'agent délégué")
    lecteur.add_argument("--delegation", required=True)
    lecteur.add_argument("--attente", type=float, default=ATTENTE_S,
                         help="secondes d'attente avant de répondre « en_cours » (défaut : %(default)s)")
    options = lecteur.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")  # stderr

    # Les clés Postiz sont au seul livreur : ce processus et ses outils ne les gardent pas.
    for variable in [v for v in os.environ if v.upper().startswith("POSTIZ_")]:
        del os.environ[variable]
    principal = AgentPrincipal(options.agent, scopes=PERMISSIONS_AGENT, delegation_id=options.delegation)
    moteur = moteur or MakeMyClip()

    def fabrique() -> Atelier:
        return Atelier(options.racine, moteur, principal, depot=options.depot,
                       workspace_id=options.workspace, sonde=sonde)

    serveur = construire(Serveur(fabrique, attente_s=options.attente))

    async def servir() -> None:
        async with stdio_server() as (lecture, ecriture):
            await serveur.run(lecture, ecriture, serveur.create_initialization_options())

    anyio.run(servir)


if __name__ == "__main__":
    main()
