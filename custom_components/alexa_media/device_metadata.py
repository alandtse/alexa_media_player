"""Optional device observations owned by one authenticated account."""

from copy import deepcopy
from itertools import count


class DeviceMetadata:
    """Retain successful reads, including empty snapshots, in request order."""

    def __init__(self):
        self._sequence = count(1)
        self.inventory_sequence = 0
        self.serials = {}
        self.snapshots = {}
        self.bluetooth_changes = {}

    def begin(self):
        """Stamp a request before it can yield."""
        return next(self._sequence)

    def inventory(self, sequence, devices):
        """Prune observations when a fresh inventory removes a device."""
        if sequence <= self.inventory_sequence:
            return
        self.inventory_sequence = sequence
        self.serials = {
            serial: self.serials.get(serial, sequence)
            for device in devices
            if (serial := device.get("serialNumber"))
        }
        for _, rows in self.snapshots.values():
            for serial in rows.keys() - self.serials.keys():
                del rows[serial]
        for serial in self.bluetooth_changes.keys() - self.serials.keys():
            del self.bluetooth_changes[serial]

    def publish(self, kind, sequence, rows):
        """Apply a usable collection and keep failures from changing its state."""
        if (
            not isinstance(rows, list)
            or sequence <= self.snapshots.get(kind, (0, {}))[0]
        ):
            return False
        self.snapshots[kind] = sequence, {
            serial: deepcopy(row)
            for row in rows
            if isinstance(row, dict)
            and (serial := row.get("deviceSerialNumber")) in self.serials
            and self.serials[serial] <= sequence
        }
        return True

    def publish_bluetooth(self, serial, sequence, rows):
        """Apply a push-triggered read to its device only."""
        if (
            not isinstance(rows, list)
            or serial not in self.serials
            or sequence < self.serials[serial]
            or sequence
            <= max(
                self.snapshots.get("bluetooth", (0, {}))[0],
                self.bluetooth_changes.get(serial, (0, None))[0],
            )
        ):
            return None
        row = next(
            (
                row
                for row in rows
                if isinstance(row, dict) and row.get("deviceSerialNumber") == serial
            ),
            {"deviceSerialNumber": serial, "pairedDeviceList": []},
        )
        self.bluetooth_changes[serial] = sequence, deepcopy(row)
        return deepcopy(row)

    def read(self, kind, serial):
        """Return a private copy of the last eligible device observation."""
        sequence, rows = self.snapshots.get(kind, (0, {}))
        if kind == "bluetooth":
            push_sequence, row = self.bluetooth_changes.get(serial, (0, None))
            if push_sequence > sequence:
                return deepcopy(row)
        return deepcopy(rows.get(serial))


def metadata_rows(response, name):
    """Read an explicit list, leaving failed or malformed responses unknown."""
    return response.get(name) if isinstance(response, dict) else None
