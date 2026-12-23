#!/usr/bin/env python3
"""Check that the prefix validators GlobalUniquePrefix and NoCrossZoneOverlap are active.

Also checks NoCrossZoneOverlap's container rules: containers never clash with
non-container prefixes or with Global containers, but containers in two
different zone VRFs may not overlap each other.

Creates short-lived test prefixes in the prod and dmz zone VRFs and in Global,
checks that each one is accepted or rejected as expected, then deletes every
prefix it created. Test prefixes are marked VRF-ZONE-VALIDATOR-TEST.

The test range (default 198.19.254.0/23, part of the RFC 2544 benchmarking
block) must not overlap any existing prefix in any VRF, except Global
containers, and no Global container may exactly match a test prefix; the
script checks this first and stops if either is true.

Dry-run by default (shows the plan and runs the pre-checks); pass --apply to
run the tests. Exit status is 0 when every test passes and 1 otherwise.
The token needs add, change and delete permission on IPAM prefixes.
"""

import argparse
import ipaddress
import os
import sys

import urllib3

from vrf_env import load_env
from vrf_zones_deploy import NetBox


MARKER = "VRF-ZONE-VALIDATOR-TEST"
DEFAULT_RANGE = "198.19.254.0/23"
ENDPOINT = "ipam/prefixes/"

UNIQUE_MSG = "already exists in VRF"  # GlobalUniquePrefix
OVERLAP_MSG = "overlaps"              # NoCrossZoneOverlap


class Tester:
    def __init__(self, nb, vrfs):
        self.nb = nb
        self.vrfs = vrfs  # zone name -> id; "global" -> None
        self.created = []
        self.results = []

    def _post(self, prefix, zone, status="active"):
        payload = {
            "prefix": str(prefix),
            "vrf": self.vrfs[zone],
            "status": status,
            "description": f"{MARKER} temporary test prefix",
        }
        r = self.nb.s.post(self.nb.base + ENDPOINT, json=payload, timeout=60)
        if r.status_code == 201:
            self.created.append(r.json()["id"])
        return r

    def _patch(self, obj_id, **fields):
        return self.nb.s.patch(f"{self.nb.base}{ENDPOINT}{obj_id}/", json=fields, timeout=60)

    def _record(self, name, response, expect_allowed, expect_text=None):
        body = response.text.strip()
        if expect_allowed:
            ok = response.status_code in (200, 201)
            detail = "accepted" if ok else f"rejected ({response.status_code}): {body}"
        elif response.status_code != 400:
            ok = False
            detail = (
                f"accepted, but should have been rejected (HTTP {response.status_code})"
                if response.ok else f"unexpected HTTP {response.status_code}: {body}"
            )
        else:
            ok = expect_text is None or expect_text in body
            detail = f"rejected: {body}"
            if not ok:
                detail += f"\n           expected the message to contain {expect_text!r}"
        self.results.append(ok)
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")

    def setup(self, parent):
        r = self._post(parent, "prod")
        if r.status_code != 201:
            raise SystemExit(f"Could not create the base test prefix {parent} in prod "
                             f"({r.status_code}): {r.text}")
        print(f"  created  base prefix {parent} in prod (id {r.json()['id']})")

    def run(self, parent, nested, supernet, disjoint):
        print("\nGlobalUniquePrefix (exact duplicates):")
        self._record(f"{parent} in dmz is rejected",
                     self._post(parent, "dmz"), False, UNIQUE_MSG)
        self._record(f"{parent} in Global is rejected",
                     self._post(parent, "global"), False, UNIQUE_MSG)
        # NetBox's own per-VRF uniqueness may reject this first; any 400 counts.
        self._record(f"{parent} again in prod is rejected",
                     self._post(parent, "prod"), False)

        print("\nNoCrossZoneOverlap (overlaps across VRFs):")
        self._record(f"{nested} (inside prod's {parent}) in dmz is rejected",
                     self._post(nested, "dmz"), False, OVERLAP_MSG)
        self._record(f"{supernet} (contains prod's {parent}) in dmz is rejected",
                     self._post(supernet, "dmz"), False, OVERLAP_MSG)
        self._record(f"{nested} (inside prod's {parent}) in Global is rejected",
                     self._post(nested, "global"), False, OVERLAP_MSG)

        print("\nContainers vs. non-containers:")
        container = self._post(supernet, "global", status="container")
        self._record(f"{supernet} as a container in Global (contains prod's {parent}) is accepted",
                     container, True)

        print("\nAllowed cases:")
        self._record(f"{nested} inside {parent}, both in prod, is accepted",
                     self._post(nested, "prod"), True)
        r = self._post(disjoint, "dmz")
        self._record(f"{disjoint} in dmz (inside only the Global container) is accepted", r, True)

        print("\nValidation on edit:")
        if container.status_code == 201:
            self._record(f"changing the Global container {supernet} to active is rejected",
                         self._patch(container.json()["id"], status="active"), False, OVERLAP_MSG)
        else:
            self.results.append(False)
            print("  FAIL  skipped: the container prefix could not be created")
        if r.status_code == 201:
            # The first half of parent is not an exact match for anything, so only
            # NoCrossZoneOverlap can reject this change.
            half = next(parent.subnets(prefixlen_diff=1))
            resp = self._patch(r.json()["id"], prefix=str(half))
            self._record(f"changing dmz {disjoint} to {half} (inside prod's {parent}) is rejected",
                         resp, False, OVERLAP_MSG)
        else:
            self.results.append(False)
            print("  FAIL  skipped: the disjoint prefix could not be created")

        print("\nContainers vs. containers:")
        zone_c, inner_c = container_nets(disjoint)
        prod_c = self._post(zone_c, "prod", status="container")
        self._record(f"{zone_c} as a container in prod (inside the Global container, "
                     f"overlapping dmz's active {disjoint}) is accepted", prod_c, True)
        self._record(f"{inner_c} as a container in dmz (inside prod's container {zone_c}) is rejected",
                     self._post(inner_c, "dmz", status="container"), False, OVERLAP_MSG)
        self._record(f"{inner_c} as a container in prod (nested in prod's container {zone_c}) is accepted",
                     self._post(inner_c, "prod", status="container"), True)
        if r.status_code == 201 and prod_c.status_code == 201:
            self._record(f"changing dmz {disjoint} to a container (overlaps prod's container "
                         f"{zone_c}) is rejected",
                         self._patch(r.json()["id"], status="container"), False, OVERLAP_MSG)
        else:
            self.results.append(False)
            print("  FAIL  skipped: a prefix it needs could not be created")

    def cleanup(self):
        failed = []
        for obj_id in reversed(self.created):
            r = self.nb.s.delete(f"{self.nb.base}{ENDPOINT}{obj_id}/", timeout=60)
            if r.status_code not in (204, 404):
                failed.append(obj_id)
        print(f"\nCleanup: deleted {len(self.created) - len(failed)} test prefix(es).")
        if failed:
            print(f"  WARNING  could not delete prefix id(s) {failed}; remove them by hand "
                  f"(description contains {MARKER}).")


def overlapping(nb, net):
    """Every existing prefix, in any VRF, that overlaps net."""
    found = {p["id"]: p for p in nb.all(ENDPOINT, within_include=str(net))}
    found.update({p["id"]: p for p in nb.all(ENDPOINT, contains=str(net))})
    return list(found.values())


def container_nets(disjoint):
    """A container inside disjoint and a smaller one inside that."""
    zone_c = next(disjoint.subnets(prefixlen_diff=1))
    return zone_c, next(zone_c.subnets(prefixlen_diff=1))


def is_container(p):
    status = p.get("status")
    return (status.get("value") if isinstance(status, dict) else status) == "container"


def label(p):
    return f"{p['prefix']} in {(p.get('vrf') or {}).get('name', 'Global')} (id {p['id']})"


def main():
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("NETBOX_URL"))
    parser.add_argument("--token", default=os.environ.get("NETBOX_TOKEN"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="create test prefixes and run the tests")
    mode.add_argument("--dry-run", action="store_true", help="show the plan and run pre-checks (default)")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification")
    parser.add_argument("--test-range", default=DEFAULT_RANGE,
                        help=f"unused range for test prefixes, /28 or larger (default {DEFAULT_RANGE})")
    args = parser.parse_args()
    if not args.url or not args.token:
        parser.error("NetBox URL and token are required (--url/--token or NETBOX_URL/NETBOX_TOKEN)")

    try:
        supernet = ipaddress.ip_network(args.test_range)
    except ValueError as exc:
        parser.error(f"--test-range: {exc}")
    if supernet.prefixlen > supernet.max_prefixlen - 4:  # room for every sub-prefix used
        parser.error("--test-range must be large enough to split (IPv4 /28 or larger)")
    parent, disjoint = supernet.subnets(prefixlen_diff=1)
    nested = next(parent.subnets(prefixlen_diff=2))

    if args.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    nb = NetBox(args.url, args.token, dry_run=not args.apply, verify=not args.insecure)
    status = nb._req("GET", "status/")
    print(f"NetBox {status.get('netbox-version')} at {args.url}{'  (DRY RUN)' if nb.dry_run else ''}")

    vrfs = {"global": None}
    for zone in ("prod", "dmz"):
        hits = nb.all("ipam/vrfs/", name=zone)
        hits = [v for v in hits if v["name"] == zone]
        if len(hits) != 1:
            sys.exit(f"Expected exactly one VRF named {zone!r}, found {len(hits)}; "
                     f"run vrf_zones_deploy.py first.")
        vrfs[zone] = hits[0]["id"]

    tester = Tester(nb, vrfs)
    existing = overlapping(nb, supernet)
    leftovers = [p for p in existing if MARKER in (p.get("description") or "")]
    # Global containers never clash with anything in NoCrossZoneOverlap, so they
    # only get in the way if they exactly match a test prefix (GlobalUniquePrefix).
    # Containers in zone VRFs would clash with the container tests.
    test_nets = {str(n) for n in (supernet, parent, disjoint, nested,
                                  next(parent.subnets(prefixlen_diff=1)),
                                  *container_nets(disjoint))}
    containers = [p for p in existing if p not in leftovers and is_container(p)
                  and not p.get("vrf") and p["prefix"] not in test_nets]
    others = [p for p in existing if p not in leftovers and p not in containers]
    if others:
        print(f"\nThe test range {supernet} overlaps existing prefixes:")
        for p in others:
            if not is_container(p):
                kind = "not a container"
            elif p.get("vrf"):
                kind = "container in a VRF"
            else:
                kind = "Global container, exact match"
            print(f"  {label(p)} [{kind}]")
        sys.exit("Choose an unused range with --test-range.")
    for p in containers:
        print(f"Ignoring Global container {label(p)}; Global containers never cause overlaps.")

    print(f"\nTest range {supernet}: base {parent} in prod, nested {nested}, disjoint {disjoint}.")
    if nb.dry_run:
        if leftovers:
            print(f"Would first delete {len(leftovers)} leftover test prefix(es) from an earlier run.")
        print("Pre-checks passed. Rerun with --apply to create the test prefixes and run the tests.")
        return

    if leftovers:
        print(f"Removing {len(leftovers)} leftover test prefix(es) from an earlier run.")
        tester.created.extend(p["id"] for p in leftovers)
        tester.cleanup()
        tester.created.clear()

    try:
        tester.setup(parent)
        tester.run(parent, nested, supernet, disjoint)
    finally:
        tester.cleanup()

    passed = sum(tester.results)
    total = len(tester.results)
    print(f"\n{passed}/{total} tests passed.")
    if passed != total:
        print("A rejection that was expected but did not happen usually means that validator is "
              "not in CUSTOM_VALIDATORS on the node that served the request, or that node was "
              "not restarted. Rerun vrf_zone_validators_install.sh on every node.")
        sys.exit(1)


if __name__ == "__main__":
    main()
