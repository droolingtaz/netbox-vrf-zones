#!/usr/bin/env python3
"""Remove records created by vrf_zone_demo_create.py.

Dry-run by default. Only records whose description contains the demo marker
are selected. The deployed schema, zone VRFs, and unmarked records are kept.
Keep this script alongside vrf_zone_demo_create.py and vrf_zones_deploy.py.
"""

import argparse
import os
import sys

import urllib3

from vrf_env import load_env
from vrf_zone_demo_create import (
    ASN,
    DEVICE_ROLE,
    DEVICE_SPECS,
    DEVICE_TYPE,
    FABRIC_SPECS,
    INTERFACE_SPECS,
    IP_ADDRESSES,
    MANUFACTURER,
    MARKER,
    PREFIXES,
    RIR,
    RT_NAMES,
    SITE,
    UNDERLAY_VRF,
    VRF_INSTANCE_SPECS,
)
from vrf_zones_deploy import CO_API, NetBox


def is_demo_record(obj):
    return MARKER in (obj.get("description") or "")


def collect_marked(nb, endpoint, field, values, **extra_params):
    objects_by_id = {}
    for value in dict.fromkeys(values):
        params = {field: value, **extra_params}
        for obj in nb.all(endpoint, **params):
            if obj.get(field) == value and is_demo_record(obj):
                objects_by_id[obj["id"]] = obj
    return list(objects_by_id.values())


def find_single(nb, endpoint, field, value):
    hits = [obj for obj in nb.all(endpoint, **{field: value}) if obj.get(field) == value]
    if len(hits) > 1:
        raise SystemExit(f"More than one object at {endpoint} matches {field}={value!r}")
    return hits[0] if hits else None


def describe(obj):
    return obj.get("display") or obj.get("name") or f"id {obj['id']}"


def main():
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    parser.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="delete marked demo records")
    mode.add_argument("--dry-run", action="store_true", help="list planned deletions (default)")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification")
    args = parser.parse_args()
    if not args.url or not args.token:
        parser.error("NetBox URL and token are required (--url/--token or NETBOX_URL/NETBOX_TOKEN)")

    if args.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    dry_run = not args.apply
    nb = NetBox(args.url, args.token, dry_run=dry_run, verify=not args.insecure)
    status = nb._req("GET", "status/")
    print(f"NetBox {status.get('netbox-version')} at {args.url}{'  (DRY RUN)' if dry_run else ''}")
    plugins = status.get("plugins") or {}
    if not any("custom" in key.lower() and "object" in key.lower() for key in plugins):
        sys.exit("Custom Objects plugin not found in /api/status/.")

    devices = collect_marked(
        nb, "dcim/devices/", "name", DEVICE_SPECS.values()
    )
    devices_by_name = {device["name"]: device for device in devices}

    interfaces = []
    for device_key, name, _, _, _ in INTERFACE_SPECS:
        device_name = DEVICE_SPECS[device_key]
        device = devices_by_name.get(device_name)
        if device is None:
            device = find_single(nb, "dcim/devices/", "name", device_name)
        if device is not None:
            interfaces.extend(
                collect_marked(
                    nb, "dcim/interfaces/", "name", [name], device_id=device["id"]
                )
            )
    interfaces = list({obj["id"]: obj for obj in interfaces}.values())

    plan = [
        (
            "IP addresses",
            "ipam/ip-addresses/",
            collect_marked(nb, "ipam/ip-addresses/", "address", IP_ADDRESSES.values()),
        ),
        ("interfaces", "dcim/interfaces/", interfaces),
        (
            "VRF Instances",
            f"{CO_API}/vrf-instance/",
            collect_marked(
                nb,
                f"{CO_API}/vrf-instance/",
                "local_name",
                [spec[4] for spec in VRF_INSTANCE_SPECS],
            ),
        ),
        ("devices", "dcim/devices/", devices),
        (
            "Fabrics",
            f"{CO_API}/fabric/",
            collect_marked(
                nb, f"{CO_API}/fabric/", "name",
                [spec["name"] for spec in FABRIC_SPECS.values()],
            ),
        ),
        (
            "prefixes",
            "ipam/prefixes/",
            collect_marked(nb, "ipam/prefixes/", "prefix", PREFIXES.values()),
        ),
        (
            "underlay VRF",
            "ipam/vrfs/",
            collect_marked(nb, "ipam/vrfs/", "name", [UNDERLAY_VRF]),
        ),
        (
            "route targets",
            "ipam/route-targets/",
            collect_marked(nb, "ipam/route-targets/", "name", RT_NAMES.values()),
        ),
        (
            "ASN",
            "ipam/asns/",
            collect_marked(nb, "ipam/asns/", "asn", [ASN]),
        ),
        (
            "RIR",
            "ipam/rirs/",
            collect_marked(nb, "ipam/rirs/", "slug", [RIR["slug"]]),
        ),
        (
            "device types",
            "dcim/device-types/",
            collect_marked(nb, "dcim/device-types/", "slug", [DEVICE_TYPE["slug"]]),
        ),
        (
            "device roles",
            "dcim/device-roles/",
            collect_marked(nb, "dcim/device-roles/", "slug", [DEVICE_ROLE["slug"]]),
        ),
        (
            "manufacturers",
            "dcim/manufacturers/",
            collect_marked(nb, "dcim/manufacturers/", "slug", [MANUFACTURER["slug"]]),
        ),
        (
            "sites",
            "dcim/sites/",
            collect_marked(nb, "dcim/sites/", "slug", [SITE["slug"]]),
        ),
    ]

    print("\nPlanned deletions (marked demo records only):")
    total = 0
    for label, _, objects in plan:
        print(f"  {label}: {len(objects)}")
        for obj in objects:
            print(f"    - {describe(obj)} (id {obj['id']})")
            total += 1

    if dry_run:
        print(f"\nDry run only: {total} deletion(s) would be attempted. Use --apply to proceed.")
        return

    print(
        "\nWARNING: demo records and their stored values will be deleted. "
        "The deployed custom fields, object types, choice sets, and zone VRFs are kept."
    )
    for _, endpoint, objects in plan:
        for obj in objects:
            nb._req("DELETE", f"{endpoint}{obj['id']}/")
            print(f"  deleted  {describe(obj)} (id {obj['id']})")

    print("\nDemo cleanup complete.")


if __name__ == "__main__":
    main()
