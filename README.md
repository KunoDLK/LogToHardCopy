# LogToHardCopy

![demo receipt](demo.jpeg)

```
{ echo "\$ git log --oneline"; git log --oneline; } | python3 log_to_hardcopy.py
```

Pipe text to a Zebra GK420d receipt printer — every line prints live as it
arrives, with automatic batching and a tear-off tail.

```
tail -f /var/log/app.log | python3 log_to_hardcopy.py
docker logs -f myapp | python3 log_to_hardcopy.py
echo "hello" | python3 log_to_hardcopy.py
```

## Hardware

- **Printer:** Zebra GK420d (direct thermal, 203 dpi)
- **Media:** 56 mm continuous receipt roll
- **Connect:** raw USB (`/dev/usb/lp0`, auto-detected); Linux only

## Quick start

```bash
# Print a test line
echo "hello world" | python3 log_to_hardcopy.py

# Follow a log file
tail -f app.log | python3 log_to_hardcopy.py --verbose

# Docker container logs to paper
docker logs -f myapp 2>&1 | python3 log_to_hardcopy.py
```

## How it works

### Pipe mode (default)

When stdin is piped in, the script reads lines as they arrive. Lines are
buffered and printed in batches — flushing when either condition is met:

- **Idle timeout (5 s):** no new line arrives for 5 seconds
- **Buffer limit (15 lines):** 15 lines accumulate

Each batch is one ZPL job. At EOF a tail is extended for tear-off.

### File watch mode (`--file`)

Watches a log file via inotify (ctypes, zero-dependency) with polling fallback.
New content is printed as it's written. Offset is persisted in a sidecar
`.offset` file so restarts resume where they left off.

### Printer behavior

Consecutive ZPL jobs tile seamlessly on continuous media. The printer's native
backfeed and tear-off handle positioning — no manual retract or `^XB`
suppression. An explicit extend job with a dummy field forces the final
forward feed.

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--file PATH` | — | Watch a log file instead of stdin |
| `-d, --device PATH` | auto | Raw USB device (e.g. `/dev/usb/lp0`) |
| `--dry-run` | off | Print ZPL to stdout, don't send to printer |
| `--stdin` | auto | Force pipe mode |
| `--extend-dots N` | 32 | Forward feed at EOF for tear-off (dots) |
| `--width-dots N` | 447 | Print width in dots |
| `--font mono\|scaled` | mono | Bitmap fonts F/D or proportional Font 0 |
| `--darkness N` | 15 | Print darkness (`~SD`) |
| `--retract-dots N` | 0 | Reverse-feed on new session (needs `--retract-cmd`) |
| `--retract-cmd RAW` | — | Raw byte sequence for reverse feed (`{n}` = dots) |
| `--no-separator` | off | Skip session separator in file-watch mode |
| `--state PATH` | auto | Offset persistence sidecar |
| `--init-only` | — | Send printer setup and exit |
| `--once` | — | Print unprinted content from watched file and exit |
| `--max-job-length N` | 7919 | Max dots per ZPL job before splitting |
| `--poll-interval S` | 1.0 | Fallback poll interval for file watch |
| `--verbose` | off | Log events to stderr |
| `--printers` | — | List USB printer devices and exit |

## Examples

```bash
# Build output to paper
npm run build 2>&1 | python3 log_to_hardcopy.py

# CI failure trail
make test 2>&1 | python3 log_to_hardcopy.py --font scaled

# Live server log, no extend at end
tail -f /var/log/nginx/access.log | python3 log_to_hardcopy.py --extend-dots 0

# Dry-run: see ZPL without printing
echo "test" | python3 log_to_hardcopy.py --dry-run

# Explicit device
echo "test" | python3 log_to_hardcopy.py -d /dev/usb/lp0
```

## Files

| File | Purpose |
|------|---------|
| `log_to_hardcopy.py` | Main script |
| `zebra_printer.py` | Raw USB connector (shared with Zebra-Moving-Lables) |
| `requirements.txt` | `pywin32` (Windows only; Linux needs nothing) |

## ZPL details

Jobs use `\r\n` line endings, `^MNN` continuous mode, and `^LL`-based label
lengths. Fonts are Zebra bitmap F (headings, 26×13) and D (body, 18×10) by
default. Lines wrap at the printable width with an 8-dot continuation indent.
An underscore dummy field on the extend job triggers paper advance (ZPL
requires at least one `^FO…^FS` to process the label).
