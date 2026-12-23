#!/usr/bin/env python3
"""
Resolve NetBox interfaces to the VRF name to configure on the device.

Order (matches the vrf_zone_validators.InterfaceVRFHasInstance rules):
  1. Interface custom field vrf_instance set  -> that instance's local_name
  2. Interface VRF (zone) set                 -> the single VRF Instance for that zone on
                                                 the device, else on the device's fabric
  3. No VRF                                   -> None (default VRF)

Anything ambiguous or inconsistent raises VRFResolutionError, so automation stops
instead of guessing.

Library use:
    r = VRFResolver("https://netbox.example.com", token)
    r.local_vrf(interface_id)          -> "red" | None
    r.device_plan(device_id)           -> [{"interface": "Vlan100", "zone": "prod", "local_vrf": "red", ...}]

CLI:
    ./vrf_resolver.py --device leaf01
"""

import argparse
import json
import os
import sys
from functools import lru_cache

import requests

from vrf_env import load_env

CO = "plugins/custom-objects/vrf-instance/"


class VRFResolutionError(Exception):
    pass


class VRFResolver:
    def __init__(self, url, token, verify=True):
        self.base = url.rstrip("/") + "/api/"
        self.s = requests.Session()
        self.s.verify = verify
        scheme = "Bearer" if token.startswith("nbt_") else "Token"
        self.s.headers.update({"Authorization": f"{scheme} {token}", "Accept": "application/json"})

    # --- HTTP -------------------------------------------------------------

    def _get(self, path, **params):
        r = self.s.get(self.base + path, params=params, timeout=30)
        r.raise_for_status()
        return r.json()

    def _list(self, path, **params):
        params.setdefault("limit", 1000)
        data = self._get(path, **params)
        out = list(data["results"])
        while data.get("next"):
            r = self.s.get(data["next"], timeout=30)
            r.raise_for_status()
            data = r.json()
            out.extend(data["results"])
        return out

    @lru_cache(maxsize=None)
    def _device(self, device_id):
        return self._get(f"dcim/devices/{device_id}/")

    @lru_cache(maxsize=None)
    def _instance(self, instance_id):
        return self._get(f"{CO}{instance_id}/")

    @lru_cache(maxsize=None)
    def _instances(self, scope, scope_id, vrf_id):
        return tuple(self._list(CO, **{f"{scope}_id": scope_id, "vrf_id": vrf_id}))

    # --- resolution -------------------------------------------------------

    @staticmethod
    def _id(ref):
        return ref.get("id") if isinstance(ref, dict) else ref

    def _fabric_id(self, device_id):
        return self._id((self._device(device_id).get("custom_fields") or {}).get("fabric"))

    def resolve(self, iface):
        """iface: a dcim/interfaces API object. Returns the VRF Instance dict, or None."""
        label = f"{iface['device']['name']} {iface['name']}"
        zone = iface.get("vrf")
        inst_id = self._id((iface.get("custom_fields") or {}).get("vrf_instance"))
        dev_id = iface["device"]["id"]
        fabric_id = self._fabric_id(dev_id)

        if inst_id:
            inst = self._instance(inst_id)
            if not zone or self._id(inst["vrf"]) != zone["id"]:
                raise VRFResolutionError(
                    f"{label}: VRF Instance {inst['display']} is in zone {inst['vrf']['display']}, "
                    f"interface VRF is {zone['name'] if zone else 'none'}")
            if self._id(inst.get("device")) != dev_id and (
                    not fabric_id or self._id(inst.get("fabric")) != fabric_id):
                raise VRFResolutionError(f"{label}: VRF Instance {inst['display']} is not on this device/fabric")
            return inst

        if not zone:
            return None

        hits = self._instances("device", dev_id, zone["id"])
        if not hits and fabric_id:
            hits = self._instances("fabric", fabric_id, zone["id"])
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise VRFResolutionError(f"{label}: no VRF Instance for zone {zone['name']} on device or fabric")
        names = ", ".join(sorted(h["local_name"] for h in hits))
        raise VRFResolutionError(
            f"{label}: zone {zone['name']} maps to several local VRFs ({names}); set the interface's VRF Instance")

    def local_vrf(self, interface_id):
        inst = self.resolve(self._get(f"dcim/interfaces/{interface_id}/"))
        return inst["local_name"] if inst else None

    def device_plan(self, device_id, include_default=False):
        """Per-interface VRF plan for a device. Raises on the first unresolvable interface."""
        plan = []
        for iface in self._list("dcim/interfaces/", device_id=device_id):
            inst = self.resolve(iface)
            if inst is None and not include_default:
                continue
            plan.append({
                "interface": iface["name"],
                "zone": iface["vrf"]["name"] if iface.get("vrf") else None,
                "local_vrf": inst["local_name"] if inst else None,
                "rd": inst.get("rd") if inst else None,
                "l3vni": inst.get("l3vni") if inst else None,
                "instance_id": inst["id"] if inst else None,
            })
        return plan


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    p.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--device", help="device name")
    g.add_argument("--interface-id", type=int)
    p.add_argument("--insecure", action="store_true")
    a = p.parse_args()
    if not a.url or not a.token:
        p.error("NetBox URL and token are required")
    r = VRFResolver(a.url, a.token, verify=not a.insecure)
    try:
        if a.interface_id:
            print(json.dumps({"interface_id": a.interface_id, "local_vrf": r.local_vrf(a.interface_id)}))
        else:
            devs = r._list("dcim/devices/", name=a.device)
            if len(devs) != 1:
                sys.exit(f"device {a.device!r}: found {len(devs)}")
            print(json.dumps(r.device_plan(devs[0]["id"]), indent=2))
    except VRFResolutionError as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
