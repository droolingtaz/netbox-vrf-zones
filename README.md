# VRF security zones for NetBox (ready for VXLAN/EVPN and ACI)

Built against the API of `netboxlabs-netbox-custom-objects` 1.0.1 (NetBox 4.5.2 – 4.7).

## Model

Five objects. Two are new Custom Object types (**VRF Instance**, **Fabric**); the
rest are native NetBox models with a few custom fields added.

```
 dcim.Interface ──── vrf ────► Zone VRF (ipam.VRF)
        │                        ▲
        │ vrf_instance           │ vrf
        ▼                        │
 VRF Instance (custom object) ───┘
        │
        │ exactly one of:
        ├── device ──► dcim.Device
        │               │ fabric (custom field)
        │               ▼
        └── fabric ──► Fabric (custom object)
```

**Objects**

| Object | Type | Holds |
|---|---|---|
| Zone VRF | `ipam.VRF` | One per security zone (`prod`, `dmz`, `dev`). `enforce_unique`, trust level, firewall zone name. |
| VRF Instance | custom object | One real VRF as configured on a device or fabric: `local_name`, `aci_dn`, `rd`, `l3vni`, import/export RTs, status. |
| Fabric | custom object | Name, type (`aci` / `vxlan_evpn` / `classic`), sites, ASN, infra VRF, TEP pool, controller URL. |
| Device | `dcim.Device` | Native, plus a `fabric` custom field. |
| Interface | `dcim.Interface` | Native, plus a `vrf_instance` custom field. |

**Links**

| From | Field | To | Meaning |
|---|---|---|---|
| VRF Instance | `vrf` | Zone VRF | The zone this local VRF belongs to. |
| VRF Instance | `device` | Device | Per-device VRF, e.g. NX-OS core or a per-leaf RD. Set this *or* `fabric`, never both. |
| VRF Instance | `fabric` | Fabric | Fabric-wide VRF, e.g. an ACI tenant:ctx or an EVPN VRF (L3VNI, RTs). |
| Device | `fabric` (custom field) | Fabric | Which fabric the device belongs to. |
| Interface | `vrf` (native) | Zone VRF | Drives IPAM, uniqueness and IP/interface matching. |
| Interface | `vrf_instance` (custom field) | VRF Instance | The exact local VRF to configure on the device. |

## Interfaces: zone vs. local VRF

Every routed interface has its native **VRF** set to the zone. Whether you also need to set the **VRF Instance** custom field depends on how many local VRFs that zone has on the device:

| Device/fabric has, in that zone… | `vrf_instance` | Automation configures |
|---|---|---|
| exactly one local VRF | optional | that VRF Instance's `local_name` |
| several local VRFs (normal on fabrics) | **required**: the validator rejects the save without it | the selected instance's `local_name` |
| none | n/a: the save is rejected | n/a |

If `vrf_instance` is set, the validator also checks that its zone equals the interface VRF and that it belongs to this device or the device's fabric.

`vrf_resolver.py` applies the same rules for your automation, and raises an error instead of guessing:

```bash
./vrf_resolver.py --device leaf01
```
```json
[{"interface": "Vlan21", "zone": "prod", "local_vrf": "orange", "rd": null, "l3vni": 50002, "instance_id": 12}]
```

```python
from vrf_resolver import VRFResolver, VRFResolutionError
r = VRFResolver(NETBOX_URL, TOKEN)
for row in r.device_plan(device_id):
    render(f"interface {row['interface']}\n  vrf member {row['local_vrf']}")
```

Syncs and discovery should write both fields: VRF = the instance's zone, and `vrf_instance` = the instance found by (device or fabric, local_name).

## 1. Run the deploy script (API objects)

```bash
pip install requests
# put your NetBox URL and a token with write on extras, ipam and the
# Custom Objects plugin in .env (next to the scripts)
./vrf_zones_deploy.py --dry-run   # review
./vrf_zones_deploy.py             # apply; safe to re-run
```

For immutable schema differences, the deployer stops by default. To explicitly
delete and recreate mismatched fields, review first with
`./vrf_zones_deploy.py --dry-run --replace-immutable`; replacing a field may
discard values stored in that field. Apply with `--replace-immutable` only after
reviewing the dry run.

Every Python script reads `NETBOX_URL` and `NETBOX_TOKEN` from `.env` beside
the scripts. Variables already exported in your shell override the file, and
`--url` / `--token` override both. For the `curl` examples below, run
`source .env` first. Keep `.env` private (`chmod 600 .env`).

Edit `ZONES`, `TRUST_LEVELS`, `FABRIC_TYPES` and `UNIQUE_SCOPE_ZONE` at the top first.

To remove matching deployment resources, `vrf_zones_remove.py` lists planned
deletions by default. Review them, then pass `--apply` to delete. This removes
all Fabric and VRF Instance records, fields, and constraints (including
user-added ones under those types), plus matching custom fields and choice
sets. Zone VRFs with attached prefixes, IP addresses, or interfaces are kept.
It cannot restore values that the deploy script changed on pre-existing
objects, and it does not remove the separately installed validators or
`CUSTOM_VALIDATORS` configuration (use `vrf_zone_validators_uninstall.sh` for
those).

```bash
python3 vrf_zones_remove.py --dry-run --insecure
python3 vrf_zones_remove.py --apply --insecure
```

| Object | Detail |
|---|---|
| Choice sets | `vrf_zone_trust_level`, `fabric_type`, `lifecycle_status` |
| VRF custom fields | `zone_trust_level`, `firewall_zone_name`, `exempt_global_unique` (legacy, ignored) |
| VRFs | `prod`, `dmz`, `dev` with `enforce_unique = True` |
| Custom Object Type `fabric` | `/api/plugins/custom-objects/fabric/` |
| Device custom field | `fabric` → Fabric |
| Custom Object Type `vrf-instance` | `/api/plugins/custom-objects/vrf-instance/` |
| Unique constraints | (device, local_name), (fabric, local_name); plus (device, vrf) / (fabric, vrf) if `UNIQUE_SCOPE_ZONE` |
| Check constraints | exactly one of device / fabric is set |
| Interface custom field | `vrf_instance` → VRF Instance |

On delete: removing a device or fabric removes its VRF Instances. A zone VRF can't be deleted while any VRF Instance uses it.

Not done by the script:
- Installing the plugin: `pip install`, add it to `PLUGINS`, run `migrate`, restart.
- Object permissions for non-superuser users and tokens, including your sync and Diode tokens. Grant them on the Fabric and VRF Instance object types.
- The data itself: fabrics, device fabric membership, VRF Instances.

## 2. Install the validators (on every NetBox node)

Keep `vrf_zone_validators_install.sh` beside `vrf_zone_validators.py` and run
it as root:

```bash
./vrf_zone_validators_install.sh
```

The installer backs up `configuration.py`, adds or updates a managed block
that enables `ENFORCE_GLOBAL_UNIQUE` and merges the required validators with
any existing `CUSTOM_VALIDATORS`, then installs the module as `root:netbox`
with mode `0640`. It verifies readability and restarts and checks `netbox` and
`netbox-rq`. The default config path is
`/opt/netbox/netbox/netbox/configuration.py`; set `NETBOX_CONFIG_FILE` if yours
is elsewhere. Rerunning the installer updates the managed block in place, so
an existing install picks up any newly required validators. To deploy a
changed `vrf_zone_validators.py`, copy it beside the installer on each node
and rerun the installer; it reinstalls the module and restarts the services.

To uninstall, run `./vrf_zone_validators_uninstall.sh` as root on each node
(`--dry-run` first to preview). It backs up `configuration.py`, removes the
managed block, deletes the module and its bytecode, and restarts and checks
`netbox` and `netbox-rq`. It stops without changing anything if
`configuration.py` still mentions `vrf_zone_validators` outside the block.

If the readability check fails, inspect the full path with
`namei -l /opt/netbox/netbox/vrf_zone_validators.py`; the service also needs
execute permission on each parent directory.

### Prefix validators: `GlobalUniquePrefix` and `NoCrossZoneOverlap`

The installer enables both on `ipam.prefix`. They check different things and
neither replaces the other.

- **`GlobalUniquePrefix`** rejects a prefix only if the exact same network
  already exists, in any VRF or in Global.
- **`NoCrossZoneOverlap`** rejects a prefix if it equals, contains, or sits
  inside a prefix in a *different* VRF. Global counts as its own VRF. Nesting
  inside one VRF is allowed, since that is the normal parent/child layout.
  Prefixes with status **Container** follow their own rules:
  - a container never clashes with a non-container prefix, in either direction;
  - containers in two different non-Global VRFs may not overlap each other,
    so each zone's planning ranges stay separate (nesting containers within
    one VRF is fine);
  - Global containers are a shared planning layer and never clash with
    anything.

| Case | `GlobalUniquePrefix` | `NoCrossZoneOverlap` |
|---|---|---|
| Exact duplicate in another VRF | blocked | blocked |
| Nested prefix in another VRF (e.g. `10.1.5.0/24` in dmz, `10.1.0.0/16` in prod) | allowed | blocked |
| Exact duplicate in the same VRF | blocked | not checked |
| Nested prefix in the same VRF | allowed | allowed |
| Container overlapping a non-container in another VRF (either way round) | allowed | allowed |
| Container overlapping a container in another zone VRF | allowed | blocked |
| Container overlapping a **Global** container | allowed | allowed |
| Nested containers in the same VRF | allowed | allowed |
| Exact duplicate of a container in another VRF | blocked | blocked if both are in zone VRFs |

Together they mean each address belongs to exactly one zone, and a VRF can
still hold no two identical prefixes.

**Container prefixes:** set planning supernets such as `10.0.0.0/8` in Global
to status **Container** so zone prefixes can sit beneath them. A supernet with
any other status (for example Active) in Global or another VRF still blocks
every overlapping zone prefix. Per-zone planning ranges can be containers in
the zone VRF; they may not overlap another zone's containers, but they do not
stop another zone from using that space in non-container prefixes. Keep zone
address space itself in non-container prefixes. Changing a prefix's status,
VRF or network is validated like any other edit, so turning a container
Active, or a prefix into a container, is rejected while it clashes.

To opt out of overlap checking, remove
`vrf_zone_validators.NoCrossZoneOverlap` from `CUSTOM_VALIDATORS["ipam.prefix"]`
*after* the managed block in `configuration.py`; edits inside the block are
overwritten the next time the installer runs.

### Verify the prefix validators

After installing on every node, confirm both prefix validators are active:

```bash
python3 test_vrf_zone_validators.py --insecure          # pre-checks only
python3 test_vrf_zone_validators.py --apply --insecure  # run the tests
```

It creates temporary prefixes marked `VRF-ZONE-VALIDATOR-TEST` in `prod`,
`dmz` and Global inside a test range (default `198.19.254.0/23`, change with
`--test-range`), runs 15 checks, and deletes everything it created:

- exact duplicates are rejected in another VRF, in Global and in the same VRF;
- non-container overlaps across VRFs are rejected, in both directions and
  with Global;
- nesting in one VRF, non-overlapping prefixes, and containers overlapping
  non-containers are accepted;
- containers in different zone VRFs may not overlap, while nested containers
  in one VRF and Global containers are accepted;
- edits are validated: changing a network, turning a container Active, or
  turning a prefix into a container is rejected while it clashes.

Before writing anything it checks that nothing in the test range could skew
the results. Global containers there are ignored (for example a `198.0.0.0/8`
planning container); any other overlapping prefix, a container in a zone VRF,
or a Global container that exactly matches a test prefix stops the run.
Leftovers from an interrupted run are removed first.

A good run ends with `15/15 tests passed.` and exit status 0; any failure
exits 1 and prints NetBox's error for that check. Behind a load balancer each
request may reach a different node, so point `--url` at each node directly.

The legacy `exempt_global_unique` field does not bypass prefix or IP duplicate
validation. Exact prefixes and host IPs are checked across VRFs, and prefixes
may not overlap across VRFs; the separate IP address roles designated
non-unique by NetBox remain exempt.

After deploying the model and installing the validators, the demo data script
creates namespaced sample sites, devices, all three fabric types, device- and
fabric-scoped VRF Instances, prefixes, interfaces, and IP addresses:

```bash
python3 vrf_zone_demo_create.py --dry-run --insecure
python3 vrf_zone_demo_create.py --apply --insecure
```

It uses RFC 5737 documentation prefixes plus a distinct RFC 2544 benchmarking
prefix for the underlay. No demo prefixes or host IPs are duplicated across
VRFs. Demo resources are marked `VRF-ZONE-DEMO`; the script refuses to alter a
conflicting unmarked object. Dry-run is the default.
If an older demo run created duplicate underlay entries, remove that dataset
with `vrf_zone_demo_remove.py --apply` and rerun the creator; validators do not
retroactively revalidate existing records.

Every demo interface explicitly sets its `vrf_instance` custom field, including
interfaces whose VRF could otherwise be resolved through the single-instance
fallback. Re-running the creator updates the marked interfaces to add this
selection.

The script ensures a dedicated private RIR for its demo ASN. Cleanup removes
the marked RIR after deleting the ASN; an existing matching unmarked RIR is
preserved.

Remove the demo records without removing the deployed schema or zone VRFs:

```bash
python3 vrf_zone_demo_remove.py --dry-run --insecure
python3 vrf_zone_demo_remove.py --apply --insecure
```

Cleanup selects only records whose descriptions still contain `VRF-ZONE-DEMO`.
It removes IPs and interfaces before their parent records; NetBox errors are
shown if remaining references prevent a deletion.

Validators run on saves from the UI, REST API, bulk import and bulk edit. Scripts that call `.save()` directly need to call `full_clean()` first.

Validators only run on save, so check existing data for duplicates and
cross-VRF overlaps first. Existing records that violate a rule are left alone
but will fail validation the next time they are edited.

```python
# nbshell
from django.db.models import Count, Q
from ipam.models import Prefix

# Exact duplicates (GlobalUniquePrefix)
Prefix.objects.values("prefix").annotate(n=Count("id")).filter(n__gt=1)

# Cross-VRF overlaps (NoCrossZoneOverlap); each pair printed once
# Containers are exempt, so they are left out on both sides.
live = Prefix.objects.exclude(status="container")
for p in live.select_related("vrf"):
    net = str(p.prefix)
    other = ~Q(vrf=p.vrf) if p.vrf else Q(vrf__isnull=False)
    for c in (live
              .filter(Q(prefix__net_contains_or_equals=net) | Q(prefix__net_contained=net))
              .filter(other).filter(pk__gt=p.pk).select_related("vrf")):
        print(f"{p.prefix} ({p.vrf or 'Global'}) overlaps {c.prefix} ({c.vrf or 'Global'})")

# Containers in different zone VRFs that overlap (Global containers are exempt)
zone_c = Prefix.objects.filter(status="container", vrf__isnull=False)
for p in zone_c.select_related("vrf"):
    net = str(p.prefix)
    for c in (zone_c
              .filter(Q(prefix__net_contains_or_equals=net) | Q(prefix__net_contained=net))
              .exclude(vrf=p.vrf).filter(pk__gt=p.pk).select_related("vrf")):
        print(f"container {p.prefix} ({p.vrf}) overlaps container {c.prefix} ({c.vrf})")
```

## 3. Rules for the EVPN and ACI syncs

- **Anycast gateways** (EVPN distributed anycast GW, ACI BD pervasive GW): create the gateway IP once, in the zone VRF, with `role = anycast`. That role is exempt from the uniqueness checks.
- **ACI infra** (overlay-1, TEP pool, often in-band): one VRF per fabric, e.g. `aci-infra-fab1`. Its prefixes and host IPs must still be globally unique, and its prefixes may not overlap prefixes in any other VRF. Set it as the fabric's `infra_vrf`.
- **EVPN underlay** (loopbacks, NVE source, P2P links): an `underlay` VRF or the global table. It stays unique, may not overlap zone prefixes, and is not one of the security zones.
- **Lookup during ingest**: to find the zone for a local VRF, search by device first, then by the device's fabric:
  - `GET /api/plugins/custom-objects/vrf-instance/?device_id=<id>&local_name=red`
  - `GET /api/plugins/custom-objects/vrf-instance/?fabric_id=<fabric id>&local_name=Prod:Red`

## 4. Examples

```bash
H=(-H "Authorization: Token $NETBOX_TOKEN" -H "Content-Type: application/json")
API="$NETBOX_URL/api/plugins/custom-objects"

# ACI fabric
curl "${H[@]}" -X POST "$API/fabric/" -d '{"name":"aci-dc1","fabric_type":"aci","status":"active"}'

# ACI VRF tenant Prod / ctx Red -> zone prod
curl "${H[@]}" -X POST "$API/vrf-instance/" \
  -d '{"fabric":1,"vrf":4,"local_name":"Prod:Red","aci_dn":"uni/tn-Prod/ctx-Red"}'

# EVPN VRF on fabric evpn-dc2, L3VNI 50001 -> zone dmz
curl "${H[@]}" -X POST "$API/vrf-instance/" \
  -d '{"fabric":2,"vrf":5,"local_name":"blue","l3vni":50001}'

# Standalone NX-OS core: VRF green on device 123 -> zone dev
curl "${H[@]}" -X POST "$API/vrf-instance/" \
  -d '{"device":123,"vrf":6,"local_name":"green","rd":"10.0.0.1:3"}'
```
