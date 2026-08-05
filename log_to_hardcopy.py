"""
LogToHardCopy — watch a log file and print new content live to a
Zebra GK420d continuous receipt printer over raw USB (Linux).

Usage:
    python log_to_hardcopy.py                        # watch ./print.log
    python log_to_hardcopy.py --file /var/log/app.log
    somecmd 2>&1 | python log_to_hardcopy.py         # stdin mode
    python log_to_hardcopy.py -d /dev/usb/lp0 --file x
    python log_to_hardcopy.py --dry-run              # emit ZPL to stdout
    python log_to_hardcopy.py --printers             # list devices and exit
    python log_to_hardcopy.py --init-only            # send printer setup and exit
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
import select
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# DPI and media constants (203 dpi / 8 dots per mm, 56 mm receipt)
_DPI = 203
_W = int(56 * _DPI / 25.4)  # 447 dots for 56 mm

# Layout (pulled from the working EPL receipt in Zebra-Moving-Lables)
_X0 = 24
_TAB_DX = 20
_RIGHT_MARGIN = 16
_WRAP_CONT = 8
_CHAR_MONO_HEAD = 14
_CHAR_MONO_BODY = 13
_CHAR_SCALED = 12
_STEP_HEAD_MONO = 34
_STEP_BODY_MONO = 24
_STEP_HEAD_SCALED = 32
_STEP_BODY_SCALED = 26
_BOTTOM_Q = 36
_START_Y = 22
_DEFAULT_EXTEND = 32
_MAX_JOB = 7919

# ZPL font commands
_FONT_HEAD_MONO = "^AFN,26,13"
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
    """Expand tab characters to spaces at tab stops matching _TAB_DX."""
    # Use 2-space stops for tabs to roughly track indent
    tabstop = 8  # standard tab stops in chars
    return line.expandtabs(tabstop)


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
    bottom_q: int = _BOTTOM_Q,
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
        head_font = _FONT_HEAD_MONO
        body_font = _FONT_BODY_MONO
        head_step = _STEP_HEAD_MONO
        body_step = _STEP_BODY_MONO
        head_cd = _CHAR_MONO_HEAD
        body_cd = _CHAR_MONO_BODY
    else:
        # scaled (Font 0)
        head_font = _font_scaled(32)
        body_font = _font_scaled(26)
        head_step = _STEP_HEAD_SCALED
        body_step = _STEP_BODY_SCALED
        head_cd = _CHAR_SCALED
        body_cd = _CHAR_SCALED

    for text, is_heading in lines:
        font = head_font if is_heading else body_font
        step = head_step if is_heading else body_step
        char_dots = head_cd if is_heading else body_cd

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
    ll = min(extend_dots + _START_Y + _BOTTOM_Q, 32000)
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


def _build_separator(width_dots: int) -> bytes:
    """Build the session-separator lines."""
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    lines: list[tuple[str, bool]] = [
        ("----------------", False),
        (ts, False),
        ("----------------", False),
    ]
    return _build_zpl_job(lines, width_dots, "mono", _START_Y + 3 * _STEP_BODY_MONO + _BOTTOM_Q)


# ---------------------------------------------------------------------------
# inotify watchdog (zero-dependency via ctypes, Linux only)
# ---------------------------------------------------------------------------

_I = ctypes.c_int
_S = ctypes.c_char_p
_U32 = ctypes.c_uint32
_STRUCT_ENTRY = None


def _init_inotify() -> int | None:
    """Initialise inotify. Returns fd or None."""
    libc_name = ctypes.util.find_library("c")
    if not libc_name:
        return None
    libc = ctypes.CDLL(libc_name, use_errno=True)

    libc.inotify_init.argtypes = []
    libc.inotify_init.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [_I, _S, _U32]
    libc.inotify_add_watch.restype = ctypes.c_int

    fd = libc.inotify_init()
    if fd < 0:
        return None

    global _STRUCT_ENTRY
    from ctypes import Structure as _S_

    # struct inotify_event {
    #     int      wd;
    #     uint32_t mask;
    #     uint32_t cookie;
    #     uint32_t len;
    #     char     name[];
    # };
    class inotify_event(ctypes.Structure):
        _fields_ = [
            ("wd", ctypes.c_int),
            ("mask", ctypes.c_uint32),
            ("cookie", ctypes.c_uint32),
            ("len", ctypes.c_uint32),
            ("name", ctypes.c_char * 0),
        ]

    _STRUCT_ENTRY = inotify_event
    return fd, libc


def _add_inotify_watch(inotify_state, path: str, mask: int) -> int:
    fd, libc = inotify_state
    wd = libc.inotify_add_watch(fd, path.encode(), mask)
    if wd < 0:
        raise OSError(f"inotify_add_watch failed for {path}")
    return wd


# inotify event masks
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008


def _get_inotify_mask(name: str) -> int:
    if name == "IN_MODIFY":
        return IN_MODIFY
    if name == "IN_CLOSE_WRITE":
        return IN_CLOSE_WRITE
    raise ValueError(name)


# ---------------------------------------------------------------------------
# Main watcher
# ---------------------------------------------------------------------------


def _send_bytes(data: bytes, device: Path | None, dry_run: bool, verbose: bool) -> None:
    if dry_run:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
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
    _send_bytes(data, device, dry_run, verbose)


def _send_extend(
    extend_dots: int,
    width_dots: int,
    device: Path | None,
    dry_run: bool,
    verbose: bool,
) -> None:
    if extend_dots <= 0:
        return
    job = _build_extend_job(extend_dots, width_dots)
    _send_bytes(job, device, dry_run, verbose)
    if verbose:
        sys.stderr.write(f"[extend] {extend_dots} dots forward\n")


def _log_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return -1


def _run_watch(
    datapath: Path,
    statepath: Path | None,
    device: Path | None,
    width_dots: int,
    font: str,
    extend_dots: int,
    retract_dots: int,
    retract_cmd: str | None,
    no_separator: bool,
    dryness: int,
    max_job: int,
    verbose: bool,
    dry_run: bool,
    once: bool,
    poll_interval: float,
) -> None:
    # Restore offset from sidecar
    offset = 0
    if statepath is not None:
        try:
            offset = int(statepath.read_text().strip())
        except (FileNotFoundError, ValueError):
            offset = 0
        if verbose and offset:
            sys.stderr.write(f"[state] resume from offset {offset}\n")

    # Track whether we are in a write session
    in_session = False
    # Close-cooldown: if writer closes, wait this many seconds before ending session
    _CLOSE_COOLDOWN = 3.0
    _last_close: float = 0.0
    # Partial line buffer
    part: list[str] = []

    def _save_offset() -> None:
        if statepath is not None:
            statepath.write_text(str(offset))

    def _print_lines(lines: list[str], heading: bool = False) -> None:
        nonlocal pending_separator
        if not lines:
            return
        items: list[tuple[str, bool]] = [(ln, heading) for ln in lines]
        if pending_separator[0]:
            items = _sep_lines() + items
            pending_separator[0] = False
        while items:
            y = _START_Y
            batch: list[tuple[str, bool]] = []
            for text, is_h in items:
                if font == "mono":
                    cd = _CHAR_MONO_HEAD if is_h else _CHAR_MONO_BODY
                    s = _STEP_HEAD_MONO if is_h else _STEP_BODY_MONO
                else:
                    cd = _CHAR_SCALED
                    s = _STEP_HEAD_SCALED if is_h else _STEP_BODY_SCALED
                indent = 0
                for ch in _expand_tabs(text):
                    if ch == " ":
                        indent += cd
                    else:
                        break
                wrapped = _wrap_line(text.lstrip(" "), cd, width_dots, indent)
                needed = len(wrapped) * s
                if y + needed > max_job - _BOTTOM_Q and batch:
                    break
                y += needed
                batch.append((text, is_h))
            if not batch:
                batch = [items[0]]
                items = items[1:]
            else:
                items = items[len(batch):]
            ll = y + _BOTTOM_Q
            job = _build_zpl_job(batch, width_dots, font, ll)
            _send_bytes(job, device, dry_run, verbose)
            if verbose:
                sys.stderr.write(f"[print] {len(batch)} line(s), ll={ll}\n")

    def _print_text(text: str) -> None:
        nonlocal part
        # Combine with any partial line
        raw = "".join(part) + text
        part.clear()
        lines = raw.split("\n")
        # Last element is either empty (trailing \n) or a partial line
        if lines and lines[-1] == "":
            lines.pop()
        if lines and not raw.endswith("\n"):
            part.append(lines.pop())
        _print_lines([ln.rstrip("\r") for ln in lines])

    def _flush() -> None:
        nonlocal part
        if part:
            _print_lines([("".join(part)).rstrip("\r")])
            part.clear()

    def _read_new_content() -> str:
        nonlocal offset
        # Returns new text since offset; returns "" if none
        cur = _log_size(datapath)
        if cur < 0:
            return ""
        if cur <= offset:
            return ""
        try:
            with datapath.open("rb") as f:
                f.seek(offset)
                raw = f.read(cur - offset)
        except Exception:
            return ""
        offset = cur
        _save_offset()
        return raw.decode("utf-8", errors="replace")

    # Try to set up inotify
    inotify_state = _init_inotify()
    inotify_fd = None
    if inotify_state is not None:
        inotify_fd = inotify_state[0]
        _add_inotify_watch(inotify_state, str(datapath), IN_MODIFY | IN_CLOSE_WRITE)
        if verbose:
            sys.stderr.write(f"[inotify] watching {datapath}\n")
    elif verbose:
        sys.stderr.write("[inotify] unavailable, falling back to polling\n")

    def _is_new_session() -> bool:
        cur = _log_size(datapath)
        return cur < offset  # truncated / recreated

    def _on_new_session() -> None:
        nonlocal in_session
        if verbose:
            sys.stderr.write("[session] new write session\n")
        if retract_dots > 0:
            _send_retract(retract_dots, retract_cmd, device, dry_run, verbose)
        if not no_separator:
            pending_separator[0] = True
            if verbose:
                sys.stderr.write("[session] separator queued\n")
        in_session = True

    def _on_truncation() -> None:
        nonlocal offset
        if verbose:
            sys.stderr.write("[truncation] file truncated, resetting offset\n")
        offset = 0
        _save_offset()

    # Flag: prepend separator to next printed content
    pending_separator: list[bool] = [False]

    def _sep_lines() -> list[tuple[str, bool]]:
        ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        return [
            ("----------------", False),
            (ts, False),
            ("----------------", False),
        ]

    def _end_session_if_expired() -> None:
        nonlocal in_session, _last_close
        if not in_session:
            return
        if _last_close > 0 and (time.monotonic() - _last_close) >= _CLOSE_COOLDOWN:
            _send_extend(extend_dots, width_dots, device, dry_run, verbose)
            in_session = False
            _last_close = 0.0
            if verbose:
                sys.stderr.write("[close] cooldown expired, session ended\n")

    # Process any content already pending (non-blocking read) but reset offset
    # so we only print NEW content (what's already on disk is "old")
    # Actually, on start, offset already points to where we left off.
    # If file has grown since we last saved offset, we should print NOW.

    initial = _read_new_content()
    if initial:
        if _is_new_session():
            _on_truncation()
        if not in_session:
            _on_new_session()
        in_session = True
        if verbose:
            sys.stderr.write(f"[init] {len(initial)} bytes of pending content\n")
        _print_text(initial)

    if once:
        _flush()
        if in_session:
            _send_extend(extend_dots, width_dots, device, dry_run, verbose)
            if verbose:
                sys.stderr.write("[once] flushed and extended\n")
        return

    if in_session and _last_close > 0:
        if verbose:
            sys.stderr.write("[init] resuming session within cooldown\n")

    # Main event loop
    running = True

    def _handle_signal(sig, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    poll_iv = poll_interval

    while running:
        if inotify_fd is not None:
            # Wait with inotify
            try:
                r, _, _ = select.select([inotify_fd], [], [], poll_iv if not in_session else 60.0)
            except InterruptedError:
                if not running:
                    break
                continue

            if inotify_fd in r:
                buf = os.read(inotify_fd, 4096)
                if not buf:
                    continue
                # Parse events
                event_size = ctypes.sizeof(_STRUCT_ENTRY)
                pos = 0
                had_modify = False
                had_close_write = False
                while pos + event_size <= len(buf):
                    event = _STRUCT_ENTRY.from_buffer_copy(buf, pos)
                    pos += event_size + (event.len if hasattr(event, "len") else 0)
                    if event.mask & IN_MODIFY:
                        had_modify = True
                    if event.mask & IN_CLOSE_WRITE:
                        had_close_write = True

                if _is_new_session():
                    _flush()
                    _send_extend(extend_dots, width_dots, device, dry_run, verbose)
                    _on_truncation()
                    _read_new_content()
                    text = _read_new_content()
                    if text:
                        if not in_session:
                            _on_new_session()
                            in_session = True
                        _print_text(text)
                    continue

                if had_modify:
                    recently_closed = _last_close > 0 and (time.monotonic() - _last_close) < _CLOSE_COOLDOWN
                    if not in_session and not recently_closed:
                        _on_new_session()
                    elif recently_closed:
                        in_session = True
                    text = _read_new_content()
                    if text:
                        _print_text(text)

                if had_close_write:
                    _flush()
                    _last_close = time.monotonic()
                    if verbose:
                        sys.stderr.write("[close] cooldown started\n")
            else:
                # Timeout — check for cooldown expiry and truncation
                _end_session_if_expired()
                if _is_new_session() and not in_session:
                    _flush()
                    _send_extend(extend_dots, width_dots, device, dry_run, verbose)
                    _on_truncation()
                    _read_new_content()
                    text = _read_new_content()
                    if text:
                        if not in_session:
                            _on_new_session()
                            in_session = True
                        _print_text(text)
        else:
            # Polling mode
            time.sleep(poll_iv)
            if not running:
                break
            if _is_new_session():
                _flush()
                _send_extend(extend_dots, width_dots, device, dry_run, verbose)
                _on_truncation()
                _read_new_content()
                text = _read_new_content()
                if text:
                    if not in_session:
                        _on_new_session()
                        in_session = True
                    _print_text(text)
                continue

            if not in_session:
                cur = _log_size(datapath)
                if cur > offset:
                    _on_new_session()

            text = _read_new_content()
            if text:
                _print_text(text)
                # If size hasn't changed recently, consider write finished
                last_size = offset
                time.sleep(0.1)
                if _log_size(datapath) == last_size:
                    _flush()
                    _send_extend(extend_dots, width_dots, device, dry_run, verbose)
                    in_session = False
                    if verbose:
                        sys.stderr.write("[poll] idle, flushed and extended\n")

    if verbose:
        sys.stderr.write("[exit] stopping\n")


# ---------------------------------------------------------------------------
# Stdin mode
# ---------------------------------------------------------------------------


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
) -> None:
    """Read lines from stdin, wrap and print."""

    # Init setup
    init_job = _build_init_job(width_dots, dryness)
    _send_bytes(init_job, device, dry_run, verbose)
    if verbose:
        sys.stderr.write("[stdin] init sent\n")

    # Retract
    _send_retract(retract_dots, retract_cmd, device, dry_run, verbose)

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
            _send_bytes(job, device, dry_run, verbose)

    _IDLE_TIMEOUT = 5.0
    _MAX_BUFFER_LINES = 15

    # Tight ZPL margins for seamless tiling on continuous receipt
    _TIGHT_START_Y = 0
    _TIGHT_BOTTOM_Q = 4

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
        _send_extend(extend_dots, width_dots, device, dry_run, verbose)
    if verbose:
        sys.stderr.write("[stdin] EOF, extended\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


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
    ap = argparse.ArgumentParser(description="LogToHardCopy — live log to Zebra GK420d receipt printer")
    ap.add_argument("--file", type=str, default=None, help="Log file to watch (default: ./print.log)")
    ap.add_argument("-d", "--device", type=str, default=None, help="Raw device path (e.g. /dev/usb/lp0)")
    ap.add_argument("--dry-run", action="store_true", help="Print ZPL to stdout; send nothing")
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
    ap.add_argument("--no-separator", action="store_true", help="Skip session separator block")
    ap.add_argument("--state", type=str, default=None, help="Offset persistence file (default <log>.offset)")
    ap.add_argument("--darkness", type=int, default=15, help="^MD darkness value (default: 15)")
    ap.add_argument("--init-only", action="store_true", help="Send printer setup and exit")
    ap.add_argument("--once", action="store_true", help="Print existing unprinted content and exit")
    ap.add_argument("--stdin", action="store_true", help="Read from stdin (pipe mode) instead of watching a file")
    ap.add_argument("--max-job-length", type=int, default=_MAX_JOB,
                    help=f"Max dots per ZPL job before splitting (default: {_MAX_JOB})")
    ap.add_argument("--poll-interval", type=float, default=1.0,
                    help="Poll fallback interval in seconds (default: 1.0)")
    ap.add_argument("--verbose", action="store_true", help="Log watch events to stderr")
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
    elif not args.dry_run:
        device = _find_device()
    if not args.dry_run and device is None:
        print("No USB printer device found. Use --device PATH or check /dev/usb/lp*.", file=sys.stderr)
        print("Use --dry-run to print ZPL to stdout instead.", file=sys.stderr)
        sys.exit(1)

    width_dots = args.width_dots
    retract_dots = args.retract_dots if args.retract_dots is not None else args.extend_dots
    retract_cmd = args.retract_cmd  # None means best-effort default (empty)

    if args.init_only:
        job = _build_init_job(width_dots, args.darkness)
        _send_bytes(job, device, args.dry_run, args.verbose)
        return

    # Stdin mode: auto-detect when stdin is a pipe, or --stdin flag
    if args.stdin or not sys.stdin.isatty():
        if not args.stdin and args.file:
            pass  # --file explicitly given, skip stdin
        else:
            if args.verbose:
                sys.stderr.write("[stdin] pipe mode\n")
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
            )
            return

    datapath = Path(args.file if args.file else "print.log").expanduser().resolve()
    statepath = Path(args.state) if args.state else datapath.with_suffix(datapath.suffix + ".offset")

    # Send init setup
    init_job = _build_init_job(width_dots, args.darkness)
    _send_bytes(init_job, device, args.dry_run, args.verbose)
    if args.verbose:
        sys.stderr.write("[init] printer setup sent\n")

    _run_watch(
        datapath=datapath,
        statepath=statepath,
        device=device,
        width_dots=width_dots,
        font=args.font,
        extend_dots=args.extend_dots,
        retract_dots=retract_dots,
        retract_cmd=retract_cmd,
        no_separator=args.no_separator,
        dryness=args.darkness,
        max_job=args.max_job_length,
        verbose=args.verbose,
        dry_run=args.dry_run,
        once=args.once,
        poll_interval=args.poll_interval,
    )


if __name__ == "__main__":
    main()
