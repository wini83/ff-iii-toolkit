#!/usr/bin/env bash
set -Eeuo pipefail

repo=wini83/ff-iii-toolkit
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
vps=false
check_only=false
for arg in "$@"; do
  case "$arg" in
    --vps) vps=true ;;
    --check) check_only=true ;;
    -h|--help)
      echo "Usage: $0 [--vps] [--check]"
      exit 0
      ;;
    *) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

if "$vps"; then
  default_dir="$script_dir"
  default_file=docker-compose.yml
  api=ff-iii-toolkit-api
  ui=ff-iii-toolkit-ui
  proxy=ff-iii-edge-proxy
else
  default_dir="$script_dir/../deploy"
  default_file=compose.production.yaml
  api=backend
  ui=frontend
  proxy=gateway
fi

env_file="${ENV_FILE:-$default_dir/.env}"
compose_file="${COMPOSE_FILE:-$default_dir/$default_file}"
proxy="${PROXY_SERVICE-$proxy}"
health_timeout="${HEALTH_TIMEOUT:-120}"
compose_args=(-f "$compose_file")
if [[ -n "${COMPOSE_OVERLAY:-}" ]]; then
  compose_args+=(-f "$COMPOSE_OVERLAY")
fi
services=("$api" "$ui")
if [[ -n "$proxy" ]]; then
  services+=("$proxy")
fi

log() { printf '[deploy] %s\n' "$*"; }
fail() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

compose() {
  local env="$1"
  shift
  docker compose --env-file "$env" "${compose_args[@]}" "$@"
}

validate_config() {
  local env="$1" version="$2" images
  compose "$env" config --quiet
  images="$(compose "$env" config --images "$api" "$ui")"
  grep -Fxq "ghcr.io/$repo-backend:$version" <<< "$images" &&
    grep -Fxq "ghcr.io/$repo-frontend:$version" <<< "$images" ||
    fail "Compose does not resolve both toolkit images to $version."
}

start_services() {
  local deadline
  compose "$env_file" up -d --wait --wait-timeout "$health_timeout" \
    --no-build --pull never "${services[@]}" || return
  deadline=$((SECONDS + health_timeout))
  until compose "$env_file" exec -T "$api" curl -fsS --max-time 3 \
      http://127.0.0.1:8000/api/system/health >/dev/null 2>&1 &&
    compose "$env_file" exec -T "$ui" node -e \
      'fetch("http://127.0.0.1:3000/", {redirect:"manual",signal:AbortSignal.timeout(3000)}).then(r=>{if(r.status>=500)process.exitCode=1}).catch(()=>process.exitCode=1)' \
      >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      printf '[deploy] Toolkit did not become ready.\n' >&2
      return 1
    fi
    sleep 2
  done
  if [[ -n "$proxy" ]]; then
    compose "$env_file" exec -T "$proxy" nginx -t &&
      compose "$env_file" exec -T "$proxy" nginx -s reload || return
  fi
}

for cmd in curl python3 docker flock; do
  command -v "$cmd" >/dev/null || fail "Required command not found: $cmd"
done
[[ -f "$env_file" ]] || fail "Environment file not found: $env_file"
[[ -f "$compose_file" ]] || fail "Compose file not found: $compose_file"
[[ "$health_timeout" =~ ^[1-9][0-9]{0,5}$ ]] || fail "Invalid HEALTH_TIMEOUT."

# Shell variables take precedence over --env-file in Docker Compose.
unset FF_III_TOOLKIT_VERSION
if ! "$check_only"; then
  exec 9>"$env_file.deploy.lock"
  flock -n 9 || fail "Another deployment is in progress."
fi
version_pattern='[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?'
version_key='^[[:space:]]*(export[[:space:]]+)?FF_III_TOOLKIT_VERSION[[:space:]]*='
current="$(sed -n 's/^FF_III_TOOLKIT_VERSION=//p' "$env_file")"
[[ "$(grep -Ec "$version_key" "$env_file" || true)" == 1 &&
  "$current" =~ ^$version_pattern$ ]] ||
  fail "Set FF_III_TOOLKIT_VERSION once, using an unquoted image tag without v, in $env_file."
validate_config "$env_file" "$current"

tag="$(
  curl -fsS --connect-timeout 10 --max-time 30 --retry 2 \
    -H 'Accept: application/vnd.github+json' \
    "https://api.github.com/repos/$repo/releases/latest" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])'
)" || fail "Could not read the latest GitHub release."
[[ "$tag" =~ ^v$version_pattern$ ]] || fail "Unexpected GitHub release tag: $tag"
latest="${tag#v}"
log "Configured image tag: $current. Latest release: $tag."
if "$check_only" || [[ "$current" == "$latest" ]]; then
  exit 0
fi

staged=
backup=
switched=false
finish() {
  local rc=$?
  trap - EXIT INT TERM
  if (( rc != 0 )) && "$switched"; then
    log "Deployment failed. Restoring $current and attempting to restart its containers."
    if mv -f -- "$backup" "$env_file"; then
      if ! start_services; then
        printf '[deploy] ERROR: Container rollback failed. Inspect Compose status and logs.\n' >&2
      fi
    else
      printf '[deploy] ERROR: Restore the original environment file from %s.\n' "$backup" >&2
      backup=
    fi
    log "Database migrations, if applied, were not rolled back."
  fi
  if [[ -n "$staged" ]]; then rm -f -- "$staged"; fi
  if [[ -n "$backup" ]]; then rm -f -- "$backup"; fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
staged="$(mktemp "$env_file.next.XXXXXX")"
backup="$(mktemp "$env_file.backup.XXXXXX")"
cp -p -- "$env_file" "$backup"
sed "s/^FF_III_TOOLKIT_VERSION=.*/FF_III_TOOLKIT_VERSION=$latest/" "$env_file" > "$staged"
chmod --reference="$env_file" "$staged"

validate_config "$staged" "$latest"
log "Pulling both images for $latest before changing $env_file."
compose "$staged" pull --policy missing "$api" "$ui"

switched=true
mv -f -- "$staged" "$env_file"
start_services
log "Deployment completed: $current → $latest."
