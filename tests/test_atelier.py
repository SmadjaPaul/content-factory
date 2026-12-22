import json
import multiprocessing
import stat
import tempfile
import time
import unittest
from pathlib import Path

from content_factory.atelier import Atelier, CommandeRefusee, creer_espace
from content_factory.errors import (
    ConflictError,
    ContentFactoryError,
    IntegrityError,
    InvalidRequest,
    PermissionDenied,
)
from content_factory.identity import AgentPrincipal, HumanPrincipal
from content_factory.media import MediaInfo

FUTUR = "2999-01-01T00:00:00.000Z"
TEXTES = "bonjour à tous voici la démonstration du montage".split()


class FauxMoteur:
    """Moteur simulé ; note chaque appel dans un fichier, lisible entre processus."""

    def __init__(self, trace: Path, *, echec: bool = False) -> None:
        self.trace, self.echec = trace, echec

    def _noter(self, ligne: str) -> None:
        with self.trace.open("a") as flux:
            flux.write(ligne + "\n")

    def transcrire(self, media, dossier, *, source_id="src-1"):
        self._noter("transcrire")
        return [{"id": i, "source_id": source_id, "texte": t, "debut_ms": 200 + 600 * i, "fin_ms": 600 + 600 * i}
                for i, t in enumerate(TEXTES)]

    def pauses(self, media):
        return []

    def rendre(self, document, medias, ratio, sortie, dossier):
        self._noter("rendre")
        time.sleep(0.2)
        Path(sortie).write_bytes(b"MP4 " + ratio.encode())
        if self.echec:
            raise InvalidRequest("panne du moteur")
        return sortie


def sonde(chemin):
    return MediaInfo(duration_ms=8000, codec="h264", width=1920, height=1080, fps=25.0, container="mp4")


def humain(sujet):
    return HumanPrincipal(sujet)


def ouvrir(tmp, principal, **options):
    tmp = Path(tmp)
    moteur = options.pop("moteur", None) or FauxMoteur(tmp / "appels.txt")
    return Atelier(tmp / "racine", moteur, principal, depot=tmp / "depot", sonde=sonde, **options)


def supprimer(premier, dernier):
    return [{"op": "supprimer_mots", "premier_mot": premier, "dernier_mot": dernier}]


class Cas(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.tmp = Path(dossier.name).resolve()
        (self.tmp / "depot").mkdir()
        (self.tmp / "depot" / "rush.mp4").write_bytes(b"video originale")
        self.ws = creer_espace(self.tmp / "racine", "Alice", "alice")
        self.alice = self.atelier(humain("alice"))

    def atelier(self, principal, **options):
        atelier = ouvrir(self.tmp, principal, **options)
        self.addCleanup(atelier.fermer)
        return atelier

    def agent(self, proprietaire=None, nom="agent-local"):
        delegation = (proprietaire or self.alice).deleguer(nom, expire_le=FUTUR)
        scopes = tuple(self.alice.bus.state.get("Delegation", delegation)["permissions"])
        return self.atelier(AgentPrincipal(nom, scopes=scopes, delegation_id=delegation))

    def monte(self, atelier=None):
        atelier = atelier or self.alice
        production = atelier.creer_production("Démo")["production_id"]
        atelier.importer(production, "rush.mp4")
        atelier.monter(production)
        return production

    def appels(self, nom):
        trace = self.tmp / "appels.txt"
        return trace.read_text().split().count(nom) if trace.exists() else 0


class Parcours(Cas):
    def test_complet(self):
        agent = self.agent()
        production = self.monte(agent)
        montage = agent.lire_montage(production)
        self.assertEqual((montage["version"], len(montage["mots"])), (1, len(TEXTES)))
        corrige = agent.corriger(production, supprimer(0, 2), "retire le bonjour", 1)
        self.assertEqual(corrige["version"], 2)
        self.assertFalse(agent.lire_montage(production)["mots"][0]["visible"])
        self.assertEqual(agent.revenir_a(production, 1, version_attendue=2)["version"], 3)
        versions = agent.lister_versions(production)
        self.assertEqual(versions[1]["message"], "retire le bonjour")
        self.assertEqual(versions[1]["resume"], corrige["resume"])
        self.assertEqual(versions[2]["duree_ms"], versions[0]["duree_ms"])
        premier = agent.previsualiser(production)
        self.assertFalse(premier["reutilise"])
        self.assertTrue(agent.exporter(production, "16:9")["reutilise"])
        self.assertEqual(Path(agent.exporter(production, "9:16")["chemin"]).read_bytes(), b"MP4 9:16")
        self.assertEqual(self.appels("rendre"), 2)
        agent.demander_approbation(production)
        self.assertEqual(self.alice.approuver(production, 3)["etape"], "approved")
        self.assertTrue(self.alice.lister_versions(production)[2]["approuvee"])
        # Une correction après approbation rouvre le montage.
        agent.corriger(production, supprimer(3, 3), "retire voici", 3)
        self.assertEqual(agent.lire_montage(production)["etape"], "edit")

    def test_demande_impossible_ne_cree_rien(self):
        production = self.monte()
        for operations in (supprimer(0, 99), supprimer(0, len(TEXTES) - 1),
                           supprimer(0, 0) + [{"op": "supprimer_plan", "clip_id": "plan-9"}]):
            with self.assertRaises(ContentFactoryError):
                self.alice.corriger(production, operations, "impossible", 1)
        with self.assertRaises(ConflictError):
            self.alice.corriger(production, supprimer(0, 0), "en retard", 7)
        with self.assertRaises(InvalidRequest):
            self.alice.revenir_a(production, 1)
        self.assertEqual(len(self.alice.lister_versions(production)), 1)


class Persistance(Cas):
    def test_redemarrage_et_rejeu(self):
        production = self.alice.creer_production("Démo", cle="c1")["production_id"]
        media = self.alice.importer(production, "rush.mp4", cle="i1")
        v1 = self.alice.monter(production, cle="m1")
        v2 = self.alice.corriger(production, supprimer(0, 0), "coupe", 1, cle="k1")
        evenements = len(self.alice.bus.audit.events)
        self.alice.fermer()

        relu = self.atelier(humain("alice"))
        self.assertEqual(relu.creer_production("Démo", cle="c1")["production_id"], production)
        self.assertEqual(relu.importer(production, "rush.mp4", cle="i1"), media)
        self.assertEqual(relu.importer(production, "rush.mp4"), media)
        self.assertEqual(relu.monter(production, cle="m1"), v1)
        self.assertEqual(relu.corriger(production, supprimer(0, 0), "coupe", 1, cle="k1"), v2)
        with self.assertRaises(ConflictError):
            relu.corriger(production, supprimer(1, 1), "autre", 1, cle="k1")
        self.assertEqual(len(relu.lister_productions()), 1)
        self.assertEqual(len(relu.lister_versions(production)), 2)
        self.assertEqual(len(relu.bus.state.all("MediaAsset")), 1)
        self.assertEqual(len(relu.bus.audit.events), evenements)
        self.assertEqual(self.appels("transcrire"), 1)

    def test_idempotence_et_refus_du_bus_persistes(self):
        enveloppe = self.alice._enveloppe(
            "production.create", {"title": "T", "target_ratio": "16:9", "target_duration_ms": 1000})
        premier = self.alice.bus.execute(enveloppe, principal=self.alice.principal)
        intrus = dict(enveloppe, actor="eve", idempotency_key="autre")
        self.alice.bus.execute(intrus, principal=humain("eve"))
        relu = self.atelier(humain("alice"))
        rejeu = relu.bus.execute(enveloppe, principal=relu.principal)
        self.assertTrue(rejeu.replayed)
        self.assertEqual(rejeu.result, premier.result)
        self.assertEqual([e["actor"] for e in relu.bus.denied.events], ["eve"])


class Isolation(Cas):
    def test_trois_workspaces(self):
        ateliers = {"alice": self.alice}
        for nom in ("bruno", "chloe"):
            creer_espace(self.tmp / "racine", nom, nom)
            ateliers[nom] = self.atelier(humain(nom))
        productions = {nom: self.monte(a) for nom, a in ateliers.items()}
        for nom, atelier in ateliers.items():
            self.assertEqual([p["production_id"] for p in atelier.lister_productions()], [productions[nom]])
            for autre, cible in productions.items():
                if autre == nom:
                    continue
                for tentative in (
                        lambda: atelier.lire_montage(cible), lambda: atelier.lister_versions(cible),
                        lambda: atelier.importer(cible, "rush.mp4"), lambda: atelier.monter(cible),
                        lambda: atelier.corriger(cible, supprimer(0, 0), "vol", 1),
                        lambda: atelier.revenir_a(cible, 1), lambda: atelier.previsualiser(cible),
                        lambda: atelier.exporter(cible, "9:16"), lambda: atelier.demander_approbation(cible),
                        lambda: atelier.approuver(cible, 1)):
                    with self.assertRaisesRegex(InvalidRequest, "production inconnue"):
                        tentative()
        for faux in ("prod_" + "0" * 32, "../" + self.ws, productions["bruno"] + "/..", None):
            with self.assertRaisesRegex(InvalidRequest, "production inconnue"):
                self.alice.lire_montage(faux)
        for dossier in (self.tmp / "racine").glob("ws_*"):
            self.assertEqual(len(list(dossier.iterdir())), 1)
        with self.assertRaises(PermissionDenied):
            ouvrir(self.tmp, humain("bruno"), workspace_id=self.ws)
        # Un agent d'alice ne sort pas du workspace d'alice, même en le demandant.
        agent = self.agent()
        with self.assertRaises(PermissionDenied):
            ouvrir(self.tmp, agent.principal, workspace_id=ateliers["bruno"].workspace_id)


class Droits(Cas):
    def test_agent_n_approuve_pas(self):
        agent = self.agent()
        production = self.monte(agent)
        agent.demander_approbation(production)
        with self.assertRaisesRegex(CommandeRefusee, "décision humaine"):
            agent.approuver(production, 1)
        self.assertEqual(self.alice.lire_montage(production)["etape"], "review")
        self.assertEqual(self.alice.bus.state.all("Approval"), [])
        dernier = self.alice.bus.audit.events[-1]
        self.assertEqual((dernier["action"], dernier["payload"]["status"]), ("approval.decide", "rejected"))

    def test_refus_metier_conserve_dans_l_audit(self):
        production = self.monte()
        self.alice.demander_approbation(production)
        with self.assertRaisesRegex(CommandeRefusee, "transition interdite"):
            self.alice.demander_approbation(production)
        dernier = self.alice.bus.audit.events[-1]
        self.assertEqual((dernier["action"], dernier["payload"]["status"]), ("production.transition", "rejected"))

    def test_delegation_revoquee(self):
        agent = self.agent()
        production = self.monte(agent)
        self.alice.revoquer(agent.principal.delegation_id)
        with self.assertRaises(PermissionDenied):
            agent.lire_montage(production)
        with self.assertRaises(PermissionDenied):
            agent.corriger(production, supprimer(0, 0), "trop tard", 1)


class Fichiers(Cas):
    def test_import_limite_au_depot(self):
        production = self.alice.creer_production("Démo")["production_id"]
        (self.tmp / "secret.mp4").write_bytes(b"secret")
        (self.tmp / "depot" / "lien.mp4").symlink_to(self.tmp / "secret.mp4")
        (self.tmp / "depot" / "note.txt").write_text("x")
        for chemin in ("../secret.mp4", str(self.tmp / "secret.mp4"), "lien.mp4", "note.txt", "absent.mp4"):
            with self.assertRaises(InvalidRequest):
                self.alice.importer(production, chemin)
        self.assertEqual(self.alice.bus.state.all("MediaAsset"), [])

    def test_original_intact_et_verifie(self):
        production = self.monte()
        [original] = (self.tmp / "racine" / self.ws / production / "originaux").iterdir()
        self.alice.corriger(production, supprimer(0, 0), "coupe", 1)
        self.alice.exporter(production, "16:9")
        self.assertEqual(original.read_bytes(), b"video originale")
        self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o444)
        self.assertEqual((self.tmp / "depot" / "rush.mp4").read_bytes(), b"video originale")
        original.chmod(0o644)
        original.write_bytes(b"alteree")
        with self.assertRaises(IntegrityError):
            self.alice.exporter(production, "9:16")
        self.assertEqual(self.appels("rendre"), 1)

    def test_echec_de_rendu_sans_etat_corrompu(self):
        production = self.monte()
        panne = self.atelier(humain("alice"), moteur=FauxMoteur(self.tmp / "appels.txt", echec=True))
        with self.assertRaisesRegex(InvalidRequest, "panne"):
            panne.exporter(production, "16:9")
        rendus = self.tmp / "racine" / self.ws / production / "rendus"
        self.assertEqual(list(rendus.iterdir()), [])
        self.assertEqual([t["state"] for t in self.alice.bus.state.all("Task")], ["failed"])
        self.assertFalse(self.alice.exporter(production, "16:9")["reutilise"])
        self.assertEqual(len(self.alice.lister_versions(production)), 1)


def _processus(tmp, action, production, numero, barriere, file):
    atelier = ouvrir(tmp, humain("alice"))
    barriere.wait()
    try:
        if action == "corriger":
            atelier.corriger(production, supprimer(numero, numero), f"processus {numero}", 1)
            file.put("ok")
        elif action == "rendre":
            file.put("reutilise" if atelier.exporter(production, "9:16")["reutilise"] else "ok")
        else:
            for i in range(20):
                atelier.creer_production(f"p{numero}-{i}")
            file.put("ok")
    except ConflictError:
        file.put("conflit")
    except BaseException as erreur:
        file.put(repr(erreur))


class Concurrence(Cas):
    def lancer(self, action, production=""):
        contexte = multiprocessing.get_context("spawn")
        barriere, file = contexte.Barrier(2), contexte.Queue()
        processus = [contexte.Process(target=_processus, args=(str(self.tmp), action, production, n, barriere, file))
                     for n in (0, 1)]
        for p in processus:
            p.start()
        resultats = sorted(file.get(timeout=60) for _ in processus)
        for p in processus:
            p.join(60)
        return resultats

    def test_deux_processus_ecrivent(self):
        self.assertEqual(self.lancer("creer"), ["ok", "ok"])
        self.assertEqual(len(self.alice.lister_productions()), 40)
        self.assertEqual(len(self.alice.bus.audit.events), 40)

    def test_deux_corrections_de_la_meme_version(self):
        production = self.monte()
        self.assertEqual(self.lancer("corriger", production), ["conflit", "ok"])
        self.assertEqual([v["version"] for v in self.alice.lister_versions(production)], [1, 2])

    def test_un_seul_rendu(self):
        production = self.monte()
        self.assertEqual(self.lancer("rendre", production), ["ok", "reutilise"])
        self.assertEqual(self.appels("rendre"), 1)


if __name__ == "__main__":
    unittest.main()
