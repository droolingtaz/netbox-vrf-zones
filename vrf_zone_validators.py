"""
Custom validators for the "VRF = security zone" model.

Install: copy to /opt/netbox/netbox/vrf_zone_validators.py on every NetBox node
(both HA nodes) and reference the classes from CUSTOM_VALIDATORS in configuration.py.

  GlobalUniquePrefix          no exact-duplicate prefix in any two VRFs (or global)
  GlobalUniqueIPAddress       no duplicate host IP in any two VRFs (VIP/HSRP/anycast roles exempt)
  NoCrossZoneOverlap          no prefix may equal, contain or sit inside a prefix in another VRF
                              (a "container" never clashes with a non-container; containers in
                              two different non-Global VRFs may not overlap each other)
  InterfaceVRFHasInstance     an interface's zone must be carried by its device/fabric, and its
                              vrf_instance (required if the zone is ambiguous) must match
  IPAddressMatchesInterfaceVRF an IP's VRF must equal its interface's VRF
"""

from django.db.models import Q

from extras.validators import CustomValidator
from ipam.choices import PrefixStatusChoices
from ipam.constants import IPADDRESS_ROLES_NONUNIQUE
from ipam.models import IPAddress, Prefix

VRF_INSTANCE_SLUG = "vrf-instance"
DEVICE_FABRIC_CF = "fabric"
INTERFACE_VRF_INSTANCE_CF = "vrf_instance"


def _vrf_label(vrf):
    return vrf.name if vrf else "Global"


class GlobalUniquePrefix(CustomValidator):
    def validate(self, instance, request):
        dupe = (
            Prefix.objects.filter(prefix=instance.prefix)
            .exclude(pk=instance.pk)
            .select_related("vrf")
            .first()
        )
        if dupe:
            self.fail(
                f"{instance.prefix} already exists in VRF {_vrf_label(dupe.vrf)} (prefix #{dupe.pk}).",
                field="prefix",
            )


class GlobalUniqueIPAddress(CustomValidator):
    def validate(self, instance, request):
        if instance.role in IPADDRESS_ROLES_NONUNIQUE:
            return
        dupe = (
            IPAddress.objects.filter(address__net_host=str(instance.address.ip))
            .exclude(role__in=IPADDRESS_ROLES_NONUNIQUE)
            .exclude(pk=instance.pk)
            .select_related("vrf")
            .first()
        )
        if dupe:
            self.fail(
                f"{instance.address.ip} already exists as {dupe.address} in VRF {_vrf_label(dupe.vrf)}.",
                field="address",
            )


class NoCrossZoneOverlap(CustomValidator):
    """
    Stricter than GlobalUniquePrefix across VRFs. Blocks 10.1.5.0/24 in dmz if 10.1.0.0/16 is in prod.

    Containers (status "container") are planning ranges, not zone address space:
    - A container never clashes with a non-container prefix, in either direction.
    - Containers in two different non-Global VRFs may not overlap each other, so
      each zone's planning ranges stay separate. Nesting containers in one VRF is fine.
    - Global containers are a shared planning layer and never clash with anything.
    Exact duplicates are still rejected by GlobalUniquePrefix. Changing a prefix's
    status, VRF or network is checked like any other save.
    """

    def validate(self, instance, request):
        if instance.status == PrefixStatusChoices.STATUS_CONTAINER:
            self._validate_container(instance)
            return
        net = str(instance.prefix)
        other_vrf = ~Q(vrf=instance.vrf) if instance.vrf else Q(vrf__isnull=False)
        clash = (
            Prefix.objects.filter(Q(prefix__net_contains_or_equals=net) | Q(prefix__net_contained=net))
            .filter(other_vrf)
            .exclude(status=PrefixStatusChoices.STATUS_CONTAINER)
            .exclude(pk=instance.pk)
            .select_related("vrf")
            .first()
        )
        if clash:
            self.fail(
                f"{instance.prefix} overlaps {clash.prefix} in VRF {_vrf_label(clash.vrf)}.",
                field="prefix",
            )

    def _validate_container(self, instance):
        if not instance.vrf_id:
            return  # Global containers are exempt
        net = str(instance.prefix)
        clash = (
            Prefix.objects.filter(Q(prefix__net_contains_or_equals=net) | Q(prefix__net_contained=net))
            .filter(status=PrefixStatusChoices.STATUS_CONTAINER, vrf__isnull=False)
            .exclude(vrf_id=instance.vrf_id)
            .exclude(pk=instance.pk)
            .select_related("vrf")
            .first()
        )
        if clash:
            self.fail(
                f"Container {instance.prefix} overlaps container {clash.prefix} in VRF "
                f"{_vrf_label(clash.vrf)}.",
                field="prefix",
            )


def _vrf_instance_model():
    try:
        from netbox_custom_objects.models import CustomObjectType

        return CustomObjectType.objects.get(slug=VRF_INSTANCE_SLUG).get_model()
    except Exception:
        return None


class InterfaceVRFHasInstance(CustomValidator):
    """
    Interface.vrf holds the zone; custom field Interface.vrf_instance names the exact local VRF.

    - vrf_instance set:   its zone must equal Interface.vrf, and it must belong to this
                          interface's device or the device's fabric.
    - vrf_instance empty: the device/fabric must have exactly one VRF Instance in the zone,
                          so automation can resolve it. More than one means it must be set.
    """

    def validate(self, instance, request):
        cfd = instance.custom_field_data or {}
        inst_id = cfd.get(INTERFACE_VRF_INSTANCE_CF)
        if inst_id and not instance.vrf_id:
            self.fail("Set this interface's VRF to the zone of the selected VRF Instance.", field="vrf")
        if not instance.vrf_id:
            return
        model = _vrf_instance_model()
        if model is None:
            return  # plugin or type missing - don't block edits

        fabric_id = (instance.device.custom_field_data or {}).get(DEVICE_FABRIC_CF)
        scope = Q(device_id=instance.device_id)
        if fabric_id:
            scope |= Q(fabric_id=fabric_id)
        where = f"{instance.device}" + (" or its fabric" if fabric_id else "")

        if inst_id:
            chosen = model.objects.filter(pk=inst_id).first()
            if chosen is None:
                self.fail("The selected VRF Instance no longer exists.", field=f"cf_{INTERFACE_VRF_INSTANCE_CF}")
            if not model.objects.filter(scope, pk=inst_id).exists():
                self.fail(f"VRF Instance {chosen} does not belong to {where}.",
                          field=f"cf_{INTERFACE_VRF_INSTANCE_CF}")
            if chosen.vrf_id != instance.vrf_id:
                self.fail(f"VRF Instance {chosen} is in zone {chosen.vrf}, but this interface is in "
                          f"{instance.vrf}. Make them match.", field="vrf")
            return

        names = sorted(model.objects.filter(scope, vrf_id=instance.vrf_id).values_list("local_name", flat=True))
        if not names:
            self.fail(f"{where} has no VRF Instance in zone {instance.vrf}. "
                      f"Create one before putting interfaces in this VRF.", field="vrf")
        if len(names) > 1:
            self.fail(f"Zone {instance.vrf} maps to several local VRFs on {where} ({', '.join(names)}). "
                      f"Select the VRF Instance for this interface.", field=f"cf_{INTERFACE_VRF_INSTANCE_CF}")


class IPAddressMatchesInterfaceVRF(CustomValidator):
    def validate(self, instance, request):
        iface = instance.assigned_object
        if iface is None or not hasattr(iface, "vrf_id"):
            return
        if iface.vrf_id and iface.vrf_id != instance.vrf_id:
            self.fail(
                f"Interface {iface} is in VRF {iface.vrf}; this IP must be in the same VRF.",
                field="vrf",
            )
