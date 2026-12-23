#!/usr/bin/env python3
"""
Deploy the "VRF = security zone" model into NetBox, ready for VXLAN/EVPN and ACI.

Creates or updates (idempotent, safe to re-run):
  1. Choice sets               - zone trust level, fabric type, lifecycle status
  2. Custom fields on ipam.VRF - zone_trust_level, firewall_zone_name, legacy exempt_global_unique
  3. Zone VRFs                 - from ZONES below, enforce_unique=True
  4. Custom Object "Fabric"    - an ACI fabric, VXLAN/EVPN fabric or classic L3 domain
  5. Custom field dcim.Device.fabric -> Fabric
  6. Custom Object "VRF Instance" - a VRF defined on one device OR one fabric, mapped
                                    to a zone VRF, with unique and check constraints
  7. Custom field dcim.Interface.vrf_instance -> VRF Instance (the exact local VRF)

Requires: NetBox 4.5.2+ with netboxlabs-netbox-custom-objects 1.0.x, Python 3.9+, requests.

Usage:
  # set NETBOX_URL and NETBOX_TOKEN in .env (v1 token, or v2 "nbt_<key>.<secret>")
  ./vrf_zones_deploy.py --dry-run
  ./vrf_zones_deploy.py
"""

import argparse
import os
import sys

import requests
import urllib3

from vrf_env import load_env

# --------------------------------------------------------------------------
# Edit these to match your environment
# --------------------------------------------------------------------------

ZONES = [
    # name, description, trust level (value from TRUST_LEVELS), firewall zone name
    {"name": "prod", "description": "Production security zone", "trust": "high", "fw_zone": "PROD"},
    {"name": "dmz", "description": "DMZ security zone", "trust": "low", "fw_zone": "DMZ"},
    {"name": "dev", "description": "Development security zone", "trust": "medium", "fw_zone": "DEV"},
]

TRUST_LEVELS = [["high", "High"], ["medium", "Medium"], ["low", "Low"], ["untrusted", "Untrusted"]]
FABRIC_TYPES = [["aci", "Cisco ACI"], ["vxlan_evpn", "VXLAN EVPN"], ["classic", "Classic L3"]]
LIFECYCLE = [["planned", "Planned"], ["active", "Active"], ["decommissioning", "Decommissioning"]]

# Set True if a device/fabric may carry at most one local VRF per zone.
# Leave False if, e.g., "red" and "orange" on one box can both map to "prod".
UNIQUE_SCOPE_ZONE = False

# --------------------------------------------------------------------------

CO_API = "plugins/custom-objects"
CO_APP = "netbox_custom_objects"


class NetBox:
    def __init__(self, url, token, dry_run=False, verify=True, replace_immutable=False):
        self.base = url.rstrip("/") + "/api/"
        self.dry_run = dry_run
        self.replace_immutable = replace_immutable
        self.s = requests.Session()
        self.s.verify = verify
        scheme = "Bearer" if token.startswith("nbt_") else "Token"
        self.s.headers.update(
            {
                "Authorization": f"{scheme} {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def _req(self, method, path, **kw):
        url = path if path.startswith("http") else self.base + path.lstrip("/")
        r = self.s.request(method, url, timeout=60, **kw)
        if not r.ok:
            raise SystemExit(f"\n{method} {url} failed ({r.status_code}):\n{r.text}")
        return r.json() if r.content else None

    def all(self, path, **params):
        params.setdefault("limit", 1000)
        data = self._req("GET", path, params=params)
        results = list(data["results"])
        while data.get("next"):
            data = self._req("GET", data["next"])
            results.extend(data["results"])
        return results

    def find(self, path, match, **params):
        """Return the one object whose attributes match `match` exactly (checked client-side)."""
        hits = [o for o in self.all(path, **params) if all(o.get(k) == v for k, v in match.items())]
        if len(hits) > 1:
            raise SystemExit(f"More than one object at {path} matches {match}")
        return hits[0] if hits else None

    def create(self, path, payload, label):
        if self.dry_run:
            print(f"  [dry-run] would create {label}")
            return None
        obj = self._req("POST", path, json=payload)
        print(f"  created  {label} (id {obj['id']})")
        return obj

    def update(self, path, obj, desired, label):
        """PATCH only the keys in `desired` that differ from `obj`."""
        diff = {k: v for k, v in desired.items() if _norm(obj.get(k)) != _norm(v)}
        if not diff:
            print(f"  ok       {label}")
            return obj
        if self.dry_run:
            print(f"  [dry-run] would update {label}: {sorted(diff)}")
            return obj
        obj = self._req("PATCH", f"{path}{obj['id']}/", json=diff)
        print(f"  updated  {label}: {sorted(diff)}")
        return obj

    def replace(self, path, obj, payload, label):
        if self.dry_run:
            print(f"  [dry-run] would replace {label}; existing field values may be lost")
            return {**obj, "id": f"replacement-{obj['id']}"}
        print(f"  WARNING  replacing {label}; existing field values may be lost")
        self._req("DELETE", f"{path}{obj['id']}/")
        return self.create(path, payload, label)

    def ensure(
        self, path, match, desired, label, create_only=None, replace_on_immutable=False, **params
    ):
        obj = self.find(path, match, **params)
        if obj is None:
            return self.create(path, {**match, **desired, **(create_only or {})}, label)
        immutable = create_only or {}
        unreported = [key for key in immutable if key not in obj]
        if unreported:
            print(f"  WARNING  cannot verify immutable attributes for {label}: API omitted "
                  f"{', '.join(unreported)}")
        immutable_diff = _immutable_diff(obj, immutable)
        if immutable_diff:
            details = ", ".join(
                f"{key}: current={current!r}, desired={expected!r}"
                for key, (current, expected) in immutable_diff.items()
            )
            if replace_on_immutable and self.replace_immutable:
                return self.replace(path, obj, {**match, **desired, **immutable}, label)
            instruction = (
                "Use --replace-immutable to delete and recreate this field."
                if replace_on_immutable
                else "Resolve this schema mismatch manually; this object cannot be replaced safely."
            )
            raise SystemExit(
                f"\nCannot safely reconcile immutable attributes for {label}: {details}. "
                f"{instruction}"
            )
        return self.update(path, obj, desired, label)


def _norm(v):
    """Normalise API read values for comparison with write values."""
    if isinstance(v, dict):
        if "value" in v and "label" in v:  # choice field
            return v["value"]
        if "id" in v:  # nested object
            return v["id"]
    if isinstance(v, list):
        return [_norm(i) for i in v]
    return v


def _immutable_diff(current, desired):
    return {
        key: (current[key], value)
        for key, value in desired.items()
        if key in current and _norm(current[key]) != _norm(value)
    }


# --------------------------------------------------------------------------
# Core NetBox objects
# --------------------------------------------------------------------------


def deploy_choice_sets(nb):
    print("\nChoice sets")
    ids = {}
    for name, desc, choices in [
        ("vrf_zone_trust_level", "Security zone trust level", TRUST_LEVELS),
        ("fabric_type", "Fabric type", FABRIC_TYPES),
        ("lifecycle_status", "Lifecycle status for fabrics and VRF instances", LIFECYCLE),
    ]:
        obj = nb.ensure(
            "extras/custom-field-choice-sets/",
            {"name": name},
            {"description": desc, "extra_choices": choices},
            f"choice set {name}",
            name=name,
        )
        ids[name] = obj["id"] if obj else None
    return ids


def ensure_custom_field(nb, name, object_types, attrs):
    if nb.dry_run and any(attrs.get(k, 0) is None for k in ("choice_set", "related_object_type")):
        print(f"  [dry-run] would ensure custom field {name} (depends on objects not created yet)")
        return
    create_only = {"type": attrs.pop("type")}
    if "related_object_type" in attrs:  # can't be changed after creation
        create_only["related_object_type"] = attrs.pop("related_object_type")
    nb.ensure(
        "extras/custom-fields/",
        {"name": name},
        {**attrs, "object_types": object_types},
        f"custom field {name}",
        create_only=create_only,
        replace_on_immutable=True,
        name=name,
    )


def deploy_vrf_custom_fields(nb, choice_ids):
    print("\nCustom fields on ipam.vrf")
    grp = "Security zone"
    ensure_custom_field(nb, "zone_trust_level", ["ipam.vrf"], {
        "label": "Zone trust level", "type": "select",
        "choice_set": choice_ids["vrf_zone_trust_level"], "group_name": grp})
    ensure_custom_field(nb, "firewall_zone_name", ["ipam.vrf"], {
        "label": "Firewall zone name", "type": "text", "group_name": grp,
        "description": "Zone name on the firewalls for this VRF"})
    ensure_custom_field(nb, "exempt_global_unique", ["ipam.vrf"], {
        "label": "Legacy uniqueness exemption (ignored)", "type": "boolean", "default": False,
        "group_name": grp,
        "description": "Retained for compatibility only. Prefix and IP uniqueness validators check all VRFs regardless of this value."})


def deploy_zones(nb):
    print("\nZone VRFs")
    for z in ZONES:
        desired = {
            "enforce_unique": True,
            "description": z["description"],
            "custom_fields": {"zone_trust_level": z["trust"], "firewall_zone_name": z["fw_zone"]},
        }
        obj = nb.find("ipam/vrfs/", {"name": z["name"]}, name=z["name"])
        if obj is None:
            nb.create("ipam/vrfs/", {"name": z["name"], **desired}, f"VRF {z['name']}")
            continue
        # Compare custom fields key-by-key so unrelated custom fields are left alone
        cf = obj.get("custom_fields") or {}
        cf_diff = {k: v for k, v in desired["custom_fields"].items() if _norm(cf.get(k)) != v}
        top = {k: v for k, v in desired.items() if k != "custom_fields"}
        if cf_diff:
            top["custom_fields"] = cf_diff
            obj = {**obj, "custom_fields": None}  # force inclusion in the diff
        nb.update("ipam/vrfs/", obj, top, f"VRF {z['name']}")


# --------------------------------------------------------------------------
# Custom Object Types
# --------------------------------------------------------------------------


def obj_field(app_label, model, on_delete=None, multi=False):
    """Create-only attributes for an object / multi-object field."""
    attrs = {"type": "multiobject" if multi else "object", "app_label": app_label, "model": model}
    if on_delete and not multi:
        attrs["on_delete_behavior"] = on_delete
    return attrs


def ensure_cot(nb, slug, name, meta, field_specs, constraint_specs):
    """
    Ensure a Custom Object Type, its fields and its constraints.

    field_specs:      [(field_name, create_only_attrs, updatable_attrs)]
    constraint_specs: [{"name", "type", "fields": [names], "condition"/"rule": [(field, lookup, value)],
                        "error_message" (check constraints only)}]
    """
    print(f"\nCustom Object Type '{slug}'")
    cot = nb.ensure(f"{CO_API}/custom-object-types/", {"slug": slug}, meta,
                    f"type {slug}", create_only={"name": name})
    if cot is None:
        print("  [dry-run] fields and constraints will be created with the type")
        return None

    fields_path = f"{CO_API}/custom-object-type-fields/"
    existing = {f["name"]: f for f in nb.all(fields_path, custom_object_type_id=cot["id"])
                if _norm(f.get("custom_object_type")) == cot["id"]}
    field_ids = {}
    for fname, create_attrs, update_attrs in field_specs:
        label = f"field {slug}.{fname}"
        if any(v is None for v in create_attrs.values()):
            print(f"  [dry-run] would create {label} (depends on objects not created yet)")
            field_ids[fname] = None
            continue
        if fname in existing:
            f = existing[fname]
            unreported = [key for key in create_attrs if key not in f]
            if unreported:
                print(f"  WARNING  cannot verify immutable attributes for {label}: API omitted "
                      f"{', '.join(unreported)}")
            immutable_diff = _immutable_diff(f, create_attrs)
            if immutable_diff:
                details = ", ".join(
                    f"{key}: current={current!r}, desired={expected!r}"
                    for key, (current, expected) in immutable_diff.items()
                )
                if not nb.replace_immutable:
                    raise SystemExit(
                        f"\nCannot safely reconcile immutable attributes for {label}: {details}. "
                        "Use --replace-immutable to delete and recreate this field."
                    )
                replacement = nb.replace(
                    fields_path, f,
                    {"custom_object_type": cot["id"], "name": fname, **create_attrs, **update_attrs},
                    label,
                )
                field_ids[fname] = replacement["id"] if replacement else None
            else:
                nb.update(fields_path, f, update_attrs, label)
                field_ids[fname] = f["id"]
        else:
            obj = nb.create(fields_path,
                            {"custom_object_type": cot["id"], "name": fname, **create_attrs, **update_attrs},
                            label)
            field_ids[fname] = obj["id"] if obj else None

    cons_path = f"{CO_API}/custom-object-type-constraints/"
    existing_cons = {
        c["name"]: c for c in nb.all(cons_path, custom_object_type_id=cot["id"])
        if _norm(c.get("custom_object_type")) == cot["id"]
    }
    for spec in constraint_specs:
        cname = spec["name"]
        referenced = list(spec.get("fields", [])) + [p[0] for k in ("condition", "rule")
                                                     for p in spec.get(k, [])]
        if any(field_ids.get(r) is None for r in referenced):
            print(f"  [dry-run] would create constraint {cname}")
            continue
        payload = {"custom_object_type": cot["id"], "name": cname, "type": spec["type"]}
        if spec["type"] == "check" and spec.get("error_message"):
            payload["error_message"] = spec["error_message"]
        if spec.get("fields"):
            payload["fields"] = [field_ids[f] for f in spec["fields"]]
        for key in ("condition", "rule"):
            if spec.get(key):
                payload[key] = [{"field": field_ids[f], "lookup": lk, "value": v} for f, lk, v in spec[key]]
        label = f"constraint {cname}"
        if cname in existing_cons:
            nb.update(cons_path, existing_cons[cname], payload, label)
        else:
            nb.create(cons_path, payload, label)
    return cot


def deploy_fabric(nb, choice_ids):
    fields = [
        ("name", {"type": "text"},
         {"label": "Name", "required": True, "unique": True, "primary": True, "weight": 10}),
        ("fabric_type", {"type": "select", "choice_set": choice_ids["fabric_type"]},
         {"label": "Fabric type", "required": True, "weight": 20}),
        ("status", {"type": "select", "choice_set": choice_ids["lifecycle_status"]},
         {"label": "Status", "required": False, "default": "active", "weight": 30}),
        ("sites", obj_field("dcim", "site", multi=True),
         {"label": "Sites", "required": False, "weight": 40}),
        ("asn", obj_field("ipam", "asn", "set_null"),
         {"label": "Fabric BGP ASN", "required": False, "weight": 50,
          "description": "EVPN fabric ASN / ACI MP-BGP ASN"}),
        ("infra_vrf", obj_field("ipam", "vrf", "set_null"),
         {"label": "Infra / underlay VRF", "required": False, "weight": 60,
          "description": "ACI overlay-1 or EVPN underlay VRF; prefix and IP uniqueness applies globally"}),
        ("tep_pool", obj_field("ipam", "prefix", "set_null"),
         {"label": "TEP pool", "required": False, "weight": 70}),
        ("controller_url", {"type": "url"},
         {"label": "Controller URL", "required": False, "weight": 80,
          "description": "APIC / NDFC / ND URL"}),
        ("description", {"type": "text"},
         {"label": "Description", "required": False, "weight": 90}),
    ]
    return ensure_cot(
        nb, "fabric", "fabric",
        {"verbose_name": "Fabric", "verbose_name_plural": "Fabrics", "group_name": "Fabrics",
         "description": "ACI fabric, VXLAN EVPN fabric or classic L3 domain",
         "display_expression": "{{ name }}"},
        fields, [],
    )


def deploy_device_fabric_field(nb, fabric_cot):
    print("\nCustom field on dcim.device")
    ensure_custom_field(nb, "fabric", ["dcim.device"], {
        "label": "Fabric", "type": "object", "group_name": "Fabric",
        "related_object_type": fabric_cot["object_type_name"] if fabric_cot else None,
        "description": "Fabric this device is a member of"})


def deploy_vrf_instance(nb, choice_ids, fabric_cot):
    fabric_ref = obj_field(CO_APP, "fabric", "cascade")  # plugin accepts the COT slug as model
    if fabric_cot is None:
        fabric_ref["model"] = None  # dry run: fabric type doesn't exist yet
    fields = [
        ("device", obj_field("dcim", "device", "cascade"),
         {"label": "Device", "required": False, "weight": 10,
          "description": "Set for a VRF configured on one device (leave Fabric empty)"}),
        ("fabric", fabric_ref,
         {"label": "Fabric", "required": False, "weight": 15,
          "description": "Set for a fabric-wide VRF, e.g. ACI tenant:ctx or EVPN VRF (leave Device empty)"}),
        ("vrf", obj_field("ipam", "vrf", "protect"),
         {"label": "Zone VRF", "required": True, "weight": 20,
          "description": "NetBox VRF (security zone) this VRF belongs to"}),
        ("local_name", {"type": "text"},
         {"label": "Local VRF name", "required": True, "weight": 30,
          "description": "Name on the device/controller, e.g. red or tenant:ctx"}),
        ("aci_dn", {"type": "text"},
         {"label": "ACI DN", "required": False, "weight": 35,
          "validation_regex": r"^uni/tn-[^/]+/ctx-[^/]+$",
          "description": "e.g. uni/tn-Prod/ctx-Red"}),
        ("rd", {"type": "text"},
         {"label": "Route distinguisher", "required": False, "weight": 40,
          "validation_regex": r"^(auto|[0-9.]+:[0-9]+)$",
          "description": "Per-device RD, e.g. 10.0.0.1:3, or auto"}),
        ("l3vni", {"type": "integer"},
         {"label": "L3VNI", "required": False, "weight": 50,
          "validation_minimum": 1, "validation_maximum": 16777215}),
        ("import_targets", obj_field("ipam", "routetarget", multi=True),
         {"label": "Import RTs", "required": False, "weight": 60,
          "description": "Per-fabric RTs; leave empty to use the zone VRF's RTs"}),
        ("export_targets", obj_field("ipam", "routetarget", multi=True),
         {"label": "Export RTs", "required": False, "weight": 61}),
        ("status", {"type": "select", "choice_set": choice_ids["lifecycle_status"]},
         {"label": "Status", "required": False, "default": "active", "weight": 70}),
        ("description", {"type": "text"},
         {"label": "Description", "required": False, "weight": 80}),
    ]
    constraints = [
        {"name": "vrf_instance_device_local_name_unique", "type": "unique",
         "fields": ["device", "local_name"],
         "error_message": "This device already has a VRF with that local name."},
        {"name": "vrf_instance_fabric_local_name_unique", "type": "unique",
         "fields": ["fabric", "local_name"],
         "error_message": "This fabric already has a VRF with that local name."},
        {"name": "vrf_instance_scope_required", "type": "check",
         "condition": [("device", "isnull", True)], "rule": [("fabric", "isnull", False)],
         "error_message": "Set either Device or Fabric."},
        {"name": "vrf_instance_scope_exclusive", "type": "check",
         "condition": [("device", "isnull", False)], "rule": [("fabric", "isnull", True)],
         "error_message": "Set Device or Fabric, not both."},
    ]
    if UNIQUE_SCOPE_ZONE:
        constraints += [
            {"name": "vrf_instance_device_vrf_unique", "type": "unique", "fields": ["device", "vrf"],
             "error_message": "This device already has a VRF mapped to that zone."},
            {"name": "vrf_instance_fabric_vrf_unique", "type": "unique", "fields": ["fabric", "vrf"],
             "error_message": "This fabric already has a VRF mapped to that zone."},
        ]
    return ensure_cot(
        nb, "vrf-instance", "vrf_instance",
        {"verbose_name": "VRF Instance", "verbose_name_plural": "VRF Instances", "group_name": "IPAM",
         "description": "A VRF on a device or fabric, mapped to a NetBox zone VRF",
         "display_expression": "{{ device or fabric }}:{{ local_name }}"},
        fields, constraints,
    )


def deploy_interface_vrf_instance_field(nb, vrf_instance_cot):
    print("\nCustom field on dcim.interface")
    ensure_custom_field(nb, "vrf_instance", ["dcim.interface"], {
        "label": "VRF Instance", "type": "object", "group_name": "Routing",
        "related_object_type": vrf_instance_cot["object_type_name"] if vrf_instance_cot else None,
        "description": "Exact local VRF on the device/fabric. Its zone must equal this interface's VRF. "
                       "Required when the zone maps to more than one local VRF here."})


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    p.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    p.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification")
    p.add_argument(
        "--replace-immutable",
        action="store_true",
        help="delete and recreate mismatched immutable fields (may lose their stored values)",
    )
    a = p.parse_args()
    if not a.url or not a.token:
        p.error("NetBox URL and token are required (--url/--token or NETBOX_URL/NETBOX_TOKEN)")

    if a.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    if a.replace_immutable:
        print("WARNING: --replace-immutable may delete existing field values.")

    nb = NetBox(
        a.url, a.token, dry_run=a.dry_run, verify=not a.insecure,
        replace_immutable=a.replace_immutable,
    )
    status = nb._req("GET", "status/")
    print(f"NetBox {status.get('netbox-version')} at {a.url}{'  (DRY RUN)' if a.dry_run else ''}")
    plugins = status.get("plugins") or {}
    if not any("custom" in k.lower() and "object" in k.lower() for k in plugins):
        sys.exit("Custom Objects plugin not found in /api/status/ plugins - install it first.")

    choice_ids = deploy_choice_sets(nb)
    deploy_vrf_custom_fields(nb, choice_ids)
    deploy_zones(nb)
    fabric_cot = deploy_fabric(nb, choice_ids)
    deploy_device_fabric_field(nb, fabric_cot)
    vrf_instance_cot = deploy_vrf_instance(nb, choice_ids, fabric_cot)
    deploy_interface_vrf_instance_field(nb, vrf_instance_cot)
    print("\nDone. Next: install vrf_zone_validators.py and CUSTOM_VALIDATORS (see README.md).")


if __name__ == "__main__":
    main()
