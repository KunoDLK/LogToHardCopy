# LogToHardCopy

Print a live `print.log` file to a Zebra GK420d on **continuous receipt paper**
over **raw USB** (Linux `/dev/usb/lp*`, or a Windows RAW queue). New log content
is word-wrapped and printed to the roll as it is written, so the log becomes a
rippable hard copy. The roll is treated as **one continuous receipt**: paper is
extended on close so it can be torn, then retracted on the next open so new
content resumes on the same strip like a single continuous print job.

## Hardware / media

- **Printer:** ZDesigner GK420d (direct thermal, 203 dpi / 8 dots per mm).
- **Media:** continuous receipt roll, ~56 mm wide (same roll as the "EPL
  receipt" in the `Zebra-Moving-Lables` repo). 56 mm ≈ 447 dots at 203 dpi.
- **Transport:** raw bytes to the USB printer device (Linux: `/dev/usb/lp0`,
  auto-detected as `/dev/usb/lp*`; Windows: win32print RAW queue).
- **Max per-format print length:** 39" / 991 mm in ZPL page mode. Any print
  burst that would exceed this is split into multiple tiled jobs.

## Behaviour

### Printer setup (server start)
On startup the script resolves the printer/device and sends an init job that
configures the printer for this media:

- Continuous media mode (`^MNN`)
- Media width in dots (`^PW447`)
- Media type / darkness (`^MTD`, `^MD<darkness>`)
- UTF-8 charset (`^CI28`)

`--init-only` sends only the setup and exits.

### Watching `print.log`
The script watches a log file (default `print.log` next to the script,
overridable with `--file`) using **inotify** (zero-dependency via `ctypes`;
falls back to polling when inotify is unavailable).

| Event | Action |
|---|---|
| New bytes written (`IN_MODIFY`) | Read the file from the persisted offset, buffer partial lines, word-wrap completed lines, and print them as one ZPL batch. |
| Writer closed the file (`IN_CLOSE_WRITE`) | Flush the buffered partial line, print it, then **extend** the paper (forward feed) so it can be ripped off. |
| File recreated / truncated | If size < offset, reset the offset to 0 and continue printing on the same roll. |
| New write session starts | **Retract** the paper (reverse-feed the previously extended tail back in), then print the session separator (unless `--no-separator`). |

### Session separator
At the start of each new write session the script prints a small block
(disabled with `--no-separator`):

```
----------------
<start timestamp>
----------------
```

### Offset persistence
The byte offset into the log where printing stopped is persisted to a sidecar
state file (default `<log>.offset`, or `--state PATH`). If the script is
restarted, it resumes from the saved offset instead of reprinting old content.
Only the new content after the offset pointer is printed.

### Retract / extend
- **Extend on close** (`--extend-dots`, default ~150 dots ≈ 19 mm): feed the
  paper forward after the last line so there is a blank tail to grab and tear.
- **Retract on open** (`--retract-dots`, default = extend amount): reverse-feed
  the tail back in so the next content resumes on the same strip. The exact
  reverse-feed byte sequence is hardware-dependent and tunable via
  `--retract-cmd`; use `--retract-dots 0` to disable (resume at current
  position, leaving the previous tail as a small gap).
- The seam is approximate: it depends on how the tail was torn at the tear bar.

## Orientation

Text is printed **upside down** relative to looking straight at the printer
(180° rotation, `^POI` format level / `^FW I` per field). Content prints in
chronological order:

- The **start** of the new content (right after the current offset pointer) is
  at the **top** of the print job (printed first, furthest out on the roll).
- The **EOF / end of the request** is at the **end** of the print job (printed
  last, most freshly, nearest the printer).

So the most recent line in the log is always the one nearest the printer end.
When the strip is torn off and turned 180°, it reads top-to-bottom with the
newest line at the bottom.

## Styling / media data (pulled from `print_epl_receipt.py`)

The layout constants come from the working "EPL receipt" script in
`Zebra-Moving-Lables` — same printer, same continuous paper:

| Constant | Value | Use |
|---|---|---|
| `_WIDTH_DOTS_56MM` | `int(round(56 * 203 / 25.4))` = 447 | default `--width-dots` |
| `_X0` | 24 | left origin for body lines |
| `_TAB_DX` | 20 | indent step |
| `_RIGHT_MARGIN_DOTS` | 16 | printable-width margin |
| `_WRAP_CONTINUATION_DX` | 8 | wrapped continuation indent |
| `_CHAR_DOTS_MONO_HEAD` | 14 | wrap width for Font F |
| `_CHAR_DOTS_MONO_BODY` | 13 | wrap width for Font D |
| `_CHAR_DOTS_SCALED` | 12 | wrap width for scaled font |
| `_LINE_STEP_HEAD_MONO` | 34 | vertical step, Font F |
| `_LINE_STEP_BODY_MONO` | 24 | vertical step, Font D |
| `_LINE_STEP_HEAD_SCALED` | 32 | vertical step, scaled head |
| `_LINE_STEP_BODY_SCALED` | 26 | vertical step, scaled body |
| `_BOTTOM_Q_MARGIN` | 36 | `^LL` bottom margin per job |
| start y | 22 | first field baseline |

- **Mono (default):** headings `^AFN,26,13` (Font F, 26×13), body `^ADN,18,10`
  (Font D, 18×10).
- **Scaled (`--font scaled`):** Font 0 `^A0N,h,w` with `h = 32` (head) / `26`
  (body) and `w = max(18, h - 6)`.
- Long lines wrap to the printable width at the current indent; continuation
  lines are indented 8 dots (same as the receipt).
- Field escaping: `^` → `^^`, `~` → `~~` (ZPL `^FD` escape), plus an ASCII-safe
  transform.

### ZPL job skeleton (per batch)
```
^XA
^MNN
^MTD
^PW<width>
^LL<ll>          ; ll = content_end_y + bottom margin
^LH0,0
^CI28
<180° orientation>
^FO x,y <font> ^FD<text> ^FS    ; one per wrapped line
^PQ1,0,1,Y
^XZ
```
Each batch is its own continuous-media job; on continuous stock jobs tile
directly at the head, so consecutive batches look like one continuous print.

## Command line

```text
python log_to_hardcopy.py                          # watch ./print.log
python log_to_hardcopy.py --file /var/log/app.log  # watch another file
somecmd 2>&1 | python log_to_hardcopy.py           # stdin: wrap+print, extend at EOF
python log_to_hardcopy.py -d /dev/usb/lp0 --file x # explicit raw USB device
python log_to_hardcopy.py --dry-run                # emit ZPL to stdout, no hardware
python log_to_hardcopy.py --printers               # list printers, exit
```

| Flag | Meaning |
|---|---|
| `--file PATH` | Log file to watch (default `print.log`). |
| `-p / --printer NAME` | Windows printer name (default printer if omitted). |
| `-d / --device PATH` | Raw device file (Linux, e.g. `/dev/usb/lp0`). |
| `--printers` | List printers and exit. |
| `--dry-run` | Write generated ZPL to stdout; send nothing. |
| `--width-dots N` | Print width in dots (default 447 = 56 mm @ 203 dpi). |
| `--font mono\|scaled` | Mono bitmap (F/D) or proportional Font 0. |
| `--extend-dots N` | Forward feed on close, for tearing (default ~150). |
| `--retract-dots N` | Reverse-feed on open (default = extend amount). |
| `--retract-cmd RAW` | Override the exact reverse-feed byte sequence. |
| `--no-separator` | Skip the session separator block. |
| `--state PATH` | Offset persistence file (default `<log>.offset`). |
| `--darkness N` | `^MD` darkness value for the init job. |
| `--init-only` | Send printer setup and exit. |
| `--once` | Print existing unprinted content and exit (no watch). |
| `--max-job-length N` | Max dots per ZPL job before splitting (default ~39" = 7919). |
| `--poll-interval S` | Poll fallback interval when inotify is unavailable. |
| `--verbose` | Log watch events / printed line counts to stderr. |

## Piping

Anything that can write text to a file can drive it:

```bash
# program logs to a file, script prints it live
myapp > print.log 2>&1 &
python log_to_hardcopy.py --file print.log

# or pipe directly to the script (prints, then extends a tail at EOF)
tail -f app.log | python log_to_hardcopy.py
```

## Files

| File | Role |
|---|---|
| `log_to_hardcopy.py` | Main daemon / CLI (watch, wrap, print, retract, extend). |
| `zebra_printer.py` | Shared raw-USB / win32print connector (copied from `Zebra-Moving-Lables`). |
| `requirements.txt` | `pywin32` (Windows printing only; Linux raw USB needs nothing). |
| `README.md` | This document. |

## Open items to verify on hardware

1. **Reverse-feed (retract):** the GK420d spec sheet does not document reverse
   feed. The default `--retract-cmd` is a best-effort sequence that must be
   confirmed on the actual printer; tune via `--retract-cmd` / `--retract-dots`,
   or disable with `--retract-dots 0`.
2. **Orientation:** confirm `^POI` (or per-field `^FW I`) gives the desired
   upside-down result on the printer before locking it in.
3. **Seam precision:** resume alignment depends on how the tail was torn.
