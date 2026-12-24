#!/usr/bin/env bash
# Essai jetable (PLT-1075) : vrai serveur MCP, vrai moteur, vrai Postmill v2.0.0.
# Aucun secret : compte et cle crees sur place, detruits a la sortie. Machine GitHub seulement
# (Docker). Demarrage de Postmill repris du banc kube-ops tests/e2e-postmill-mcp/run.sh.
# Attend : CF_MAKEMYCLIP_CLI, CF_WHISPER_PATH, MAKEMYCLIP_WHISPER_MODEL, CF_PYTHON, CF_SOURCE.
# Avec CF_PARCOURS=.../parcours_http.py (image, PLT-1083) : CF_PYTHON, CF_SOURCE, CF_IMAGE, CF_MODELES.
set -euo pipefail
cd "$(dirname "$0")/../.."
postmill=ghcr.io/postmill-ai/postmill-app:v2.0.0@sha256:d74a2747b00c0419a7e413c95e0fec3a46e1bbd6803b551c68a5a4d1887c1705
valkey=valkey/valkey:9-alpine@sha256:63acba13b60aa26caba528dd1db935fc635607daf043cd49f76162187059784c
postgres=postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325
site=https://postmill.example.test
work=$(mktemp -d)

net=banc-$(openssl rand -hex 4)
# shellcheck disable=SC2329 # appelee par trap
cleanup() {
  docker ps -aq --filter "name=^$net-" | xargs -r docker rm -fv >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rm -rf "$work" || true
}
trap cleanup EXIT
start() { docker run -d --name "$net-$1" --network "$net" --network-alias "$1" "${@:2}" >/dev/null; } # <nom> <args>

docker network create "$net" >/dev/null
start pg -e POSTGRES_PASSWORD=banc -e POSTGRES_DB=postmill "$postgres"
start valkey "$valkey"
for _ in $(seq 60); do docker exec "$net-pg" pg_isready -q -h 127.0.0.1 -d postmill && break; sleep 1; done
start postmill -p 127.0.0.1::5000 \
  -e MAIN_URL=$site -e FRONTEND_URL=$site -e NEXT_PUBLIC_BACKEND_URL=$site/api -e BACKEND_INTERNAL_URL=http://localhost:3000 \
  -e DATABASE_URL=postgresql://postgres:banc@pg:5432/postmill -e REDIS_URL=redis://valkey:6379/0 -e IS_GENERAL=true \
  -e DISABLE_REGISTRATION=false -e STORAGE_PROVIDER=local -e UPLOAD_DIRECTORY=/uploads --tmpfs /uploads:mode=1777 \
  -e "JWT_SECRET=$(openssl rand -hex 32)" -e "ENCRYPTION_KEY=$(openssl rand -hex 32)" "$postmill"
pm=http://$(docker port "$net-postmill" 5000/tcp | head -1)
for _ in $(seq 90); do curl -fsS -m 5 -o /dev/null "$pm/api/health/live" 2>/dev/null && break; sleep 4; done
curl -fsS "$pm/api/health/live" || { docker logs --tail 60 "$net-postmill"; exit 1; }
echo

api() { curl -sS -m 60 -H "Origin: $site" -H 'Content-Type: application/json' "$@"; }
api -D "$work/h" -o "$work/register" "$pm/api/auth/register" \
  -d "{\"provider\":\"LOCAL\",\"email\":\"banc@example.com\",\"password\":\"$(openssl rand -hex 16)Aa1!\",\"company\":\"banc\",\"name\":\"banc\"}"
jwt=$(sed -n 's/^[Ss]et-[Cc]ookie: auth=\([^;]*\).*/\1/p' "$work/h" | tr -d '\r')
[ -n "$jwt" ] || { echo "inscription refusee"; docker logs --tail 40 "$net-postmill"; exit 1; }
api -H "auth: $jwt" -o "$work/key" "$pm/api/user/api-keys" -d '{"name":"banc"}'
pmkey=$(jq -r '.plaintext // empty' "$work/key")
[ -n "$pmkey" ] || { echo "cle refusee"; exit 1; }

rc=0
POSTMILL_URL=$pm POSTMILL_API_KEY=$pmkey CF_SITE=$site "$CF_PYTHON" "${CF_PARCOURS:-tests/e2e-postmill-depot/parcours.py}" || rc=1
if [ $rc -ne 0 ]; then # diagnostic seulement
  { docker logs "$net-postmill" 2>&1 | grep -iE 'warn|error|upload' | cut -c1-700 | tail -30; } || true
fi
exit $rc
