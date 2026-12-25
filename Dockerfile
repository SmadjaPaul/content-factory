# Atelier vidéo en HTTP (PLT-1083). Voir docs/deploiement.md. amd64 et arm64.
# Construit par .github/workflows/e2e-image-http.yml ; publié dans GHCR par publish-image.yml.
ARG PYTHON=python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ARG NODE=node:24.24.0-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202
# Instantané Debian : mêmes paquets à chaque construction. L'avancer pour les correctifs de sécurité.
ARG DEBIAN_SNAPSHOT=20261220T000000Z

FROM ${PYTHON} AS base
ARG DEBIAN_SNAPSHOT
RUN sed -i \
      -e "s|^URIs: http://deb.debian.org/debian-security|URIs: http://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}|" \
      -e "s|^URIs: http://deb.debian.org/debian\$|URIs: http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}|" \
      /etc/apt/sources.list.d/debian.sources \
 && grep -c snapshot.debian.org /etc/apt/sources.list.d/debian.sources \
 && printf 'Acquire::Check-Valid-Until "false";\nAcquire::Retries "5";\n' > /etc/apt/apt.conf.d/99snapshot

# whisper.cpp v1.9.6 (MIT), sans instructions propres à la machine de construction.
FROM base AS sources
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git cmake g++ make
RUN git init -q /whisper && cd /whisper \
 && git fetch -q --depth 1 https://github.com/ggml-org/whisper.cpp 96ec4d9823e9d0211944172da35f9f29134af990 \
 && git checkout -q FETCH_HEAD \
 && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF > /dev/null \
 && cmake --build build --target whisper-cli whisper-vad-speech-segments -j "$(nproc)" > /dev/null
RUN git init -q /makemyclip && cd /makemyclip \
 && git fetch -q --depth 1 https://github.com/MakeMyClip/editor c1873ff7c2737f5a90311c73d1d63085acde40b4 \
 && git checkout -q FETCH_HEAD && rm -rf .git

# MakeMyClip (MIT).
FROM ${NODE} AS makemyclip
COPY --from=sources /makemyclip /opt/makemyclip
WORKDIR /opt/makemyclip
RUN corepack enable && pnpm install --frozen-lockfile && pnpm build \
 && CI=true pnpm prune --prod --ignore-scripts

FROM base
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-liberation libgomp1 tini \
 && rm -rf /var/lib/apt/lists/*
COPY --from=makemyclip /usr/local/bin/node /usr/local/bin/node
COPY --from=makemyclip /opt/makemyclip /opt/makemyclip
COPY --from=sources /whisper/build/bin/whisper-cli /usr/local/bin/whisper-cli
# Détection de voix (Silero v6.2.0, MIT) : le modèle de 885 Ko vient du dépôt whisper.cpp épinglé.
COPY --from=sources /whisper/build/bin/whisper-vad-speech-segments /usr/local/bin/whisper-vad-speech-segments
COPY --from=sources /whisper/models/for-tests-silero-v6.2.0-ggml.bin /usr/local/share/ggml-silero-v6.2.0.bin
# Licences MIT de whisper.cpp et du modèle Silero.
COPY --from=sources /whisper/LICENSE /usr/local/share/licenses/whisper.cpp/LICENSE
COPY image/licences/silero-vad-LICENSE /usr/local/share/licenses/silero-vad/LICENSE
COPY image/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY content_factory /app/content_factory
RUN mkdir /donnees && chown 10001:10001 /donnees
WORKDIR /app
USER 10001:10001
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    CF_RACINE=/donnees/racine CF_HTTP_ACCES=/config/acces.json CF_HTTP_ECOUTE=0.0.0.0 CF_HTTP_PORT=8000 \
    CF_NODE=/usr/local/bin/node CF_MAKEMYCLIP_CLI=/opt/makemyclip/dist/cli.js \
    CF_WHISPER_PATH=/usr/local/bin/whisper-cli CF_VOIX_MODELES=/modeles \
    CF_VAD_PATH=/usr/local/bin/whisper-vad-speech-segments CF_VAD_MODELE=/usr/local/share/ggml-silero-v6.2.0.bin \
    MAKEMYCLIP_WHISPER_MODEL=/modeles/ggml-large-v3-turbo-q5_0.bin
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s CMD ["python3", "-m", "content_factory.mcp_http", "sonde"]
# tini : arrêt propre et aucun sous-processus zombie.
ENTRYPOINT ["tini", "--", "python3", "-m", "content_factory.mcp_http"]
CMD ["servir"]
