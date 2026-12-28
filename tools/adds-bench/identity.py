# SPDX-License-Identifier: MIT
"""Physical target attribution, without changing driver bindings."""
import re
from pathlib import Path

BDF = re.compile(r"([0-9a-f]{4}|[0-9a-f]{8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", re.I)


def normalize_bdf(value):
    match = BDF.fullmatch(value.strip())
    if not match or int(match[1], 16) > 0xffff or int(match[3],16) > 31:
        raise ValueError("invalid PCI BDF")
    return f"{int(match[1],16):04x}:{match[2].lower()}:{match[3].lower()}.{match[4]}"


def binding(bdf, root=Path("/sys/bus/pci/devices")):
    bdf = normalize_bdf(bdf)
    device = root / bdf
    driver = (device / "driver").resolve(strict=True).name
    identity = {"pci_bdf": bdf, "pci_driver": driver}
    for field in ("vendor", "device", "subsystem_vendor", "subsystem_device"):
        value = (device / field).read_text().strip()
        if not re.fullmatch(r"0x[0-9a-f]{4}", value, re.I):
            raise ValueError(f"{bdf}: invalid PCI identity field {field}")
        identity[field] = value
    return identity


def reported_bdf(stderr):
    values = [line.split("=", 1)[1] for line in stderr.splitlines() if line.startswith("pci_bdf=")]
    if len(values) != 1:
        raise ValueError("exactly one physical device attribution required")
    return normalize_bdf(values[0])
