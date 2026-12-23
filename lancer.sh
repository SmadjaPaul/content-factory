#!/bin/bash
# Lance la page locale : ./lancer.sh [--port N] [--racine DOSSIER]. Voir docs/page-locale.md.
# Variables (toutes facultatives) : CF_OUTILS, CF_PYTHON, CF_VENV, CF_NODE, CF_VERROU, CF_CLAUDE.
set -eu
DEPOT=$(cd "$(dirname "$0")" && pwd)

# Outils vidéo : CF_OUTILS, sinon le dossier de travail voisin du dépôt ou de ses worktrees.
if [ -z "${CF_OUTILS:-}" ]; then
  for d in "$DEPOT/../content-factory-nuit/outils" "$DEPOT/../../content-factory-nuit/outils"; do
    if [ -d "$d" ]; then CF_OUTILS=$(cd "$d" && pwd); break; fi
  done
fi
if [ -n "${CF_OUTILS:-}" ]; then
  export CF_OUTILS
  if [ -f "$CF_OUTILS/env.sh" ]; then
    set +eu; . "$CF_OUTILS/env.sh" || echo "Attention : $CF_OUTILS/env.sh s'est terminé avec une erreur." >&2; set -eu
  fi
  if [ -z "${CF_VERROU:-}" ] && [ -x "$CF_OUTILS/verrou.sh" ]; then export CF_VERROU="$CF_OUTILS/verrou.sh"; fi
else
  echo "Attention : CF_OUTILS non défini (MakeMyClip et modèle) ; voir docs/moteur-montage.md." >&2
fi

if command -v mise >/dev/null 2>&1; then
  if [ -z "${CF_NODE:-}" ]; then n=$(mise where node@24 2>/dev/null) && export CF_NODE="$n/bin/node"; fi
  if [ -z "${CF_PYTHON:-}" ]; then p=$(mise where python@3.12 2>/dev/null) && CF_PYTHON="$p/bin/python3"; fi
fi
case "${MAKEMYCLIP_FFMPEG_PATH:-}" in
  */*) PATH="$(dirname "$MAKEMYCLIP_FFMPEG_PATH"):$PATH"; export PATH ;;
esac
command -v ffprobe >/dev/null 2>&1 || echo "Attention : ffprobe introuvable." >&2

# Environnement Python avec le paquet mcp, créé s'il manque.
VENV=${CF_VENV:-$HOME/.content-factory/venv}
if [ ! -x "$VENV/bin/python" ]; then
  PYTHON=${CF_PYTHON:-python3}
  "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    { echo "Python 3.11 ou plus récent requis (CF_PYTHON)." >&2; exit 1; }
  "$PYTHON" -m venv "$VENV"
fi
if ! "$VENV/bin/python" -c 'import mcp' >/dev/null 2>&1; then
  SPEC=$(sed -n 's/^mcp = \["\([^"]*\)"\].*/\1/p' "$DEPOT/pyproject.toml")
  echo "Installation de ${SPEC:-mcp==2.4.1} dans $VENV (PyPI)…" >&2
  "$VENV/bin/python" -m pip install --quiet "${SPEC:-mcp==2.4.1}" ||
    echo "Attention : paquet mcp non installé ; les demandes de correction attendront." >&2
fi

export CF_MCP_PYTHON=${CF_MCP_PYTHON:-$VENV/bin/python}
export PYTHONPATH="$DEPOT${PYTHONPATH:+:$PYTHONPATH}"
cd "$DEPOT"
exec "$VENV/bin/python" -m content_factory.web "$@"
