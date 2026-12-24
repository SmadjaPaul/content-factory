"""La vraie image, en HTTP (PLT-1083) : importer, monter, exporter, déposer. Machine GitHub (Docker).

Lancé par ``run.sh`` avec un Postmill v2.0.0 jetable. ``CF_SANS_POSTMILL=1`` (arm64 : Postmill
n'est publié que pour amd64) arrête le parcours avant le dépôt. Aucun moteur simulé.
"""

import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SANS_POSTMILL = os.environ.get("CF_SANS_POSTMILL") == "1"
for variable in ("POSTMILL_URL", "POSTMILL_API_KEY", "CF_SITE"):
    os.environ.setdefault(variable, "")
from parcours import CLE, PM, SITE, fichiers_postmill, sha, sonder  # noqa: E402

IMAGE, MODELES = os.environ["CF_IMAGE"], os.environ["CF_MODELES"]
PORT, URL = 8000, "http://127.0.0.1:8000"
NOM = f"atelier-{secrets.token_hex(4)}"
VOLUME = f"{NOM}-donnees"
JETONS = {nom: secrets.token_hex(32) for nom in ("alice", "bob")}
FUTUR = "2999-01-01T00:00:00.000Z"
DURCI = ["--read-only", "--tmpfs", "/tmp:size=512m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
MESURES = []
#: Limite du conteneur : 4 processeurs au plus, moins si la machine en a moins.
PROCESSEURS = str(min(4, os.cpu_count() or 1))


def docker(*args):
    fait = subprocess.run(["docker", *args], capture_output=True, text=True)
    assert fait.returncode == 0, f"docker {args[0]} : {fait.stderr.strip()[-2000:]}"
    return fait.stdout.strip()


def dans(*commande):
    return docker("exec", NOM, *commande)


def attendre_sain():
    for _ in range(90):
        if docker("inspect", "-f", "{{.State.Health.Status}}", NOM) == "healthy":
            return
        time.sleep(1)
    raise AssertionError("conteneur jamais sain")


def cpu_s():
    ligne = next(l for l in dans("cat", "/sys/fs/cgroup/cpu.stat").splitlines() if l.startswith("usage_usec"))
    return int(ligne.split()[1]) / 1e6


def mesurer(etape, debut, cpu_avant):
    pic = int(dans("cat", "/sys/fs/cgroup/memory.peak"))
    MESURES.append(f"{etape} : {time.monotonic() - debut:.0f} s, {cpu_s() - cpu_avant:.0f} s de processeur, "
                   f"pic mémoire du conteneur {pic / 1e9:.2f} Go")
    print(MESURES[-1], flush=True)


def relancer():
    """Redémarre le conteneur : le pic mémoire repart de zéro, les travaux en cours sont perdus."""
    docker("restart", "-t", "20", NOM)
    attendre_sain()


def statut(jeton, **entetes):
    corps = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    tous = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18", **entetes}
    if jeton:
        tous["Authorization"] = f"Bearer {jeton}"
    try:
        with urllib.request.urlopen(urllib.request.Request(URL + "/mcp", corps, tous), timeout=20) as reponse:
            return reponse.status
    except urllib.error.HTTPError as erreur:
        return erreur.code


def mcp(personne, scenario):
    async def jouer():
        with anyio.fail_after(1500):
            entetes = {"Authorization": f"Bearer {JETONS[personne]}"}
            async with httpx2.AsyncClient(headers=entetes, trust_env=False, timeout=60) as http:
                async with Client(streamable_http_client(URL + "/mcp", http_client=http)) as client:
                    async def appeler(nom, **arguments):
                        debut = time.monotonic()
                        reponse = await client.call_tool(nom, arguments)
                        duree = time.monotonic() - debut
                        assert duree < 30, f"{nom} : appel resté ouvert {duree:.0f} s"
                        texte = reponse.content[0].text
                        assert not CLE or CLE not in texte, "clé Postmill dans une réponse"
                        return reponse.is_error, texte if reponse.is_error else json.loads(texte)

                    async def ok(nom, **arguments):
                        while True:
                            erreur, resultat = await appeler(nom, **arguments)
                            assert not erreur, f"{nom} : {resultat}"
                            if resultat.get("etat") != "en_cours":
                                return resultat
                            await anyio.sleep(1)

                    async def refus(attendu, nom, **arguments):
                        erreur, texte = await appeler(nom, **arguments)
                        assert erreur and attendu in texte, f"{nom} aurait dû refuser ({attendu}) : {texte}"
                        print(f"refus attendu — {personne}, {nom} : {texte}")

                    return await scenario(appeler, ok, refus)

    return anyio.run(jouer)


def preparer(tmp):
    """Volume de données, rush, accès et clés : les gestes de l'administrateur."""
    docker("volume", "create", VOLUME)
    rush = tmp / "rush.mp4"
    # 45 s de l'interview CC BY 3.0 (voir docs/depot-postmill.md).
    subprocess.check_call(["ffmpeg", "-v", "error", "-nostdin", "-ss", "20", "-t", "45", "-i", os.environ["CF_SOURCE"],
                           "-c:v", "libx264", "-preset", "fast", "-c:a", "aac", str(rush)])
    with open(rush, "rb") as flux:
        subprocess.run(["docker", "run", "--rm", "-i", *DURCI, "-v", f"{VOLUME}:/donnees", "--entrypoint", "sh", IMAGE,
                        "-c", "mkdir -p /donnees/depot/alice /donnees/depot/bob && cat > /donnees/depot/alice/rush.mp4"],
                       stdin=flux, check=True)
    config, cles = tmp / "config", tmp / "secrets"
    config.mkdir()
    cles.mkdir()
    acces = []
    for nom, jeton in JETONS.items():
        droits = json.loads(docker("run", "--rm", *DURCI, "-v", f"{VOLUME}:/donnees", IMAGE, "amorcer",
                                   "--sujet", nom, "--agent", f"agent-{nom}", "--expire-le", FUTUR))
        (cles / f"postmill-{nom}").write_text((CLE or "absente") if nom == "alice" else "pas-une-cle")
        acces.append({"nom": nom, "jeton_sha256": hashlib.sha256(jeton.encode()).hexdigest(),
                      "depot": f"/donnees/depot/{nom}", "postmill_cle_fichier": f"/secrets/postmill-{nom}", **droits})
    (config / "acces.json").write_text(json.dumps({"acces": acces}))
    for chemin in (tmp, config, cles, *config.iterdir(), *cles.iterdir()):
        chemin.chmod(0o755 if chemin.is_dir() else 0o644)  # lisibles par le compte 10001
    docker("run", "-d", "--name", NOM, "--network", "host", *DURCI, "--memory", "4g", "--cpus", PROCESSEURS,
           "--health-interval", "2s", "-v", f"{VOLUME}:/donnees", "-v", f"{MODELES}:/modeles:ro",
           "-v", f"{config}:/config:ro", "-v", f"{cles}:/secrets:ro", "-e", "CF_HTTP_ECOUTE=127.0.0.1",
           "-e", f"CF_HTTP_HOTES=127.0.0.1:{PORT}", "-e", "CF_HTTP_ATTENTE=2", "-e", f"POSTMILL_URL={PM}", IMAGE)
    attendre_sain()


def main():
    tmp = Path(tempfile.mkdtemp())
    preparer(tmp)
    assert dans("id", "-u") == "10001"
    assert subprocess.run(["docker", "exec", NOM, "touch", "/app/x"], capture_output=True).returncode != 0

    assert statut(JETONS["alice"]) == 200
    assert statut(None) == 401 and statut("0" * 64) == 401
    assert statut(JETONS["alice"], Host="attaquant.example") == 421
    assert statut(JETONS["alice"], Origin="https://attaquant.example") == 403
    print("HTTP : 401 sans jeton ou jeton faux, 421 Host inconnu, 403 Origin inconnue")

    async def lancer_montage(appeler, ok, refus):
        p = (await ok("creer_production", titre="Essai image", ratio="16:9"))["production_id"]
        await ok("importer", production_id=p, chemin="rush.mp4")
        erreur, premier = await appeler("monter", production_id=p)
        assert not erreur and premier["etat"] == "en_cours", premier
        return p

    p = mcp("alice", lancer_montage)
    time.sleep(3)
    relancer()  # arrêt pendant la transcription
    print("conteneur redémarré pendant monter")

    async def monter(appeler, ok, refus):
        print("monter après redémarrage :", json.dumps(await ok("monter", production_id=p))[:400])
        visibles = [m for m in (await ok("lire_montage", production_id=p))["mots"] if m["visible"]]
        assert len(visibles) > 40, "transcription trop courte"
        await ok("corriger", production_id=p, version_attendue=1, message="retire ces mots",
                 operations=[{"op": "supprimer_mots", "premier_mot": visibles[10]["id"],
                              "dernier_mot": visibles[17]["id"]}])
        await refus("outil inconnu", "approuver", production_id=p, version=2)
        return (await ok("lister_versions", production_id=p))["versions"][-1]["duree_ms"] / 1000

    debut, avant = time.monotonic(), cpu_s()
    duree = mcp("alice", monter)
    mesurer("transcription et montage (45 s de rush)", debut, avant)

    relancer()

    async def exporter(appeler, ok, refus):
        return await ok("exporter", production_id=p, ratio="16:9")

    debut, avant = time.monotonic(), cpu_s()
    rendu = mcp("alice", exporter)
    mesurer(f"rendu 1080p de {duree:.0f} s", debut, avant)
    local = tmp / "export.mp4"
    docker("cp", f"{NOM}:/donnees/racine/{rendu['fichier']}", str(local))
    dimensions, mesuree, codec = sonder(local)
    assert sha(local) == rendu["sha256"] and dimensions == (1920, 1080) and abs(mesuree - duree) < 0.5
    print(f"export : {dimensions[0]}x{dimensions[1]} {codec} {mesuree:.2f} s, SHA-256 {rendu['sha256']}")

    async def bob(appeler, ok, refus):
        assert (await ok("lister_productions"))["productions"] == []
        await refus("production inconnue", "lire_montage", production_id=p)
        await refus("production inconnue", "deposer_dans_postmill", production_id=p, ratio="16:9")

    mcp("bob", bob)

    if not SANS_POSTMILL:
        async def deposer(appeler, ok, refus):
            return await ok("deposer_dans_postmill", production_id=p, ratio="16:9")

        depose = mcp("alice", deposer)
        assert depose["sha256"] == rendu["sha256"] and depose["url"].startswith(f"{SITE}/uploads/"), depose
        relu = tmp / "relu.mp4"
        urllib.request.urlretrieve(PM + depose["url"][len(SITE):], relu)
        assert sha(relu) == rendu["sha256"], "SHA-256 différent après relecture"
        assert depose["fichier_id"] in fichiers_postmill()
        print(f"Postmill : fichier {depose['fichier_id']} relu, SHA-256 identique, retrouvé par filesSearch")

    debut = time.monotonic()
    docker("stop", "-t", "30", NOM)
    code = int(docker("inspect", "-f", "{{.State.ExitCode}}", NOM))
    assert code in (0, 143) and time.monotonic() - debut < 20, f"arrêt non propre : code {code}"
    journal = subprocess.run(["docker", "logs", NOM], capture_output=True, text=True, check=True)
    for secret in (*JETONS.values(), CLE):
        assert not secret or secret not in journal.stdout + journal.stderr, "secret dans le journal"
    taille = int(docker("image", "inspect", "-f", "{{.Size}}", IMAGE))
    print(f"arrêt propre (code {code}) ; journal sans jeton ni clé ; image {taille / 1e9:.2f} Go")
    print(f"OK (conteneur limité à {PROCESSEURS} processeurs et 4 Gio)", *MESURES, sep="\n")


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        subprocess.run(["docker", "logs", "--tail", "60", NOM])
        raise
    finally:
        subprocess.run(["docker", "rm", "-fv", NOM], capture_output=True)
        subprocess.run(["docker", "volume", "rm", VOLUME], capture_output=True)
