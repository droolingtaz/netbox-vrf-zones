#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
    printf 'Run this script as root.\n' >&2
    exit 1
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
source_file="${script_dir}/vrf_zone_validators.py"
target_file="/opt/netbox/netbox/vrf_zone_validators.py"
config_file="${NETBOX_CONFIG_FILE:-/opt/netbox/netbox/netbox/configuration.py}"

if [[ ! -s "${source_file}" ]]; then
    printf 'Validator source is missing or empty: %s\n' "${source_file}" >&2
    exit 1
fi

if [[ ! -f "${config_file}" ]]; then
    printf 'NetBox configuration file does not exist: %s\n' "${config_file}" >&2
    printf 'Set NETBOX_CONFIG_FILE to its path and run this script again.\n' >&2
    exit 1
fi

if [[ ! -d "$(dirname -- "${target_file}")" ]]; then
    printf 'NetBox module directory does not exist: %s\n' "$(dirname -- "${target_file}")" >&2
    exit 1
fi

if ! getent group netbox >/dev/null; then
    printf 'Required group "netbox" does not exist.\n' >&2
    exit 1
fi

if ! id netbox >/dev/null 2>&1; then
    printf 'Required service user "netbox" does not exist.\n' >&2
    exit 1
fi

python3 - "${config_file}" <<'PY'
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path

path = Path(sys.argv[1]).resolve(strict=True)
start_marker = "# BEGIN VRF-ZONE-VALIDATORS"
end_marker = "# END VRF-ZONE-VALIDATORS"
block = '''# BEGIN VRF-ZONE-VALIDATORS
ENFORCE_GLOBAL_UNIQUE = True

def _merge_vrf_zone_custom_validators():
    required = {
        "ipam.prefix": [
            "vrf_zone_validators.GlobalUniquePrefix",
            "vrf_zone_validators.NoCrossZoneOverlap",
        ],
        "ipam.ipaddress": [
            "vrf_zone_validators.GlobalUniqueIPAddress",
            "vrf_zone_validators.IPAddressMatchesInterfaceVRF",
        ],
        "dcim.interface": ["vrf_zone_validators.InterfaceVRFHasInstance"],
    }
    configured = globals().setdefault("CUSTOM_VALIDATORS", {})
    if not isinstance(configured, dict):
        raise TypeError("CUSTOM_VALIDATORS must be a dictionary")
    for model, validators in required.items():
        current = configured.setdefault(model, [])
        if not isinstance(current, list):
            current = list(current)
            configured[model] = current
        for validator in validators:
            if validator not in current:
                current.append(validator)

_merge_vrf_zone_custom_validators()
del _merge_vrf_zone_custom_validators
# END VRF-ZONE-VALIDATORS'''

original = path.read_text(encoding="utf-8")
if original.count(start_marker) != original.count(end_marker) or original.count(start_marker) > 1:
    raise SystemExit(f"Managed validator block markers are inconsistent in {path}")

if start_marker in original:
    start = original.index(start_marker)
    end = original.index(end_marker, start) + len(end_marker)
    updated = original[:start] + block + original[end:]
else:
    updated = original.rstrip() + "\n\n" + block + "\n"

compile(updated, str(path), "exec")
if updated == original:
    print(f"NetBox validator configuration already present in {path}")
    raise SystemExit(0)

timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
backup = path.with_name(f"{path.name}.bak-vrf-zone-{timestamp}")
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

print(f"Added validator settings to {path}")
print(f"Configuration backup: {backup}")
PY

install -o root -g netbox -m 0640 "${source_file}" "${target_file}"

if ! runuser -u netbox -- test -r "${target_file}"; then
    printf 'NetBox service user cannot read %s\n' "${target_file}" >&2
    exit 1
fi

systemctl restart netbox netbox-rq

for service in netbox netbox-rq; do
    if ! systemctl is-active --quiet "${service}"; then
        printf 'Service did not become active: %s\n' "${service}" >&2
        exit 1
    fi
done

printf 'Installed %s, configured validators, and restarted netbox and netbox-rq.\n' "${target_file}"
