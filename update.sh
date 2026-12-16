#!/usr/bin/env bash
set -euo pipefail

compose() { docker compose --project-directory "$PWD" -f compose.yaml -f compose.server.yaml "$@"; }

wait_for_apps() {
    local deadline=$((SECONDS + 60))
    until compose exec -T bot python -c '
import socket, urllib.request
with socket.create_connection(("parser", 8091), timeout=2):
    pass
with urllib.request.urlopen("http://localhost:8000/health", timeout=3) as response:
    assert response.status == 200
' >/dev/null 2>&1; do
        (( SECONDS < deadline )) || return 1
        sleep 2
    done
}

finish() {
    local status=$? service
    trap - EXIT
    set +e
    if (( status != 0 && switching )); then
        printf 'Ошибка запуска. Восстанавливаю прежние сервисы приложения.\n' >&2
        # Compose may already have removed the former containers. Recreate
        # from their actual images and the manifests saved before git pull.
        for service in database parser bot https; do
            if [[ -v "old_tags[$service]" ]]; then
                if ! docker compose --project-directory "$PWD" -f "$backup/compose.yaml" \
                    -f "$backup/compose.server.yaml" -f "$backup/images.yaml" \
                    up -d --no-deps --no-build --pull never "$service"; then
                    printf 'Не удалось восстановить %s. Копия конфигурации: %s\n' "$service" "$backup" >&2
                    return "$status"
                fi
            else
                if ! compose stop "$service"; then
                    printf 'Не удалось остановить %s при восстановлении. Копия конфигурации: %s\n' "$service" "$backup" >&2
                    return "$status"
                fi
            fi
        done
        if [[ -v 'old_tags[bot]' && -v 'old_tags[parser]' ]] && ! wait_for_apps; then
            printf 'Восстановленные сервисы не прошли проверку. Копия конфигурации: %s\n' "$backup" >&2
            return "$status"
        fi
    fi
    for service in "${!old_tags[@]}"; do docker image rm "${old_tags[$service]}" >/dev/null; done
    rm -f -- "$backup/compose.yaml" "$backup/compose.server.yaml" "$backup/images.yaml"
    rmdir -- "$backup"
    return "$status"
}

main() {
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
    exec 9<.
    flock -n 9 || { printf 'Обновление уже выполняется.\n' >&2; return 1; }
    git rev-parse --verify --quiet '@{upstream}' >/dev/null || {
        printf 'У текущей ветки не настроен upstream.\n' >&2
        return 1
    }
    compose config --quiet
    backup=$(mktemp -d)
    switching=0
    declare -gA old_tags=()
    trap finish EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    cp -- compose.yaml compose.server.yaml "$backup/"
    printf 'services:\n' > "$backup/images.yaml"
    local service container image tag
    for service in database parser bot https; do
        container=$(compose ps --status running --quiet "$service")
        if [[ -n "$container" ]]; then
            image=$(docker inspect --format '{{.Image}}' "$container")
            tag="labor-market-update-backup:$service-${backup##*.}"
            docker image tag "$image" "$tag"
            old_tags[$service]=$tag
            printf '  %s:\n    image: %s\n' "$service" "$tag" >> "$backup/images.yaml"
        fi
    done

    git pull --ff-only
    compose config --quiet
    compose build database parser bot https

    switching=1
    compose up -d --no-build --wait --wait-timeout 330
    wait_for_apps || { printf 'Бот или парсер не прошёл проверку готовности.\n' >&2; return 1; }
    switching=0
    printf 'Обновление завершено: %s\n' "$(git rev-parse --short HEAD)"
}

main "$@"
