#!/usr/bin/env python3
"""Remove the VRF security-zone resources managed by vrf_zones_deploy.py.

Dry-run by default. Use --apply to delete matching custom-object records,
schema, custom fields, choice sets, and the configured zone VRFs.
Keep this script alongside vrf_zones_deploy.py.

This cannot restore values that the deploy script changed on pre-existing
objects. All records, fields, and constraints under the Fabric and VRF Instance
types are deleted, including any added outside the deploy script. Matching
custom-field values are also deleted. Prefixes, IP addresses, and interfaces
are never deleted; zone VRFs referenced by them are skipped. The separately
installed validators and configuration.py entries are not removed.
"""

import argparse
import os
import sys

import urllib3

from vrf_env import load_env
from vrf_zones_deploy import CO_API, NetBox, ZONES, _norm


CUSTOM_FIELD_NAMES = [
    "zone_trust_level",
    "firewall_zone_name",
    "exempt_global_unique",
    "fabric",
    "vrf_instance",
]
CHOICE_SET_NAMES = ["vrf_zone_trust_level", "fabric_type", "lifecycle_status"]
COT_SLUGS = ["vrf-instance", "fabric"]
VRF_REFERENCE_ENDPOINTS = [
    ("ipam/prefixes/", "prefixes"),
    ("ipam/ip-addresses/", "IP addresses"),
    ("dcim/interfaces/", "interfaces"),
]


def named_objects(nb, endpoint, names):
    results = []
    for name in names:
        results.extend(
            obj for obj in nb.all(endpoint, name=name)
            if obj.get("name") == name
        )
    return results


def describe(obj):
    return obj.get("display") or obj.get("name") or f"id {obj['id']}"


def add_items(plan, phase, endpoint, objects, label):
    plan[phase] = [
        (endpoint, obj, f"{label} {describe(obj)}")
        for obj in objects
    ]


def main():
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    parser.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="perform deletions (default is dry-run)")
    mode.add_argument("--dry-run", action="store_true", help="list planned deletions without changing anything")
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
        sys.exit("Custom Objects plugin not found in /api/status/ plugins.")

    cot_endpoint = f"{CO_API}/custom-object-types/"
    cots = {
        obj["slug"]: obj for obj in nb.all(cot_endpoint)
        if obj.get("slug") in COT_SLUGS
    }

    plan = {}
    for slug in COT_SLUGS:
        cot = cots.get(slug)
        if cot is None:
            continue
        # Delete records before their types and referenced schema.
        records = nb.all(f"{CO_API}/{slug}/")
        add_items(plan, f"records:{slug}", f"{CO_API}/{slug}/", records, f"{slug} record")

    custom_fields = named_objects(nb, "extras/custom-fields/", CUSTOM_FIELD_NAMES)
    add_items(plan, "custom-fields", "extras/custom-fields/", custom_fields, "custom field")

    constraint_endpoint = f"{CO_API}/custom-object-type-constraints/"
    field_endpoint = f"{CO_API}/custom-object-type-fields/"
    constraints = []
    fields = []
    for cot in cots.values():
        constraints.extend(
            obj for obj in nb.all(constraint_endpoint, custom_object_type_id=cot["id"])
            if _norm(obj.get("custom_object_type")) == cot["id"]
        )
        fields.extend(
            obj for obj in nb.all(field_endpoint, custom_object_type_id=cot["id"])
            if _norm(obj.get("custom_object_type")) == cot["id"]
        )
    add_items(plan, "constraints", constraint_endpoint, constraints, "constraint")
    add_items(plan, "object-fields", field_endpoint, fields, "custom object field")

    add_items(
        plan,
        "object-types",
        cot_endpoint,
        [cots[slug] for slug in COT_SLUGS if slug in cots],
        "custom object type",
    )
    choice_sets = named_objects(nb, "extras/custom-field-choice-sets/", CHOICE_SET_NAMES)
    add_items(plan, "choice-sets", "extras/custom-field-choice-sets/", choice_sets, "choice set")

    zone_vrfs = named_objects(nb, "ipam/vrfs/", [zone["name"] for zone in ZONES])
    blocked_vrfs = []
    deletable_vrfs = []
    for vrf in zone_vrfs:
        references = []
        for endpoint, label in VRF_REFERENCE_ENDPOINTS:
            matches = nb.all(endpoint, vrf_id=vrf["id"])
            references.extend((label, obj) for obj in matches)
        if references:
            blocked_vrfs.append((vrf, references))
        else:
            deletable_vrfs.append(vrf)
    add_items(plan, "zone-vrfs", "ipam/vrfs/", deletable_vrfs, "zone VRF")

    print("\nPlanned deletions:")
    total = 0
    for phase, items in plan.items():
        print(f"  {phase}: {len(items)}")
        for _, obj, label in items:
            print(f"    - {label} (id {obj['id']})")
            total += 1
    if blocked_vrfs:
        print("\nZone VRFs kept because they still have attached data:")
        for vrf, references in blocked_vrfs:
            counts = {}
            for label, _ in references:
                counts[label] = counts.get(label, 0) + 1
            summary = ", ".join(f"{count} {label}" for label, count in counts.items())
            print(f"  - {vrf['name']}: {summary}")

    if dry_run:
        print(f"\nDry run only: {total} deletion(s) would be attempted. Use --apply to proceed.")
        return

    print(
        "\nWARNING: applying will delete matching resources and all records, fields, "
        "and constraints under the Fabric and VRF Instance types, including any "
        "that existed before deployment."
    )
    for items in plan.values():
        for endpoint, obj, label in items:
            nb._req("DELETE", f"{endpoint}{obj['id']}/")
            print(f"  deleted  {label}")

    if blocked_vrfs:
        print("\nCleanup completed except for the zone VRFs listed above; remove their attached data first.")
    else:
        print("\nCleanup complete.")


if __name__ == "__main__":
    main()
