"""Garde de l'agent : il ne survit ni au serveur qui l'a lancé, ni à son délai maximal.

``python -I garde.py FD DELAI_S commande...``, dans un groupe de processus neuf. FD est la
lecture d'un tube dont seul le serveur tient l'écriture : la fin de fichier dit que le serveur est
mort, quelle qu'en soit la cause (SIGKILL compris), sans rien avoir à noter. Un veilleur détaché
attend, puis tue le groupe ; ce processus devient l'agent (même PID). Linux et macOS.
"""

import os
import select
import signal
import sys
import time


def _veiller(lien: int, delai_s: float) -> None:
    nul = os.open(os.devnull, os.O_RDWR)
    for flux in (0, 1, 2):
        os.dup2(nul, flux)
    attente = select.poll()
    attente.register(lien, select.POLLIN)
    fin = time.monotonic() + delai_s
    while (reste := fin - time.monotonic()) > 0:
        if attente.poll(min(reste, 3600) * 1000) and not os.read(lien, 1):
            break
    os.killpg(os.getpgrp(), signal.SIGKILL)  # ce veilleur compris


def main(arguments: list[str]) -> None:
    lien, delai_s, commande = int(arguments[0]), float(arguments[1]), arguments[2:]
    if os.getpgrp() != os.getpid():  # le veilleur tuerait le groupe de l'appelant
        sys.exit("garde : un groupe de processus neuf est exigé")
    intermediaire = os.fork()
    if not intermediaire:
        if not os.fork():  # détaché : l'agent n'a pas d'enfant qu'il ignore
            try:
                _veiller(lien, delai_s)
            finally:
                os._exit(1)
        os._exit(0)
    os.waitpid(intermediaire, 0)
    os.close(lien)
    for nom in ("SIGPIPE", "SIGXFSZ"):  # ignorés par Python : l'agent reprend le défaut
        signal.signal(getattr(signal, nom), signal.SIG_DFL)
    try:
        os.execvp(commande[0], commande)
    except OSError as erreur:
        print(f"garde : agent introuvable ou non exécutable ({erreur.strerror})", file=sys.stderr, flush=True)
        os._exit(127)


if __name__ == "__main__":
    main(sys.argv[1:])
