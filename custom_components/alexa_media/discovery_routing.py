"""Account-owned discovery routing and inventory cache boundaries."""

from copy import deepcopy

from .connectivity import connectivity_state
from .device_metadata import DeviceMetadata


class DiscoveryRouting:
    """Share authentication ownership between discovery, polling, and control."""

    def __init__(self, account):
        self._reset(account)

    def _reset(self, account):
        self.login = account.get("login_obj")
        self.authentication_generation = connectivity_state(
            account
        ).authentication_generation
        self.owner = object()
        self.pending_endpoint_ids = set()
        self.sequence = 0
        self.inventory_sequence = 0
        self.last_inventory = None
        self.endpoint_epochs = {}
        self.device_metadata = DeviceMetadata()
        self.endpoints = None
        self.light_ids = set()
        self.color_properties = {}

    def sync(self, account):
        """Clear published routing when authentication ownership changes."""
        login = account.get("login_obj")
        generation = connectivity_state(account).authentication_generation
        if login is self.login and generation == self.authentication_generation:
            return
        snapshot = account.pop("control_endpoint_snapshot", None)
        pending = self.pending_endpoint_ids
        if snapshot is not None:
            pending = {row["legacyAppliance"]["entityId"] for row in snapshot[1]}
        self._reset(account)
        self.pending_endpoint_ids = pending
        account["should_get_network"] = True

    def publish(self, account, sequence, endpoints, light_ids, color_properties):
        """Finish publishing the current discovery without yielding."""
        old = endpoint_mapping(self.endpoints)
        new = endpoint_mapping(endpoints)
        changed = {
            key for key in old.keys() | new.keys() if old.get(key) != new.get(key)
        }
        for key in changed:
            self.endpoint_epochs[key] = object()
        self.sequence = sequence
        self.endpoints = endpoints
        self.light_ids = light_ids
        self.color_properties = color_properties
        self.pending_endpoint_ids.clear()
        account["should_get_network"] = False
        return changed

    def read_inventory(self, cache, key):
        """Return working inventory isolated from the cached payload."""
        saved = cache.get(key)
        if saved is not None and saved[0] is self.owner:
            return deepcopy(saved[1])
        return None

    def publish_inventory(self, cache, key, owner, sequence, devices):
        """Store a private raw payload if no later refresh published one."""
        if owner is self.owner and sequence > self.inventory_sequence:
            if cache is not None:
                cache.cache_set(key, (owner, devices))
            self.inventory_sequence = sequence


def discovery_routing(account):
    """Get the account's current routing, including reset and replaced logins."""
    routing = account.get("discovery_routing")
    if routing is None:
        routing = account["discovery_routing"] = DiscoveryRouting(account)
    else:
        routing.sync(account)
    return routing


def invalidate_discovery_authentication(account):
    """Invalidate routing synchronously before login reset can suspend."""
    discovery_routing(account)
    connectivity_state(account).invalidate(authentication=True)
    discovery_routing(account)


def endpoint_mapping(rows):
    """Index endpoint IDs by their explicit legacy identifiers."""
    mapping = {}
    for row in rows or ():
        mapping.setdefault(row["legacyAppliance"]["entityId"], set()).add(row["id"])
    return mapping
