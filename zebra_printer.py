"""
Shared raw-printer connector for ZPL jobs.

Auto-detects the OS and routes raw bytes to the correct target:
  - Windows: win32print queue (default printer, or an explicit --printer name).
  - Linux:   USB raw device file (e.g. /dev/usb/lp0), found automatically.
  - Explicit --printer NAME or --device PATH always wins over detection.

Requires: pip install pywin32 (Windows printing only)
"""

from __future__ import annotations

import sys
from pathlib import Path


class NoPrinterError(RuntimeError):
    """Raised when no printer or device could be resolved."""


def is_windows() -> bool:
    return sys.platform == "win32"


def list_printers() -> list[str]:
    import win32print

    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    printers: list[str] = []
    for _flags, _desc, name, _comment in win32print.EnumPrinters(flags):
        printers.append(name)
    return printers


def send_raw_bytes(printer_name: str, data: bytes, job_name: str = "ZPL") -> None:
    import win32print

    if not data:
        raise ValueError("Empty print data")

    hprinter = win32print.OpenPrinter(printer_name)
    try:
        win32print.StartDocPrinter(
            hprinter,
            1,
            (job_name, None, "RAW"),
        )
        try:
            win32print.StartPagePrinter(hprinter)
            win32print.WritePrinter(hprinter, data)
            win32print.EndPagePrinter(hprinter)
        finally:
            win32print.EndDocPrinter(hprinter)
    finally:
        win32print.ClosePrinter(hprinter)


def send_raw_device(device_path: Path, data: bytes) -> None:
    """Send raw bytes straight to a device file (Linux USB raw queue, e.g. /dev/usb/lp0)."""
    if not data:
        raise ValueError("Empty print data")
    path = device_path.expanduser().resolve()
    with path.open("wb") as f:
        f.write(data)


def find_usb_device() -> Path | None:
    """Return the first USB raw queue (e.g. /dev/usb/lp0) on Linux, else None."""
    for glob in ("/dev/usb/lp*", "/dev/lp*"):
        root, pat = glob.rsplit("/", 1)
        for p in sorted(Path(root).glob(pat)):
            if p.exists():
                return p
    return None


def resolve_target(
    printer: str | None,
    device: Path | None,
) -> tuple[str | None, Path | None]:
    """
    Pick the send target. Explicit --device or --printer win; otherwise
    auto-detect by OS: Windows uses the default printer, Linux uses the USB raw queue.
    """
    if device is not None:
        return None, Path(device).expanduser().resolve()
    if printer is not None:
        return printer, None
    if is_windows():
        return None, None
    dev = find_usb_device()
    if dev is not None:
        return None, dev
    return None, None


def send(
    data: bytes,
    *,
    printer: str | None = None,
    device: Path | None = None,
    job_name: str = "ZPL",
) -> str:
    """
    Auto-detect and route raw bytes to a printer or device; returns the target used.

    On Windows falls back to the default printer when no name is given.
    Raises NoPrinterError if no target could be resolved.
    """
    printer_name, device_path = resolve_target(printer, device)
    if device_path is not None:
        send_raw_device(device_path, data)
        return str(Path(device_path).expanduser().resolve())
    if printer_name is None and is_windows():
        import win32print

        printer_name = win32print.GetDefaultPrinter()
    if not printer_name:
        raise NoPrinterError(
            "No printer or USB device found. Use --printer NAME or --device PATH."
        )
    send_raw_bytes(printer_name, data, job_name=job_name)
    return printer_name
