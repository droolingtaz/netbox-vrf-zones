#!/usr/bin/env python3
"""Create a namespaced NetBox demo dataset for the VRF security-zone model.

Requires vrf_zones_deploy.py to have run, with the Custom Objects plugin and
vrf_zone_validators.py configured. Dry-run by default; pass --apply to create
the demo site, devices, fabrics, VRF instances, prefixes, interfaces, and IPs.
"""

import argparse
import os
import sys

import urllib3

from vrf_env import load_env
from vrf_zones_deploy import NetBox, ZONES, _norm


MARKER = "VRF-ZONE-DEMO"
UNDERLAY_VRF = "vrf-zone-demo-underlay"
SITE = {"name": "VRF Zone Demo Site", "slug": "vrf-zone-demo"}
MANUFACTURER = {"name": "VRF Zone Demo", "slug": "vrf-zone-demo"}
DEVICE_ROLE = {"name": "VRF Zone Demo Router", "slug": "vrf-zone-demo-router"}
DEVICE_TYPE = {"model": "VRF Zone Demo Virtual Router", "slug": "vrf-zone-demo-router"}
ASN = 4200000000
RIR = {"name": "VRF Zone Demo RIR", "slug": "vrf-zone-demo", "is_private": True}

PREFIXES = {
    "prod": "198.51.100.0/24",
    "dmz": "203.0.113.0/24",
    "dev": "192.0.2.0/24",
    "underlay": "198.18.0.0/24",
}

IP_ADDRESSES = {
    "prod_blue": "198.51.100.11/24",
    "prod_orange": "198.51.100.12/24",
    "dmz_guest": "203.0.113.11/24",
    "dev_sandbox": "192.0.2.11/24",
    "aci_prod": "198.51.100.21/24",
    "classic_dmz": "203.0.113.21/24",
    "device_mgmt": "192.0.2.21/24",
}

FABRIC_SPECS = {
    "evpn": {
        "name": f"{MARKER.lower()}-evpn",
        "fabric_type": "vxlan_evpn",
        "controller_url": "https://nd.example.invalid",
    },
    "aci": {
        "name": f"{MARKER.lower()}-aci",
        "fabric_type": "aci",
        "controller_url": "https://apic.example.invalid",
    },
    "classic": {
        "name": f"{MARKER.lower()}-classic",
        "fabric_type": "classic",
    },
}

DEVICE_SPECS = {
    "evpn_leaf_1": f"{MARKER.lower()}-evpn-leaf-01",
    "evpn_leaf_2": f"{MARKER.lower()}-evpn-leaf-02",
    "aci_leaf": f"{MARKER.lower()}-aci-leaf-01",
    "classic_router": f"{MARKER.lower()}-classic-edge-01",
    "standalone": f"{MARKER.lower()}-standalone-core-01",
}

RT_NAMES = {
    "prod_import": f"{ASN}:50101",
    "prod_export": f"{ASN}:50102",
    "dmz_import": f"{ASN}:50201",
    "dmz_export": f"{ASN}:50202",
    "dev_import": f"{ASN}:50301",
    "dev_export": f"{ASN}:50302",
}

VRF_INSTANCE_SPECS = [
    ("evpn_blue", "fabric", "evpn", "prod", "blue", "10.255.0.1:50001", 50001, None, "prod"),
    ("evpn_orange", "fabric", "evpn", "prod", "orange", "10.255.0.2:50002", 50002, None, "prod"),
    ("evpn_guest", "fabric", "evpn", "dmz", "guest", "10.255.0.1:50100", 50100, None, "dmz"),
    ("evpn_sandbox", "fabric", "evpn", "dev", "sandbox", "10.255.0.1:50200", 50200, None, "dev"),
    ("aci_prod", "fabric", "aci", "prod", "Demo:Prod", "auto", 60001,
     "uni/tn-Demo/ctx-Prod", "prod"),
    ("classic_dmz", "fabric", "classic", "dmz", "legacy-dmz", "10.255.0.3:50100",
     None, None, "dmz"),
    ("device_mgmt", "device", "standalone", "dev", "mgmt", "10.255.0.4:50300",
     None, None, "dev"),
]

INTERFACE_SPECS = [
    ("evpn_leaf_1", "Loopback0", "prod", "evpn_blue", "prod_blue"),
    ("evpn_leaf_2", "Loopback0", "prod", "evpn_orange", "prod_orange"),
    ("evpn_leaf_1", "Vlan100", "dmz", "evpn_guest", "dmz_guest"),
    ("evpn_leaf_2", "Vlan200", "dev", "evpn_sandbox", "dev_sandbox"),
    ("aci_leaf", "Vlan100", "prod", "aci_prod", "aci_prod"),
    ("classic_router", "Loopback0", "dmz", "classic_dmz", "classic_dmz"),
    ("standalone", "Loopback0", "dev", "device_mgmt", "device_mgmt"),
]


class Demo:
    def __init__(self, netbox):
        self.nb = netbox
        self.next_dry_run_id = -1

    def ensure(self, endpoint, identity, desired, label, query=None, create_defaults=None):
        objects = self.nb.all(endpoint, **(query if query is not None else identity))
        matches = [
            obj for obj in objects
            if all(_norm(obj.get(key)) == _norm(value) for key, value in identity.items())
        ]
        if len(matches) > 1:
            raise SystemExit(f"More than one object at {endpoint} matches {identity}")

        payload = {**identity, **desired, **(create_defaults or {})}
        if not matches:
            obj = self.nb.create(endpoint, payload, label)
            if obj is not None:
                return obj
            obj = {**payload, "id": self.next_dry_run_id}
            self.next_dry_run_id -= 1
            return obj

        obj = matches[0]
        diff = {}
        for key, value in desired.items():
            if key == "custom_fields":
                current_fields = obj.get("custom_fields") or {}
                field_diff = {
                    field: field_value
                    for field, field_value in value.items()
                    if _norm(current_fields.get(field)) != _norm(field_value)
                }
                if field_diff:
                    diff[key] = field_diff
            elif _norm(obj.get(key)) != _norm(value):
                diff[key] = value
        if not diff:
            print(f"  ok       {label}")
            return obj

        if MARKER not in (obj.get("description") or ""):
            raise SystemExit(
                f"Refusing to modify existing {label}: it differs from the demo configuration "
                f"and is not marked {MARKER!r}. Resolve the name conflict manually."
            )
        return self.nb.update(endpoint, obj, diff, label)

    def set_custom_field(self, endpoint, obj, name, value, label):
        current_fields = obj.get("custom_fields") or {}
        if _norm(current_fields.get(name)) == _norm(value):
            print(f"  ok       {label}")
            return {**obj, "custom_fields": current_fields}
        if MARKER not in (obj.get("description") or ""):
            raise SystemExit(f"Refusing to modify custom field {name!r} on non-demo object {obj.get('name')!r}.")
        if self.nb.dry_run:
            print(f"  [dry-run] would set {label}")
        else:
            self.nb._req(
                "PATCH",
                f"{endpoint}{obj['id']}/",
                json={"custom_fields": {name: value}},
            )
            print(f"  updated  {label}")
        return {**obj, "custom_fields": {**current_fields, name: value}}


def managed_description(label):
    return f"{MARKER}: {label}"


def find_named(nb, endpoint, name):
    hits = [obj for obj in nb.all(endpoint, name=name) if obj.get("name") == name]
    if len(hits) > 1:
        raise SystemExit(f"More than one object at {endpoint} is named {name!r}")
    return hits[0] if hits else None


def require_zone_vrfs(nb):
    result = {}
    for zone in ZONES:
        vrf = find_named(nb, "ipam/vrfs/", zone["name"])
        if vrf is None:
            raise SystemExit(f"Zone VRF {zone['name']!r} is missing; run vrf_zones_deploy.py first.")
        result[zone["name"]] = vrf
    return result


def create_supporting_inventory(demo):
    site = demo.ensure(
        "dcim/sites/",
        {"slug": SITE["slug"]},
        {"name": SITE["name"], "status": "active"},
        f"site {SITE['name']}",
        query={"slug": SITE["slug"]},
        create_defaults={"description": managed_description("demo site")},
    )
    manufacturer = demo.ensure(
        "dcim/manufacturers/",
        {"slug": MANUFACTURER["slug"]},
        {"name": MANUFACTURER["name"]},
        f"manufacturer {MANUFACTURER['name']}",
        query={"slug": MANUFACTURER["slug"]},
        create_defaults={"description": managed_description("demo manufacturer")},
    )
    role = demo.ensure(
        "dcim/device-roles/",
        {"slug": DEVICE_ROLE["slug"]},
        {"name": DEVICE_ROLE["name"], "color": "607d8b"},
        f"device role {DEVICE_ROLE['name']}",
        query={"slug": DEVICE_ROLE["slug"]},
        create_defaults={"description": managed_description("demo device role")},
    )
    device_type = demo.ensure(
        "dcim/device-types/",
        {"slug": DEVICE_TYPE["slug"]},
        {"model": DEVICE_TYPE["model"], "manufacturer": manufacturer["id"]},
        f"device type {DEVICE_TYPE['model']}",
        query={"slug": DEVICE_TYPE["slug"]},
        create_defaults={"description": managed_description("demo device type")},
    )

    devices = {}
    for key, name in DEVICE_SPECS.items():
        devices[key] = demo.ensure(
            "dcim/devices/",
            {"name": name},
            {
                "device_type": device_type["id"],
                "role": role["id"],
                "site": site["id"],
                "status": "active",
            },
            f"device {name}",
            query={"name": name},
            create_defaults={"description": managed_description(f"demo device {key}")},
        )
    return site, devices


def create_routing_references(demo, zone_vrfs, rir):
    asn = demo.ensure(
        "ipam/asns/",
        {"asn": ASN},
        {"rir": rir["id"]},
        f"ASN {ASN}",
        query={"asn": ASN},
        create_defaults={"description": managed_description("demo ASN")},
    )

    route_targets = {}
    for key, name in RT_NAMES.items():
        route_targets[key] = demo.ensure(
            "ipam/route-targets/",
            {"name": name},
            {},
            f"route target {name}",
            query={"name": name},
            create_defaults={"description": managed_description(f"demo route target {key}")},
        )

    underlay = demo.ensure(
        "ipam/vrfs/",
        {"name": UNDERLAY_VRF},
        {"enforce_unique": True},
        f"VRF {UNDERLAY_VRF}",
        query={"name": UNDERLAY_VRF},
        create_defaults={"description": managed_description("demo underlay VRF")},
    )
    underlay = demo.set_custom_field(
        "ipam/vrfs/", underlay, "exempt_global_unique", False,
        f"VRF {UNDERLAY_VRF}.legacy_exempt_global_unique",
    )

    prefixes = {}
    for zone in ("prod", "dmz", "dev"):
        prefixes[zone] = demo.ensure(
            "ipam/prefixes/",
            {"prefix": PREFIXES[zone], "vrf": zone_vrfs[zone]["id"]},
            {"status": "active", "description": managed_description(f"{zone} demo prefix")},
            f"prefix {PREFIXES[zone]} in {zone}",
            query={"prefix": PREFIXES[zone]},
        )

    prefixes["underlay"] = demo.ensure(
        "ipam/prefixes/",
        {"prefix": PREFIXES["underlay"], "vrf": underlay["id"]},
        {"status": "active", "description": managed_description("underlay demo prefix")},
        f"prefix {PREFIXES['underlay']} in {UNDERLAY_VRF}",
        query={"prefix": PREFIXES["underlay"]},
    )
    return asn, route_targets, underlay, prefixes


def create_demo_rir(demo):
    return demo.ensure(
        "ipam/rirs/",
        {"slug": RIR["slug"]},
        {"name": RIR["name"], "is_private": RIR["is_private"]},
        f"RIR {RIR['name']}",
        query={"slug": RIR["slug"]},
        create_defaults={"description": managed_description("demo RIR")},
    )


def create_fabrics(demo, site, asn, underlay, tep_pool):
    fabrics = {}
    for key, spec in FABRIC_SPECS.items():
        desired = {
            "fabric_type": spec["fabric_type"],
            "status": "active",
            "sites": [site["id"]],
            "asn": asn["id"],
            "infra_vrf": underlay["id"],
            "tep_pool": tep_pool["id"],
            "description": managed_description(f"{key} demo fabric"),
        }
        if "controller_url" in spec:
            desired["controller_url"] = spec["controller_url"]
        fabrics[key] = demo.ensure(
            "plugins/custom-objects/fabric/",
            {"name": spec["name"]},
            desired,
            f"Fabric {spec['name']}",
            query={"name": spec["name"]},
        )
    return fabrics


def create_vrf_instances(demo, zone_vrfs, fabrics, devices, route_targets):
    instances = {}
    for key, scope, scope_key, zone, local_name, rd, l3vni, aci_dn, rt_group in VRF_INSTANCE_SPECS:
        scope_obj = fabrics[scope_key] if scope == "fabric" else devices[scope_key]
        identity = {scope: scope_obj["id"], "local_name": local_name}
        desired = {
            "vrf": zone_vrfs[zone]["id"],
            "status": "active",
            "import_targets": [route_targets[f"{rt_group}_import"]["id"]],
            "export_targets": [route_targets[f"{rt_group}_export"]["id"]],
            "description": managed_description(f"{key} VRF instance"),
        }
        if rd:
            desired["rd"] = rd
        if l3vni is not None:
            desired["l3vni"] = l3vni
        if aci_dn:
            desired["aci_dn"] = aci_dn
        instances[key] = demo.ensure(
            "plugins/custom-objects/vrf-instance/",
            identity,
            desired,
            f"VRF Instance {local_name}",
            query={"local_name": local_name},
        )
    return instances


def create_interfaces(demo, devices, instances, zone_vrfs):
    interfaces = {}
    addresses = {}
    for device_key, name, zone, instance_key, address_key in INTERFACE_SPECS:
        device = devices[device_key]
        instance = instances[instance_key]
        identity = {"name": name, "device": device["id"]}
        desired = {
            "type": "virtual",
            "enabled": True,
            "vrf": zone_vrfs[zone]["id"],
            "custom_fields": {"vrf_instance": instance["id"]},
            "description": managed_description(f"{device_key} {name} demo interface"),
        }
        iface = demo.ensure(
            "dcim/interfaces/",
            identity,
            desired,
            f"interface {device['name']} {name}",
            query={"name": name},
        )
        interfaces[address_key] = iface
        addresses[address_key] = IP_ADDRESSES[address_key]
    return interfaces, addresses


def create_ip_addresses(demo, interfaces, addresses, zone_vrfs, underlay):
    for key, address in addresses.items():
        interface = interfaces[key]
        zone = {
            "prod_blue": "prod",
            "prod_orange": "prod",
            "dmz_guest": "dmz",
            "dev_sandbox": "dev",
            "aci_prod": "prod",
            "classic_dmz": "dmz",
            "device_mgmt": "dev",
        }[key]
        demo.ensure(
            "ipam/ip-addresses/",
            {"address": address, "vrf": zone_vrfs[zone]["id"]},
            {
                "status": "active",
                "assigned_object_type": "dcim.interface",
                "assigned_object_id": interface["id"],
                "description": managed_description(f"{key} demo address"),
            },
            f"IP address {address} in {zone}",
            query={"address": address},
        )


def main():
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    parser.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="create or update demo fixtures")
    mode.add_argument("--dry-run", action="store_true", help="show planned changes (default)")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification")
    args = parser.parse_args()
    if not args.url or not args.token:
        parser.error("NetBox URL and token are required (--url/--token or NETBOX_URL/NETBOX_TOKEN)")

    if args.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    nb = NetBox(args.url, args.token, dry_run=not args.apply, verify=not args.insecure)
    status = nb._req("GET", "status/")
    print(f"NetBox {status.get('netbox-version')} at {args.url}{'  (DRY RUN)' if nb.dry_run else ''}")
    plugins = status.get("plugins") or {}
    if not any("custom" in key.lower() and "object" in key.lower() for key in plugins):
        sys.exit("Custom Objects plugin not found in /api/status/; deploy the model first.")

    zone_vrfs = require_zone_vrfs(nb)
    demo = Demo(nb)
    rir = create_demo_rir(demo)
    site, devices = create_supporting_inventory(demo)
    asn, route_targets, underlay, prefixes = create_routing_references(demo, zone_vrfs, rir)
    fabrics = create_fabrics(demo, site, asn, underlay, prefixes["underlay"])

    for device_key, fabric_key in (
        ("evpn_leaf_1", "evpn"),
        ("evpn_leaf_2", "evpn"),
        ("aci_leaf", "aci"),
        ("classic_router", "classic"),
    ):
        devices[device_key] = demo.set_custom_field(
            "dcim/devices/", devices[device_key], "fabric", fabrics[fabric_key]["id"],
            f"device {devices[device_key]['name']}.fabric",
        )

    instances = create_vrf_instances(demo, zone_vrfs, fabrics, devices, route_targets)
    interfaces, addresses = create_interfaces(demo, devices, instances, zone_vrfs)
    create_ip_addresses(demo, interfaces, addresses, zone_vrfs, underlay)

    print("\nDemo data is ready.")
    print("Every demo interface explicitly selects its local VRF Instance.")
    print("The EVPN fabric's two prod instances demonstrate choosing between local VRFs.")
    print("All demo prefixes and host IPs are globally unique across VRFs.")


if __name__ == "__main__":
    main()
