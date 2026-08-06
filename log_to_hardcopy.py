"""
LogToHardCopy — pipe terminal output to a Zebra GK420d continuous receipt
printer over raw USB (Linux). Terminal/stdin only.

Usage:
    somecmd 2>&1 | python log_to_hardcopy.py         # pipe mode
    echo "hello" | python log_to_hardcopy.py
    python log_to_hardcopy.py -d /dev/usb/lp0
    python log_to_hardcopy.py --dry-run              # disable printer output
    python log_to_hardcopy.py --debug                # emit ZPL to stdout instead
    python log_to_hardcopy.py --printers             # list devices and exit
    python log_to_hardcopy.py --init-only            # send printer setup and exit
"""

from __future__ import annotations

import argparse
import os
import select
import sys
import time
from pathlib import Path

# DPI and media constants (203 dpi / 8 dots per mm, 56 mm receipt)
_DPI = 203
_W = int(56 * _DPI / 25.4)  # 447 dots for 56 mm

# Layout (pulled from the working EPL receipt in Zebra-Moving-Lables)
_X0 = 24
_RIGHT_MARGIN = 16
_WRAP_CONT = 8
_CHAR_MONO_BODY = 13
_CHAR_SCALED = 12
_STEP_BODY_MONO = 24
_STEP_HEAD_SCALED = 32
_STEP_BODY_SCALED = 26
_START_Y = 22
_TIGHT_START_Y = 0
_TIGHT_BOTTOM_Q = 4
_DEFAULT_EXTEND = 32
_MAX_JOB = 7919

# ZPL font commands
_FONT_BODY_MONO = "^ADN,18,10"


def _font_scaled(h: int) -> str:
    w = max(18, h - 6)
    return f"^A0N,{h},{w}"


def _escape_field(text: str) -> str:
    """Escape ^ and ~ for ZPL ^FD fields."""
    out: list[str] = []
    for ch in text:
        if ch == "^":
            out.append("^^")
        elif ch == "~":
            out.append("~~")
        elif ord(ch) < 32 and ch not in ("\t", "\n", "\r"):
            continue  # strip control chars
        else:
            out.append(ch)
    return "".join(out)


def _expand_tabs(line: str) -> str:
    """Expand tab characters to spaces at 8-char tab stops."""
    return line.expandtabs(8)


def _wrap_line(
    line: str,
    char_dots: int,
    width_dots: int,
    indent_dots: int,
) -> list[tuple[str, int]]:
    """
    Word-wrap a single log line into pieces that fit within the printable
    width. Returns list of (text, indent_dots) — first piece has the original
    indent, continuation pieces add _WRAP_CONT.
    """
    max_width_dots = width_dots - _RIGHT_MARGIN
    cont_indent = indent_dots + _WRAP_CONT

    chars_first = max(1, (max_width_dots - indent_dots) // char_dots)
    chars_cont = max(1, (max_width_dots - cont_indent) // char_dots)

    words = line.split(" ")
    pieces: list[tuple[str, int]] = []
    current = ""
    at_cont = False

    def _current_chars():
        return chars_cont if at_cont else chars_first

    def _current_indent():
        return cont_indent if at_cont else indent_dots

    for word in words:
        candidate = word if not current else current + " " + word

        if len(candidate) <= _current_chars():
            current = candidate
        else:
            if current:
                pieces.append((current, _current_indent()))
                at_cont = True
            # Fit the potentially long word
            chars_avail = _current_chars()
            while len(word) > chars_avail:
                pieces.append((word[:chars_avail], _current_indent()))
                word = word[chars_avail:]
                at_cont = True
                chars_avail = _current_chars()
            current = word

    if current:
        pieces.append((current, _current_indent()))

    return pieces


def _build_zpl_job(
    lines: list[tuple[str, bool]],
    width_dots: int,
    font_mode: str,
    ll: int,
    start_y: int = _START_Y,
    bottom_q: int = _TIGHT_BOTTOM_Q,
) -> bytes:
    """Build a single ZPL job from (text, is_heading) pairs."""
    parts: list[str] = []
    parts.append("^XA")
    parts.append("^MNN")
    parts.append("^MTD")
    parts.append(f"^PW{width_dots}")
    parts.append(f"^LL{ll}")
    parts.append("^LH0,0")
    parts.append("^CI28")

    y = start_y

    if font_mode == "mono":
        body_font = _FONT_BODY_MONO
        body_step = _STEP_BODY_MONO
        body_cd = _CHAR_MONO_BODY
    else:
        # scaled (Font 0)
        body_font = _font_scaled(26)
        body_step = _STEP_BODY_SCALED
        body_cd = _CHAR_SCALED

    for text, is_heading in lines:
        font = body_font
        step = body_step
        char_dots = body_cd

        expanded = _expand_tabs(text)
        indent = 0
        for ch in expanded:
            if ch == " ":
                indent += char_dots
            else:
                break
        stripped = expanded.lstrip(" ")

        wrapped = _wrap_line(stripped, char_dots, width_dots, indent)
        for piece_text, piece_indent in wrapped:
            parts.append(f"^FO{_X0 + piece_indent},{y}{font}^FD{_escape_field(piece_text)}^FS")
            y += step

    # Bottom quiet zone
    y += bottom_q

    parts.append("^PQ1,0,1,Y")
    parts.append("^XZ")

    return ("\r\n".join(parts) + "\r\n").encode("ascii", errors="backslashreplace")


def _build_extend_job(extend_dots: int, width_dots: int) -> bytes:
    """Build a ZPL job that advances media forward by extend_dots."""
    ll = min(extend_dots + _START_Y + _TIGHT_BOTTOM_Q, 32000)
    return _build_zpl_job([("_", False)], width_dots, "mono", ll)


def _build_init_job(width_dots: int, darkness: int) -> bytes:
    """Build the printer setup / init ZPL job."""
    parts = [
        "^XA",
        "^MNN",
        "^MTD",
        f"^PW{width_dots}",
        "^LL1",
        f"~SD{darkness}",
        "^CI28",
        "^PQ1,0,1,Y",
        "^XZ",
    ]
    return ("\r\n".join(parts) + "\r\n").encode("ascii")


def _send_bytes(data: bytes, device: Path | None, dry_run: bool, debug: bool, verbose: bool) -> None:
    if debug:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    if dry_run:
        return  # printer output disabled; run identically otherwise
    if device is None:
        return  # no device, no-op
    if verbose:
        sys.stderr.write(f"[send] {len(data)} bytes to {device}\n")
    with device.open("wb") as f:
        f.write(data)


def _send_retract(
    retract_dots: int,
    retract_cmd: str | None,
    device: Path | None,
    dry_run: bool,
    debug: bool,
    verbose: bool,
) -> None:
    """Send reverse-feed bytes (best-effort)."""
    if retract_dots <= 0:
        return
    if retract_cmd is None or retract_cmd == "":
        if verbose:
            sys.stderr.write(
                "[warn] no --retract-cmd supplied; ZPL has no documented "
                "reverse-feed on GK420d — retract skipped. "
                "Verify a working sequence on your hardware.\n"
            )
        return
    data = retract_cmd.replace("{n}", str(retract_dots)).encode()
    _send_bytes(data, device, dry_run, debug, verbose)


def _send_extend(
    extend_dots: int,
    width_dots: int,
    device: Path | None,
    dry_run: bool,
    debug: bool,
    verbose: bool,
) -> None:
    if extend_dots <= 0:
        return
    job = _build_extend_job(extend_dots, width_dots)
    _send_bytes(job, device, dry_run, debug, verbose)
    if verbose:
        sys.stderr.write(f"[extend] {extend_dots} dots forward\n")


def _run_stdin(
    device: Path | None,
    width_dots: int,
    font: str,
    extend_dots: int,
    retract_dots: int,
    retract_cmd: str | None,
    dryness: int,
    max_job: int,
    verbose: bool,
    dry_run: bool,
    debug: bool,
    echo: bool,
) -> None:
    """Read lines from stdin, echo them to stdout, and print to the printer."""

    # Init setup
    init_job = _build_init_job(width_dots, dryness)
    _send_bytes(init_job, device, dry_run, debug, verbose)
    if verbose:
        sys.stderr.write("[stdin] init sent\n")

    # Retract
    _send_retract(retract_dots, retract_cmd, device, dry_run, debug, verbose)

    # Non-blocking stdin for batching with timeout
    stdin_fd = sys.stdin.fileno()
    os.set_blocking(stdin_fd, False)
    buf = b""
    buffer: list[str] = []
    last_line_time = time.monotonic()

    def _flush_buffer():
        nonlocal buffer
        if not buffer:
            return
        items: list[tuple[str, bool]] = [(ln, False) for ln in buffer]
        buffer.clear()

        if font == "mono":
            cd = _CHAR_MONO_BODY
            s = _STEP_BODY_MONO
        else:
            cd = _CHAR_SCALED
            s = _STEP_BODY_SCALED
        while items:
            batch: list[tuple[str, bool]] = []
            y = _TIGHT_START_Y
            for text, is_h in items:
                indent = 0
                for ch in _expand_tabs(text):
                    if ch == " ":
                        indent += cd
                    else:
                        break
                wrapped = _wrap_line(text.lstrip(" "), cd, width_dots, indent)
                needed = len(wrapped) * s
                if y + needed > max_job - _TIGHT_BOTTOM_Q and batch:
                    break
                y += needed
                batch.append((text, is_h))
            if not batch:
                batch = [items[0]]
                items = items[1:]
            else:
                items = items[len(batch):]
            ll = y + _TIGHT_BOTTOM_Q
            job = _build_zpl_job(batch, width_dots, font, ll, start_y=_TIGHT_START_Y, bottom_q=_TIGHT_BOTTOM_Q)
            _send_bytes(job, device, dry_run, debug, verbose)

    _IDLE_TIMEOUT = 5.0
    _MAX_BUFFER_LINES = 15

    while True:
        elapsed = time.monotonic() - last_line_time
        wait = max(0.05, _IDLE_TIMEOUT - elapsed) if buffer else None
        try:
            r, _, _ = select.select([stdin_fd], [], [], wait)
        except (ValueError, OSError):
            _flush_buffer()
            break
        if stdin_fd in r:
            try:
                raw = os.read(stdin_fd, 4096)
            except OSError:
                _flush_buffer()
                break
            if not raw:
                _flush_buffer()
                break
            if echo:
                sys.stdout.buffer.write(raw)
                sys.stdout.buffer.flush()
            buf += raw
            # Split complete lines from buffer
            while b"\n" in buf:
                line_b, buf = buf.split(b"\n", 1)
                line = line_b.decode("utf-8", errors="replace").rstrip("\r")
                if line:
                    buffer.append(line)
                    last_line_time = time.monotonic()
                    if len(buffer) >= _MAX_BUFFER_LINES:
                        _flush_buffer()
        elif buffer:
            _flush_buffer()
    # Extend at EOF
    if extend_dots > 0:
        _send_extend(extend_dots, width_dots, device, dry_run, debug, verbose)
    if verbose:
        sys.stderr.write("[stdin] EOF, extended\n")


def _find_device() -> Path | None:
    """Find first USB raw printer device."""
    for pattern in ("/dev/usb/lp*", "/dev/lp*"):
        root = Path(pattern).parent
        name = Path(pattern).name
        if root.exists():
            for p in sorted(root.glob(name)):
                if p.exists():
                    return p
    return None


def _list_devices() -> list[Path]:
    devices: list[Path] = []
    for pattern in ("/dev/usb/lp*", "/dev/lp*"):
        root = Path(pattern).parent
        name = Path(pattern).name
        if root.exists():
            for p in sorted(root.glob(name)):
                if p.exists():
                    devices.append(p)
    return devices


def main() -> None:
    ap = argparse.ArgumentParser(description="LogToHardCopy — pipe terminal output to a Zebra GK420d receipt printer")
    ap.add_argument("-d", "--device", type=str, default=None, help="Raw device path (e.g. /dev/usb/lp0)")
    ap.add_argument("--dry-run", action="store_true", help="Disable output to the printer; run identically otherwise")
    ap.add_argument("--debug", action="store_true", help="Write ZPL jobs to stdout instead of the printer")
    ap.add_argument("--no-echo", action="store_true", help="Do not echo stdin lines to stdout")
    ap.add_argument("--width-dots", type=int, default=_W, help=f"Print width in dots (default: {_W})")
    ap.add_argument("--font", choices=("mono", "scaled"), default="mono",
                    help="Font mode: mono (F/D bitmap) or scaled (Font 0)")
    ap.add_argument("--extend-dots", type=int, default=_DEFAULT_EXTEND,
                    help=f"Forward feed on close for tearing (default: {_DEFAULT_EXTEND})")
    ap.add_argument("--retract-dots", type=int, default=None,
                    help="Reverse-feed on open (default = extend amount; 0 to disable)")
    ap.add_argument("--retract-cmd", type=str, default=None,
                    help="Override reverse-feed raw byte sequence. Use {n} for dot count. "
                         "Best-effort default: '' (ZPL has no documented reverse-feed — verify on hardware)")
    ap.add_argument("--darkness", type=int, default=15, help="^MD darkness value (default: 15)")
    ap.add_argument("--init-only", action="store_true", help="Send printer setup and exit")
    ap.add_argument("--max-job-length", type=int, default=_MAX_JOB,
                    help=f"Max dots per ZPL job before splitting (default: {_MAX_JOB})")
    ap.add_argument("--verbose", action="store_true", help="Log events to stderr")
    ap.add_argument("--printers", action="store_true", help="List USB raw printer devices and exit")

    args = ap.parse_args()

    if args.printers:
        devs = _list_devices()
        if devs:
            for d in devs:
                print(d)
        else:
            print("No USB raw printer devices found.")
        return

    # Resolve device
    device = None
    if args.device:
        device = Path(args.device).expanduser().resolve()
    elif not (args.dry_run or args.debug):
        device = _find_device()
    if not (args.dry_run or args.debug) and device is None:
        print("No USB printer device found. Use --device PATH or check /dev/usb/lp*.", file=sys.stderr)
        print("Use --dry-run to disable printing, or --debug to emit ZPL to stdout.", file=sys.stderr)
        sys.exit(1)

    width_dots = args.width_dots
    retract_dots = args.retract_dots if args.retract_dots is not None else args.extend_dots
    retract_cmd = args.retract_cmd  # None means best-effort default (empty)

    if args.init_only:
        job = _build_init_job(width_dots, args.darkness)
        _send_bytes(job, device, args.dry_run, args.debug, args.verbose)
        return

    _run_stdin(
        device=device,
        width_dots=width_dots,
        font=args.font,
        extend_dots=args.extend_dots,
        retract_dots=retract_dots,
        retract_cmd=retract_cmd,
        dryness=args.darkness,
        max_job=args.max_job_length,
        verbose=args.verbose,
        dry_run=args.dry_run,
        debug=args.debug,
        echo=not args.no_echo and not args.debug,
    )


if __name__ == "__main__":
    main()
