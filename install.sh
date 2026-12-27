#!/usr/bin/env bash
# Install or remove klipper-cancel-guard.
#
# Links cancel_guard.py into Klipper's extras folder, so `git pull` here (or
# Moonraker's update manager) updates it, and hides the link from Klipper's
# git status so Klipper updates keep working.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./install.sh [-k KLIPPER_DIR] [--uninstall]

  -k, --klipper-dir DIR  Klipper checkout (default: ~/klipper)
      --uninstall        Remove the link instead of creating it
  -h, --help             Show this help

Restart Klipper afterwards: sudo systemctl restart klipper
EOF
}

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
klipper_dir="${HOME}/klipper"
action=install

while [ $# -gt 0 ]; do
    case "$1" in
        -k|--klipper-dir) klipper_dir="${2:?missing directory after $1}"; shift 2 ;;
        --uninstall) action=uninstall; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

extras_dir="${klipper_dir}/klippy/extras"
link="${extras_dir}/cancel_guard.py"
target="${repo_dir}/cancel_guard.py"
exclude_entry="klippy/extras/cancel_guard.py"
exclude_file="${klipper_dir}/.git/info/exclude"

if [ ! -d "${extras_dir}" ]; then
    echo "Klipper not found: ${extras_dir} does not exist." >&2
    echo "Pass the Klipper checkout with -k DIR." >&2
    exit 1
fi

if [ "${action}" = install ]; then
    if [ -e "${link}" ] && [ ! -L "${link}" ]; then
        echo "${link} exists and is not a link; remove it first." >&2
        exit 1
    fi
    ln -sfn "${target}" "${link}"
    echo "Linked ${link} -> ${target}"
    if [ -d "${klipper_dir}/.git" ] && ! grep -qxF "${exclude_entry}" "${exclude_file}" 2>/dev/null; then
        mkdir -p "$(dirname "${exclude_file}")"
        # Don't join a last line that has no newline
        if [ -s "${exclude_file}" ] && [ -n "$(tail -c 1 "${exclude_file}")" ]; then
            echo >> "${exclude_file}"
        fi
        echo "${exclude_entry}" >> "${exclude_file}"
        echo "Added ${exclude_entry} to ${exclude_file}"
    fi
    echo "Done. Add [cancel_guard] to printer.cfg, then restart Klipper:"
    echo "  sudo systemctl restart klipper"
else
    if [ -L "${link}" ]; then
        rm -- "${link}"
        echo "Removed ${link}"
    elif [ -e "${link}" ]; then
        echo "${link} is not a link; left it alone." >&2
    else
        echo "${link} is not installed."
    fi
    if [ -f "${exclude_file}" ] && grep -qxF "${exclude_entry}" "${exclude_file}"; then
        grep -vxF "${exclude_entry}" "${exclude_file}" > "${exclude_file}.tmp" || [ $? -eq 1 ]
        mv -- "${exclude_file}.tmp" "${exclude_file}"
        echo "Removed ${exclude_entry} from ${exclude_file}"
    fi
    echo "Remove [cancel_guard] and any CANCEL_GUARD_* commands from your"
    echo "config, then restart Klipper: sudo systemctl restart klipper"
fi
