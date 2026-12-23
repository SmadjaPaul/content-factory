"""Le vrai serveur MCP avec un moteur factice (lancé en sous-processus par test_mcp_serveur)."""

import os
import signal
import sys
import time
from pathlib import Path

from content_factory import mcp_serveur
from content_factory.errors import InvalidRequest
from content_factory.moteurs import ErreurMoteur
from tests.test_atelier import FauxMoteur, sonde


class Moteur(FauxMoteur):
    """Bavard, réglable par l'environnement : lenteur, panne, arrêt brutal."""

    def _tuer(self, etape):
        if os.environ.get("CF_TEST_TUER") == etape:
            os.kill(os.getpid(), signal.SIGKILL)

    def transcrire(self, media, dossier, **options):
        self._tuer("transcrire")
        drapeau = Path(self.trace).parent / "panne-passagere"
        if drapeau.exists():
            time.sleep(float(os.environ.get("CF_TEST_LENTEUR", "0")))
            drapeau.unlink()
            raise InvalidRequest("panne passagère")
        return super().transcrire(media, dossier, **options)

    def rendre(self, document, medias, ratio, sortie, dossier):
        print("bruit d'un outil : ne doit pas toucher le protocole", flush=True)
        os.write(1, b"bruit d'un sous-processus\n")
        self._noter("postiz=" + ",".join(sorted(v for v in os.environ if v.startswith("POSTIZ_"))))
        Path(sortie).write_bytes(b"partiel")
        self._tuer("rendre")
        time.sleep(float(os.environ.get("CF_TEST_LENTEUR", "0")))
        if os.environ.get("CF_TEST_PANNE") == "moteur":
            raise ErreurMoteur(f"ffmpeg a échoué (code 1) : {sortie}: Traceback secret")
        if os.environ.get("CF_TEST_PANNE") == "bogue":
            raise RuntimeError(f"bogue interne {sortie}")
        if os.environ.get("CF_TEST_PANNE") == "metier":
            raise InvalidRequest(f"rendu impossible : {sortie}")
        return super().rendre(document, medias, ratio, sortie, dossier)


if __name__ == "__main__":
    arguments = sys.argv[1:]
    trace = Path(arguments[arguments.index("--racine") + 1]).parent / "appels.txt"
    def sonder(chemin):
        if Path(chemin).read_bytes() == b"illisible":  # comme ffprobe : le chemin dans le message
            raise InvalidRequest(f"échec de ffprobe : {chemin}: Invalid data")
        time.sleep(float(os.environ.get("CF_TEST_LENTEUR", "0")))
        return sonde(chemin)

    mcp_serveur.main(arguments, moteur=Moteur(trace), sonde=sonder)
