#!/usr/bin/env bash
# Reverses vrf_zone_validators_install.sh on one NetBox node:
#   - removes the managed "VRF-ZONE-VALIDATORS" block from configuration.py
#     (after backing the file up),
#   - deletes the installed vrf_zone_validators.py module and its bytecode,
#   - restarts and checks netbox and netbox-rq.
#
# Usage: ./vrf_zone_validators_uninstall.sh [--dry-run]
set -Eeuo pipefail

dry_run=0
case "${1:-}" in
    "") ;;
    --dry-run|-n) dry_run=1 ;;
    -h|--help)
        printf 'Usage: %s [--dry-run]\n' "$0"
        exit 0
        ;;
    *)
        printf 'Unknown argument: %s\n' "$1" >&2
        exit 2
        ;;
esac

if [[ ${EUID} -ne 0 && ${dry_run} -eq 0 ]]; then
    printf 'Run this script as root.\n' >&2
    exit 1
fi

target_file="/opt/netbox/netbox/vrf_zone_validators.py"
module_dir="$(dirname -- "${target_file}")"
config_file="${NETBOX_CONFIG_FILE:-/opt/netbox/netbox/netbox/configuration.py}"

if [[ ! -f "${config_file}" ]]; then
    printf 'NetBox configuration file does not exist: %s\n' "${config_file}" >&2
    printf 'Set NETBOX_CONFIG_FILE to its path and run this script again.\n' >&2
    exit 1
fi

# Remove the managed block. Refuses to continue if anything outside the block
# still references the validator module, because deleting the module would then
# stop NetBox from starting.
python3 - "${config_file}" "${dry_run}" <<'PY'
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path

path = Path(sys.argv[1]).resolve(strict=True)
dry_run = sys.argv[2] == "1"
start_marker = "# BEGIN VRF-ZONE-VALIDATORS"
end_marker = "# END VRF-ZONE-VALIDATORS"

original = path.read_text(encoding="utf-8")
starts = original.count(start_marker)
ends = original.count(end_marker)
if starts != ends or starts > 1:
    raise SystemExit(f"Managed validator block markers are inconsistent in {path}")

if starts == 0:
    updated = original
else:
    start = original.index(start_marker)
    end = original.index(end_marker, start) + len(end_marker)
    if end < len(original) and original[end] == "\n":
        end += 1
    before = original[:start].rstrip("\n")
    after = original[end:].lstrip("\n")
    if before and after:
        updated = before + "\n\n" + after
    elif before:
        updated = before + "\n"
    else:
        updated = after

leftover = [
    f"  line {number}: {line.strip()}"
    for number, line in enumerate(updated.splitlines(), start=1)
    if "vrf_zone_validators" in line
]
if leftover:
    print(
        f"{path} still references vrf_zone_validators outside the managed block:",
        file=sys.stderr,
    )
    print("\n".join(leftover), file=sys.stderr)
    raise SystemExit(
        "Remove those references first; deleting the module while they remain "
        "would stop NetBox from starting."
    )

compile(updated, str(path), "exec")

if updated == original:
    print(f"No managed validator block found in {path}")
    raise SystemExit(0)

if dry_run:
    print(f"[dry-run] Would remove the managed validator block from {path}")
    raise SystemExit(0)

timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
backup = path.with_name(f"{path.name}.bak-vrf-zone-uninstall-{timestamp}")
metadata = path.stat()
shutil.copy2(path, backup)
fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
os.close(fd)
try:
    shutil.copy2(path, temporary_name)
    Path(temporary_name).write_text(updated, encoding="utf-8")
    os.chown(temporary_name, metadata.st_uid, metadata.st_gid)
    os.chmod(temporary_name, stat.S_IMODE(metadata.st_mode))
    os.replace(temporary_name, path)
except Exception:
    try:
        os.unlink(temporary_name)
    except FileNotFoundError:
        pass
    raise

print(f"Removed validator settings from {path}")
print(f"Configuration backup: {backup}")
PY

# Remove the module and any compiled bytecode for it.
shopt -s nullglob
to_remove=()
[[ -e "${target_file}" ]] && to_remove+=("${target_file}")
to_remove+=("${module_dir}"/__pycache__/vrf_zone_validators.*.pyc)
shopt -u nullglob

if [[ ${#to_remove[@]} -eq 0 ]]; then
    printf 'No installed validator module found at %s\n' "${target_file}"
else
    for file in "${to_remove[@]}"; do
        if [[ ${dry_run} -eq 1 ]]; then
            printf '[dry-run] Would delete %s\n' "${file}"
        else
            rm -f -- "${file}"
            printf 'Deleted %s\n' "${file}"
        fi
    done
fi

if [[ ${dry_run} -eq 1 ]]; then
    printf '[dry-run] Would restart netbox and netbox-rq. Nothing was changed.\n'
    exit 0
fi

systemctl restart netbox netbox-rq

for service in netbox netbox-rq; do
    if ! systemctl is-active --quiet "${service}"; then
        printf 'Service did not become active: %s\n' "${service}" >&2
        exit 1
    fi
done

printf 'Removed the VRF zone validators and restarted netbox and netbox-rq.\n'
