"""Account-owned discovery routing and inventory cache boundaries."""

from copy import deepcopy

from .connectivity import connectivity_state
from .device_metadata import DeviceMetadata

# Count successful but incomplete snapshots, not transport failures.
_MAX_MISSING_CONTROL_DISCOVERIES = 3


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
        self.pending_control_ids = set()
        self.missing_control_discoveries = {}
        self.sequence = 0
        self.inventory_sequence = 0
        self.last_inventory = None
        self.endpoint_epochs = {}
        self.device_metadata = DeviceMetadata()
        self.endpoints = None
        self.light_ids = set()
        self.mapped_control_ids = set()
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
            pending = pending | {
                row["legacyAppliance"]["entityId"] for row in snapshot[1]
            }
        # Only light/switch mappings need the prolonged recovery hold. Sensor
        # discovery retains its existing removal semantics.
        controls = (
            self.pending_control_ids
            | self.mapped_control_ids
            | self.light_ids
            | control_ids(account)
            | {
                entity.alexa_entity_id
                for kind in ("light", "smart_switch")
                for entity in account.get("entities", {}).get(kind, ())
            }
        )
        # Invalidate control samples synchronously, before a stale refresh can
        # return coordinator.data. Unlike device timestamps, ownership also
        # handles valid untimestamped readings and cannot expire.
        coordinator = account.get("coordinator")
        _discard_samples(coordinator, controls)
        self._reset(account)
        self.pending_endpoint_ids = pending
        self.pending_control_ids = pending & controls
        account["should_get_network"] = True
        if coordinator is not None:
            coordinator.async_update_listeners()

    def publish(self, account, sequence, endpoints, light_ids, color_properties):
        """Finish publishing the current discovery without yielding."""
        old = endpoint_mapping(self.endpoints)
        new = endpoint_mapping(endpoints)
        changed = {
            key for key in old.keys() | new.keys() if old.get(key) != new.get(key)
        }
        # Retire samples at the same instant as their route, before the
        # replacement poll or any entity state read can run.
        _discard_samples(account.get("coordinator"), changed)
        for key in changed:
            self.endpoint_epochs[key] = object()
        self.sequence = sequence
        self.endpoints = endpoints
        self.light_ids = light_ids
        self.color_properties = color_properties
        # A partial response cannot establish that a previously mapped device
        # is now legacy-only. Keep unresolved IDs held until explicitly mapped.
        mapped_controls = new.keys() & (control_ids(account) | light_ids)
        self.pending_control_ids.update(self.mapped_control_ids - mapped_controls)
        self.pending_control_ids.difference_update(mapped_controls)
        self.mapped_control_ids = mapped_controls
        self.pending_endpoint_ids = self.pending_control_ids.copy()
        # A missing mapping remains non-writable, even after automatic full
        # discovery retries stop. A later independently requested discovery can
        # still recover it. Track each ID separately so new omissions get retries.
        self.missing_control_discoveries = {
            key: min(
                self.missing_control_discoveries.get(key, 0) + 1,
                _MAX_MISSING_CONTROL_DISCOVERIES,
            )
            for key in self.pending_control_ids
        }
        account["should_get_network"] = any(
            count < _MAX_MISSING_CONTROL_DISCOVERIES
            for count in self.missing_control_discoveries.values()
        )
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


def _discard_samples(coordinator, entity_ids):
    """Retire coordinator samples and observation history for changed routes."""
    if not entity_ids or coordinator is None:
        return
    if isinstance(getattr(coordinator, "data", None), dict):
        coordinator.data = {
            key: value
            for key, value in coordinator.data.items()
            if key not in entity_ids
        }
    for name in ("light_color_observations", "light_brightness_observations"):
        observations = getattr(coordinator, name, None)
        if isinstance(observations, dict):
            for key in entity_ids:
                observations.pop(key, None)
    observations = getattr(coordinator, "entity_sample_observations", None)
    if isinstance(observations, dict):
        coordinator.entity_sample_observations = {
            key: value
            for key, value in observations.items()
            if key[0] not in entity_ids
        }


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


def control_ids(account):
    """Return discovered legacy IDs of lights and smart switches."""
    return {
        row["id"]
        for kind in ("light", "smart_switch")
        for row in account.get("devices", {}).get(kind, ())
    }


def endpoint_mapping(rows):
    """Index endpoint IDs by their explicit legacy identifiers."""
    mapping = {}
    for row in rows or ():
        mapping.setdefault(row["legacyAppliance"]["entityId"], set()).add(row["id"])
    return mapping
