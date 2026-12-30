#!/usr/bin/env bash
# Install or remove klipper-fast-cancel.
#
# Links fast_cancel.py into Klipper's extras folder, or into Kalico's plugins
# folder, so `git pull` here (or Moonraker's update manager) updates it, and
# hides the link from Klipper's git status so Klipper updates keep working.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./install.sh [-k KLIPPER_DIR] [--uninstall]

  -k, --klipper-dir DIR  Klipper or Kalico checkout (default: ~/klipper)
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

extras_entry="klippy/extras/fast_cancel.py"
plugins_entry="klippy/plugins/fast_cancel.py"
target="${repo_dir}/fast_cancel.py"
exclude_file="${klipper_dir}/.git/info/exclude"

if [ ! -d "${klipper_dir}/klippy/extras" ]; then
    echo "Klipper not found: ${klipper_dir}/klippy/extras does not exist." >&2
    echo "Pass the Klipper checkout with -k DIR." >&2
    exit 1
fi

# Remove the link at $1, a path in the Klipper checkout, and its exclude entry
remove_link() {
    local link="${klipper_dir}/$1"
    if [ -L "${link}" ]; then
        rm -- "${link}"
        echo "Removed ${link}"
    elif [ -e "${link}" ]; then
        echo "${link} is not a link; left it alone." >&2
    fi
    if [ -f "${exclude_file}" ] && grep -qxF "$1" "${exclude_file}"; then
        # Keeps the old file if it cannot write the new one
        sed -i "\\#^${1//./\\.}\$#d" "${exclude_file}"
        echo "Removed $1 from ${exclude_file}"
    fi
}

# Before its first release the module was called cancel_guard, and this script
# linked it into extras, always with an absolute target
remove_old_link() {
    local old_entry="klippy/extras/cancel_guard.py"
    if [[ "$(readlink "${klipper_dir}/${old_entry}")" = /*/cancel_guard.py ]]; then
        remove_link "${old_entry}"
    fi
}

if [ "${action}" = install ]; then
    # Only Kalico has this file. The folder alone can be left over from Kalico
    # in a checkout that was switched back to Klipper.
    if [ -e "${klipper_dir}/klippy/plugins/__init__.py" ]; then
        entry="${plugins_entry}" other_entry="${extras_entry}"
    else
        entry="${extras_entry}" other_entry="${plugins_entry}"
    fi
    link="${klipper_dir}/${entry}"
    # By default Kalico doesn't start if the module is in both folders
    for file in "${link}" "${klipper_dir}/${other_entry}"; do
        if [ -e "${file}" ] && [ ! -L "${file}" ]; then
            echo "${file} exists and is not a link; remove it first." >&2
            exit 1
        fi
    done
    ln -sfn "${target}" "${link}"
    echo "Linked ${link} -> ${target}"
    remove_link "${other_entry}"
    remove_old_link
    if [ -d "${klipper_dir}/.git" ] && ! grep -qxF "${entry}" "${exclude_file}" 2>/dev/null; then
        mkdir -p "$(dirname "${exclude_file}")"
        # Don't join a last line that has no newline
        if [ -s "${exclude_file}" ] && [ -n "$(tail -c 1 "${exclude_file}")" ]; then
            echo >> "${exclude_file}"
        fi
        echo "${entry}" >> "${exclude_file}"
        echo "Added ${entry} to ${exclude_file}"
    fi
    echo "Done. Add [fast_cancel] to printer.cfg, then restart Klipper:"
    echo "  sudo systemctl restart klipper"
else
    if [ ! -L "${klipper_dir}/${extras_entry}" ] && [ ! -L "${klipper_dir}/${plugins_entry}" ]; then
        echo "fast_cancel.py is not installed."
    fi
    remove_old_link
    remove_link "${extras_entry}"
    remove_link "${plugins_entry}"
    echo "Remove [fast_cancel] and checks of printer.fast_cancel from your"
    echo "config, then restart Klipper: sudo systemctl restart klipper"
fi
