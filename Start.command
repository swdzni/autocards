#!/bin/bash
# Finder starts Terminal outside the project. Always use the directory of this file.
set -euo pipefail
umask 077
cd -P -- "$(dirname -- "$0")"
unset PYTHONHOME PYTHONPATH VIRTUAL_ENV
export PYTHONUTF8=1 PYTHONNOUSERSITE=1
if [ "$(uname -s)" != Darwin ]; then
    echo "Start.command предназначен для macOS. Запуск на Linux описан в README.md." >&2
    exit 1
fi

arch=$(uname -m)
case "$arch" in
    arm64)
        wheel=11/e6/4aa347863e6dfd61e834e529ea8b0d16e357cc798ced8af406cc13cb1f35/uv-0.13.15-py3-none-macosx_11_0_arm64.whl
        sha=ad07db18d9b73584fdd080232756121175c8444f09a1c2198c5652f5ff28a796 ;;
    x86_64)
        wheel=56/40/51cc69e0b10352e7904b3fa2e578449d829326d49e7ad29a1d5e0c49673e/uv-0.13.15-py3-none-macosx_10_12_x86_64.whl
        sha=c3ca48aa0e7c8a9af3af6317f4e9c7be139df337a0bb3c6259512cc650f18680 ;;
    *) echo "Неизвестная архитектура Mac: $arch" >&2; exit 1 ;;
esac

runtime="$PWD/.macos/$arch"
mkdir -p "$runtime"
uv="$runtime/uv-0.13.15"
venv="$runtime/venv"
python="$venv/bin/python"
deps=requirements-macos.txt

bootstrap() {
    echo "Загружаю uv для Mac ($arch)…"
    tmp=$(mktemp -d "$runtime/download.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    curl -fL --proto '=https' --proto-redir '=https' --retry 3 --connect-timeout 20 \
        "https://files.pythonhosted.org/packages/$wheel" -o "$tmp/uv.whl"
    if [ "$(shasum -a 256 < "$tmp/uv.whl" | cut -d ' ' -f1)" != "$sha" ]; then
        echo "Ошибка проверки загрузки uv. Повторите запуск." >&2
        exit 1
    fi
    unzip -p "$tmp/uv.whl" 'uv-0.13.15.data/scripts/uv' > "$tmp/uv"
    chmod 700 "$tmp/uv"
    mv "$tmp/uv" "$uv"
    rm -rf -- "$tmp"
    trap - EXIT
}

if [ ! -x "$python" ] || ! cmp -s "$deps" "$runtime/installed.txt"; then
    if [ ! -x "$uv" ]; then bootstrap; fi
    echo "Подготавливаю Python 3.13 и библиотеки…"
    if [ ! -x "$python" ]; then
        "$uv" --no-config venv --no-project --managed-python --python 3.13 --clear "$venv"
    fi
    "$uv" --no-config pip install --python "$python" --only-binary :all: --require-hashes -r "$deps"
    "$uv" --no-config pip check --python "$python"
    cp "$deps" "$runtime/installed.txt"
fi

if [ -z "${SSL_CERT_FILE:-}" ]; then
    SSL_CERT_FILE=$("$python" -m certifi)
    export SSL_CERT_FILE
fi
if [ "${1:-}" = --self-test ]; then
    exec "$python" -m unittest discover -s tests -q
fi
if [ "$#" -eq 0 ] && [ ! -f .env ] && [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
    cp -n .env.example .env
    chmod 600 .env
    echo "Создан .env. Заполните его данными магазина и Telegram, затем сохраните."
    if [ -t 0 ]; then
        open -e "$PWD/.env" || echo "Откройте .env в любом текстовом редакторе."
        read -r -p "После сохранения нажмите Enter для запуска бота или Ctrl+C для выхода. "
    else
        exit 1
    fi
fi
exec "$python" -m autocards "$@"
