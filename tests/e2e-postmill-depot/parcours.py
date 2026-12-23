"""Parcours réel par MCP : importer, transcrire, couper des mots, exporter, déposer dans Postmill.

Lancé par ``run.sh``. Aucun moteur ni Postmill simulé.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

DEPOT_CODE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPOT_CODE))

from content_factory.atelier import Atelier, creer_espace  # noqa: E402
from content_factory.identity import HumanPrincipal  # noqa: E402
from content_factory.moteurs import MakeMyClip  # noqa: E402

PM, CLE, SITE = os.environ["POSTMILL_URL"], os.environ["POSTMILL_API_KEY"], os.environ["CF_SITE"]
FUTUR = "2999-01-01T00:00:00.000Z"
DIMENSIONS = {"16:9": (1920, 1080), "9:16": (1080, 1920)}


def sha(chemin):
    with open(chemin, "rb") as flux:
        return hashlib.file_digest(flux, "sha256").hexdigest()


def sonder(chemin):
    sortie = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
         "-of", "json", str(chemin)]))
    video = next(s for s in sortie["streams"] if s["codec_type"] == "video")
    assert any(s["codec_type"] == "audio" for s in sortie["streams"]), "pas de son"
    return (video["width"], video["height"]), float(sortie["format"]["duration"]), video["codec_name"]


def mcp_postmill(methode, params, session=None):
    """Un appel au serveur MCP de Postmill ; rend (résultat, identifiant de session)."""
    corps = {"jsonrpc": "2.0", "method": methode, "params": params}
    if not methode.startswith("notifications/"):
        corps["id"] = 1
    entetes = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {CLE}", "MCP-Protocol-Version": "2025-06-18"}
    if session:
        entetes["Mcp-Session-Id"] = session
    requete = urllib.request.Request(f"{PM}/api/mcp", json.dumps(corps).encode(), entetes)
    with urllib.request.urlopen(requete, timeout=90) as reponse:
        texte, session = reponse.read().decode(), reponse.headers.get("Mcp-Session-Id") or session
    for ligne in [texte] + [l[5:].strip() for l in texte.splitlines() if l.startswith("data:")]:
        try:
            return json.loads(ligne).get("result"), session
        except ValueError:
            continue
    return None, session


def fichiers_postmill():
    _, session = mcp_postmill("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "banc", "version": "1"}})
    mcp_postmill("notifications/initialized", {}, session)
    resultat, _ = mcp_postmill("tools/call", {"name": "filesSearch", "arguments": {"type": "video"}}, session)
    assert resultat and not resultat.get("isError"), resultat
    contenu = resultat.get("structuredContent") or json.loads(resultat["content"][0]["text"])
    return {f["id"]: f for f in contenu["output"]}


async def jouer(parametres, scenario, journal):
    with anyio.fail_after(1200):
        from mcp.client.stdio import stdio_client
        async with Client(stdio_client(parametres, errlog=journal)) as client:
            async def appeler(nom, **arguments):
                while True:
                    reponse = await client.call_tool(nom, arguments)
                    texte = reponse.content[0].text
                    assert CLE not in texte, "clé Postmill dans une réponse"
                    if reponse.is_error:
                        return True, texte
                    resultat = json.loads(texte)
                    if resultat.get("etat") != "en_cours":
                        return False, resultat

            async def ok(nom, **arguments):
                erreur, resultat = await appeler(nom, **arguments)
                assert not erreur, f"{nom} : {resultat}"
                return resultat

            async def refus(attendu, nom, **arguments):
                erreur, texte = await appeler(nom, **arguments)
                assert erreur and attendu in texte, f"{nom} aurait dû refuser ({attendu}) : {texte}"
                print(f"refus attendu — {nom} : {texte}")

            await scenario(ok, refus, client)


def main():
    tmp = Path(tempfile.mkdtemp())
    racine, depot = tmp / "racine", tmp / "depot"
    depot.mkdir()
    # 45 s de l'interview CC BY 3.0 (voir docs/depot-postmill.md).
    subprocess.check_call(["ffmpeg", "-v", "error", "-nostdin", "-ss", "20", "-t", "45", "-i", os.environ["CF_SOURCE"],
                           "-c:v", "libx264", "-preset", "fast", "-c:a", "aac", str(depot / "rush.mp4")])

    ws = creer_espace(racine, "Alice", "alice")
    delegation = Atelier(racine, MakeMyClip(), HumanPrincipal("alice"), depot=depot,
                         workspace_id=ws).deleguer("agent-mcp", expire_le=FUTUR)
    ws_bob = creer_espace(racine, "Bob", "bob")
    de_bob = Atelier(racine, MakeMyClip(), HumanPrincipal("bob"), depot=depot,
                     workspace_id=ws_bob).creer_production("Privé")["production_id"]

    journal = open(tmp / "serveur.log", "w+")

    def parametres(cle):
        return StdioServerParameters(
            command=sys.executable, cwd=str(DEPOT_CODE),
            args=["-m", "content_factory.mcp_serveur", "--racine", str(racine), "--depot", str(depot),
                  "--workspace", ws, "--agent", "agent-mcp", "--delegation", delegation],
            env={**os.environ, "PYTHONPATH": str(DEPOT_CODE), "POSTMILL_API_KEY": cle})

    exports = {}

    async def parcours(ok, refus, client):
        outils = [o.name for o in (await client.list_tools()).tools]
        assert "deposer_dans_postmill" in outils, outils
        p = (await ok("creer_production", titre="Essai depot", ratio="16:9"))["production_id"]
        await ok("importer", production_id=p, chemin="rush.mp4")
        print("monter :", json.dumps(await ok("monter", production_id=p), ensure_ascii=False)[:600])
        avant = await ok("lire_montage", production_id=p)
        visibles = [m for m in avant["mots"] if m["visible"]]
        print(f"transcription ({len(visibles)} mots) :", " ".join(m["texte"] for m in visibles))
        assert len(visibles) > 40, "transcription trop courte"
        retires = visibles[10:18]
        print("mots retirés :", " ".join(m["texte"] for m in retires))
        await ok("corriger", production_id=p, version_attendue=1, message="retire ces mots",
                 operations=[{"op": "supprimer_mots", "premier_mot": retires[0]["id"],
                              "dernier_mot": retires[-1]["id"]}])
        apres = await ok("lire_montage", production_id=p)
        restants = {m["id"] for m in apres["mots"] if m["visible"]}
        assert not restants & {m["id"] for m in retires}, "mots retirés encore visibles"
        versions = (await ok("lister_versions", production_id=p))["versions"]
        durees = [v["duree_ms"] / 1000 for v in versions]
        print("durées des versions (s) :", durees)
        assert durees[1] < durees[0], durees

        await refus("aucun export terminé", "deposer_dans_postmill", production_id=p, ratio="16:9")
        for ratio, dimensions in DIMENSIONS.items():
            rendu = await ok("exporter", production_id=p, ratio=ratio)
            local = racine / rendu["fichier"]
            taille, duree, codec = sonder(local)
            assert taille == dimensions and abs(duree - durees[1]) < 0.5, (ratio, taille, duree)
            depose = await ok("deposer_dans_postmill", production_id=p, ratio=ratio)
            assert depose["sha256"] == sha(local) == rendu["sha256"]
            exports[ratio] = depose
            assert depose["url"].startswith(f"{SITE}/uploads/"), depose["url"]
            relu = tmp / f"relu-{dimensions[0]}.mp4"
            urllib.request.urlretrieve(PM + depose["url"][len(SITE):], relu)
            assert sha(relu) == depose["sha256"], "SHA-256 différent après relecture"
            taille, duree, codec = sonder(relu)
            assert taille == dimensions
            print(f"{ratio} : {taille[0]}x{taille[1]} {codec} {duree:.2f} s, {relu.stat().st_size} octets, "
                  f"SHA-256 identique après relecture {depose['sha256']}, fichier Postmill {depose['fichier_id']}")

        encore = await ok("deposer_dans_postmill", production_id=p, ratio="16:9")
        assert encore["fichier_id"] == exports["16:9"]["fichier_id"], "doublon au second dépôt"
        await refus("production inconnue", "deposer_dans_postmill", production_id=de_bob, ratio="16:9")

    async def mauvaise_cle(ok, refus, client):
        p = (await ok("lister_productions"))["productions"][0]["production_id"]
        await refus("HTTP 401", "deposer_dans_postmill", production_id=p, ratio="16:9")

    anyio.run(jouer, parametres(CLE), parcours, journal)
    trouves = fichiers_postmill()
    for ratio, depose in exports.items():
        assert depose["fichier_id"] in trouves, (ratio, list(trouves))
        print(f"filesSearch de Postmill retrouve {ratio} : {trouves[depose['fichier_id']]['path']}")
    assert len(trouves) == 2, trouves
    anyio.run(jouer, parametres("pas-une-cle"), mauvaise_cle, journal)
    journal.seek(0)
    assert CLE not in journal.read(), "clé Postmill dans le journal du serveur"
    print("OK : parcours complet, clé absente des réponses et du journal")


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        for chemin in Path(tempfile.gettempdir()).glob("*/serveur.log"):
            print("== journal du serveur MCP ==", chemin.read_text()[-4000:].replace(CLE, "***"))
        raise
