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
        self.ascending_alarm_changes = {}
        self.dnd_changes = {}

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
            if isinstance(device, dict)
            and isinstance(serial := device.get("serialNumber"), str)
            and serial
        }
        for _, rows in self.snapshots.values():
            for serial in rows.keys() - self.serials.keys():
                del rows[serial]
        for changes in (
            self.bluetooth_changes,
            self.ascending_alarm_changes,
            self.dnd_changes,
        ):
            for serial in changes.keys() - self.serials.keys():
                del changes[serial]

    def publish(self, kind, sequence, rows):
        """Apply a usable collection and keep failures from changing its state."""
        if (
            not isinstance(rows, list)
            or sequence <= self.snapshots.get(kind, (0, {}))[0]
        ):
            return False
        valid = {
            serial: deepcopy(row)
            for row in rows
            if isinstance(row, dict)
            and isinstance(serial := row.get("deviceSerialNumber"), str)
            and serial
        }
        if rows and not valid:
            return False
        self.snapshots[kind] = sequence, {
            serial: row
            for serial, row in valid.items()
            if serial in self.serials and self.serials[serial] <= sequence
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
            None,
        )
        if row is None:
            return None
        self.bluetooth_changes[serial] = sequence, deepcopy(row)
        return deepcopy(row)

    def accept_ascending_alarm(self, serial, enabled):
        """Retain an acknowledged write until a later successful read."""
        if serial in self.serials:
            self.ascending_alarm_changes[serial] = (
                self.begin(),
                {"deviceSerialNumber": serial, "ascendingAlarmEnabled": enabled},
            )

    def accept_dnd(self, serial, enabled):
        """Retain an acknowledged DND write until a later successful read."""
        if serial in self.serials:
            self.dnd_changes[serial] = (
                self.begin(),
                {"deviceSerialNumber": serial, "enabled": enabled},
            )

    def _changes(self, kind):
        return {
            "bluetooth": self.bluetooth_changes,
            "ascending_alarm": self.ascending_alarm_changes,
            "dnd": self.dnd_changes,
        }.get(kind, {})

    def accepted_rows(self, kind):
        """Return eligible rows from the most recently accepted collection."""
        sequence, rows = self.snapshots.get(kind, (0, {}))
        rows = dict(rows)
        rows.update(
            {
                serial: row
                for serial, (changed, row) in self._changes(kind).items()
                if changed > sequence
            }
        )
        return deepcopy(list(rows.values()))

    def read(self, kind, serial):
        """Return a private copy of the last eligible device observation."""
        sequence, rows = self.snapshots.get(kind, (0, {}))
        changes = self._changes(kind)
        change_sequence, row = changes.get(serial, (0, None))
        if change_sequence > sequence:
            return deepcopy(row)
        return deepcopy(rows.get(serial))


def metadata_rows(response, name):
    """Read an explicit list, leaving failed or malformed responses unknown."""
    return response.get(name) if isinstance(response, dict) else None


def project_device_metadata(device, metadata, devices_by_type):
    """Project last successful optional observations onto one inventory row."""
    serial = device["serialNumber"]
    for field in (
        "bluetooth_state",
        "locale",
        "timeZoneId",
        "dnd",
        "ascending_alarm",
        "notification_volume",
        "notification_software_version",
    ):
        device.pop(field, None)
    if (row := metadata.read("bluetooth", serial)) is not None:
        device["bluetooth_state"] = row
    if (row := metadata.read("preferences", serial)) is not None:
        device.update(
            {field: row[field] for field in ("locale", "timeZoneId") if field in row}
        )
    if (row := metadata.read("dnd", serial)) is not None and "enabled" in row:
        device["dnd"] = row["enabled"]
        devices_by_type["switch"].setdefault(serial, {})["dnd"] = True
    if "ASCENDING_ALARM_VOLUME" in device.get("capabilities", []):
        row = metadata.read("ascending_alarm", serial) or {}
        if "ascendingAlarmEnabled" in row:
            device["ascending_alarm"] = row["ascendingAlarmEnabled"]
    if "TIMERS_AND_ALARMS" in device.get("capabilities", []):
        row = metadata.read("notification", serial) or {}
        if "volumeLevel" in row and "softwareVersion" in row:
            device["notification_volume"] = row["volumeLevel"]
            device["notification_software_version"] = row["softwareVersion"]
            devices_by_type["number"].setdefault(serial, {"notification_volume": True})
