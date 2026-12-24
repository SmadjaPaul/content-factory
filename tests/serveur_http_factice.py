"""Le vrai serveur HTTP avec le moteur factice (lancé en sous-processus par test_mcp_http)."""

import os
from pathlib import Path

from content_factory import mcp_http
from tests.serveur_mcp_factice import Moteur
from tests.test_atelier import sonde

if __name__ == "__main__":
    mcp_http.servir(os.environ, moteur=Moteur(Path(os.environ["CF_RACINE"]).parent / "appels.txt"), sonde=sonde)
