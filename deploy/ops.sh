#!/usr/bin/env bash
# Run as root from an extracted release. Never source operator-supplied secrets.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
base=/srv/growagent
web=/var/www/growagent
envfile=$base/.env
has_cr() { [[ "$(LC_ALL=C tr -cd '\r' < "$1" | wc -c | tr -d ' ')" != "0" ]]; }
if [[ -f ../VERSION ]] && has_cr ../VERSION; then
    echo "VERSION contains CRLF; rebuild the release package with LF" >&2
    exit 1
fi
export RELEASE
RELEASE=$(cat ../VERSION)
[[ $RELEASE =~ ^[0-9a-f]{40}$ ]] || {
    echo "VERSION must contain one 40-character lowercase git SHA" >&2
    exit 1
}
profiles=()
if [[ -f "$envfile" ]] && grep -Eq '^POR_ENABLE_RAG=(true|1)$' "$envfile"; then
    profiles=(--profile rag)
fi
dc() { docker compose "${profiles[@]}" --env-file "$envfile" -f compose.yaml "$@"; }
verify_release() {
    # Packaging normalizes these to LF before hashing; reject CRLF explicitly
    # instead of letting sha256sum report an opaque filename mismatch.
    for file in VERSION SHA256SUMS deploy/ops.sh; do
        if [[ -f "../$file" ]] && has_cr "../$file"; then
            echo "$file contains CRLF; rebuild the release package with LF" >&2
            return 1
        fi
    done
    [[ -s ../VERSION && -s ../SHA256SUMS && -f ../images.tar && -f ../dist/index.html ]] || {
        echo "Release is incomplete" >&2
        return 1
    }
    (cd .. && sha256sum -c SHA256SUMS)
}
case ${1:-} in
  init)
    # Interactive once. Never print secrets or put them in command arguments.
    [[ ! -e "$envfile" && ! -e /etc/nginx/growagent.htpasswd ]] || {
      echo "Credentials already exist; refusing to overwrite" >&2; exit 1;
    }
    read -rsp 'DashScope API key: ' key; echo
    [[ $key =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "Invalid key format"; exit 1; }
    read -rsp 'Basic password for demo (at least 16 characters): ' pass; echo
    [[ ${#pass} -ge 16 ]] || { echo "Password too short"; exit 1; }
    hash=$(printf '%s\n' "$pass" | openssl passwd -6 -stdin)
    install -d -m 700 "$base"
    {
      printf 'PG_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 32)"
      printf 'DB_PASSWORD=%s\n' "$(openssl rand -hex 32)"
      printf 'API_TOKEN=%s\n' "$(openssl rand -hex 32)"
      printf 'DASHSCOPE_API_KEY=%s\n' "$key"
      sed -n '/^OWNER=/p; /^POR_/p; /^TAVILY_API_KEY=/p' env.example
    } > "$envfile"
    printf 'demo:%s\n' "$hash" > /etc/nginx/growagent.htpasswd
    chgrp www-data /etc/nginx/growagent.htpasswd
    chmod 640 /etc/nginx/growagent.htpasswd
    ;;
  install)
    verify_release
    dc config -q
    token=$(sed -n 's/^API_TOKEN=//p' "$envfile")
    [[ $token =~ ^[0-9a-f]{64}$ ]] || { echo "Invalid API_TOKEN"; exit 1; }
    test -s /etc/nginx/growagent.htpasswd
    chmod 644 init.sql
    docker load -i ../images.tar
    install -d -m 700 -o 10001 -g 10001 "$base/workspace"
    install -d -m 755 "$web" "$web/$RELEASE"
    cp -R ../dist/. "$web/$RELEASE/"
    chmod -R u=rwX,go=rX "$web/$RELEASE"
    if (( ${#profiles[@]} == 0 )); then dc --profile rag stop worker; fi
    dc up -d --wait --wait-timeout 150 db
    if (( ${#profiles[@]} )); then
      dc stop worker
      dc run --rm --no-deps worker python -m por.rag.worker init
    fi
    dc up -d --wait --wait-timeout 150
    # Warm up the existing lazy table initialization without putting the token in argv.
    printf 'Authorization: Bearer %s\n' "$token" |
      curl -fsS -H @- http://127.0.0.1:8000/sessions >/dev/null
    printf 'proxy_set_header Authorization "Bearer %s";\n' "$token" > /etc/nginx/growagent-token.inc.new
    chmod 600 /etc/nginx/growagent-token.inc.new
    mv -f /etc/nginx/growagent-token.inc.new /etc/nginx/growagent-token.inc
    if [[ ! -e /etc/nginx/sites-available/growagent ]]; then
      install -m 644 nginx.conf /etc/nginx/sites-available/growagent
    fi
    ln -sfn /etc/nginx/sites-available/growagent /etc/nginx/sites-enabled/growagent
    nginx -t
    ln -sfn "$web/$RELEASE" "$web/current.new"
    mv -Tf "$web/current.new" "$web/current"
    ln -sfn "$(realpath ..)" "$base/current"
    systemctl enable --now nginx
    systemctl reload nginx
    ;;
  backup)
    dir="$base/backups/$(date -u +%Y%m%dT%H%M%SZ)"
    mkdir -p "$base/backups"
    mkdir "$dir"
    services=(api)
    if dc --profile rag ps --status running --services | grep -qx worker; then services+=(worker); fi
    dc --profile rag stop "${services[@]}"
    trap 'dc --profile rag start "${services[@]}"' EXIT
    dc exec -T db pg_dump -U postgres -Fc growagent > "$dir/db.dump"
    dc exec -T db pg_restore -l < "$dir/db.dump" >/dev/null
    tar -C "$base" -czf "$dir/workspace.tgz" workspace
    cp ../VERSION "$dir/"
    (cd "$dir" && sha256sum db.dump workspace.tgz VERSION > SHA256SUMS)
    echo "$dir"
    ;;
  verify) verify_release ;;
  compose) shift; dc "$@" ;;
  *) echo "Usage: bash ops.sh init|install|backup|verify|compose ..." >&2; exit 2 ;;
esac
