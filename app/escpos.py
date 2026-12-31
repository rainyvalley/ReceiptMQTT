"""ESC/POS emission for ZJ-58/ZJ-80-class thermal receipt printers.

Python port of the rastertozj CUPS filter logic (klirichek/zj-58, BSD-2-Clause),
so the deprecated PPD-based CUPS filter chain is not needed:
PDF -> Ghostscript pbmraw (1 bpp packed, black=1) -> this module ->
direct write to PRINTER_DEVICE.

Copyright (c) 2014, Aleksey N. Vinogradov. BSD-2-Clause; see LICENSE.zj-58.

The PPD options the C filter read (CashDrawer1Setting, CashDrawer2Setting,
BlankSpace, FeedDist, Cutting) are carried over as environment variables with
the same default values the stock zj58 PPD marked as default.
"""

import io
import os
import sys
import threading
from collections import namedtuple

import settings_store

ESC = 0x1B
GS = 0x1D

RASTER_START = bytes((GS, 0x76, 0x30, 0x00))
CASH_DRAWER = (bytes((ESC, 0x70, 0x00, 0x40, 0x50)),
               bytes((ESC, 0x70, 0x01, 0x40, 0x50)))

SKIPPED_BLANK_LINES = 24  # rastertozj.c skiplines(24) for blank bands
ENDPAGE_FEED = 0x18       # rastertozj.c skiplines(0x18) perFeedDist unit
MAX_BAND_LINES = 24       # ESC/POS raster band height from rastertozj.c

# Paper width -> (printable area in mm, raster dots at 203 dpi, bytes per
# raster row). The head cannot reach the paper edges, so the option that
# picks the paper also picks the print area: a "58 mm" roll prints 48 mm
# (384 dots) and an 80 mm roll prints 72 mm (576 dots).
PAPER_PROFILES = {
    48: (48, 384, 48),
    58: (48, 384, 48),
    80: (72, 576, 72),
}

# Immutable per-width view of a PAPER_PROFILES entry. A render takes one of
# these once and keeps using it, so a paper-width change from the panel (in
# the same process, on another thread) cannot alter a job that is already
# being laid out or rasterised.
PaperProfile = namedtuple(
    "PaperProfile", "width_mm print_area_mm width_px max_width_bytes")

# Guards the four paper globals below. Held briefly and never while a job is
# rendering, so a panel save cannot block on a slow printer.
_PROFILE_LOCK = threading.Lock()


def paper_profile(mm):
    """Immutable profile for one paper width (48, 58 or 80)."""
    if mm not in PAPER_PROFILES:
        raise ValueError(f"unsupported paper width {mm!r}")
    area, px, max_bytes = PAPER_PROFILES[mm]
    return PaperProfile(mm, area, px, max_bytes)


def current_paper_profile():
    """Snapshot the profile that is active right now.

    apply_paper_width() writes all four module globals under a lock; this
    returns them as one immutable value, so callers never see a half-applied
    switch (for example the new width with the old byte cap).
    """
    with _PROFILE_LOCK:
        return PaperProfile(PAPER_WIDTH_MM, PRINT_AREA_MM,
                            PAPER_WIDTH_PX, MAX_WIDTH_BYTES)


_WIDTH_WARN_LOCK = threading.Lock()
_WIDTH_WARNED = set()


def paper_width_mm(env=None):
    """PAPER_WIDTH_MM from the environment: 48 (default), 58 or 80."""
    raw = (os.environ if env is None else env).get("PAPER_WIDTH_MM", "").strip()
    if not raw:
        return 48
    try:
        mm = int(raw)
    except ValueError:
        mm = 0
    if mm not in PAPER_PROFILES:
        with _WIDTH_WARN_LOCK:
            first = raw not in _WIDTH_WARNED
            _WIDTH_WARNED.add(raw)
        if first:
            print(f"Ignoring invalid PAPER_WIDTH_MM={raw!r}; using 48 "
                  f"(allowed: 48, 58, 80)")
        return 48
    return mm


def apply_paper_width(mm):
    """Make one paper profile active (startup and panel changes use this).

    The switch is atomic for readers of current_paper_profile(); a job that
    already snapshotted its profile keeps rendering on the old paper.
    """
    global PAPER_WIDTH_MM, PRINT_AREA_MM, PAPER_WIDTH_PX, MAX_WIDTH_BYTES
    profile = paper_profile(mm)
    with _PROFILE_LOCK:
        PAPER_WIDTH_MM = profile.width_mm
        PRINT_AREA_MM = profile.print_area_mm
        PAPER_WIDTH_PX = profile.width_px
        MAX_WIDTH_BYTES = profile.max_width_bytes


PAPER_WIDTH_MM = paper_width_mm()
apply_paper_width(PAPER_WIDTH_MM)


class EscposSettings:
    """Job options, mirroring rastertozj.c struct settings_ and PPD defaults.

    PPD defaults: FeedDist=2feed9mm -> 2; BlankSpace=1NoPrint;
    Cutting=1CutAtTheEndOfPage; cash drawers disabled (0).
    """

    def __init__(self, cash_drawer1=0, cash_drawer2=0, blank_space=1,
                 feed_dist=2, cutting=1, extra_feed_mm=0):
        self.cash_drawer1 = cash_drawer1
        self.cash_drawer2 = cash_drawer2
        self.blank_space = blank_space
        self.feed_dist = feed_dist
        self.cutting = cutting
        self.extra_feed_mm = extra_feed_mm

    @classmethod
    def from_env(cls, env=None):
        env = env if env is not None else os.environ

        def int_env(name, default):
            return settings_store.env_int(name, default, env=env,
                                          stream=sys.stderr)

        return cls(int_env("CASH_DRAWER1", 0), int_env("CASH_DRAWER2", 0),
                   int_env("BLANK_SPACE", 1), int_env("FEED_DIST", 2),
                   int_env("CUTTING", 1), int_env("EXTRA_FEED_MM", 0))


def raster_header(width_bytes, height_lines):
    """GS v 0 0 followed by little-endian xDim (bytes) and yDim (lines)."""
    return (RASTER_START
            + bytes((width_bytes & 0xFF, (width_bytes >> 8) & 0xFF,
                     height_lines & 0xFF, (height_lines >> 8) & 0xFF)))


def skiplines(size):
    """ESC J n: flush the print buffer, then feed n pixel lines."""
    return bytes((ESC, 0x4A, size & 0xFF))


# Vertical motion unit of ESC J at the printer's print resolution.
FEED_DPI = 203


def feed_lines(mm):
    """ESC J commands for a feed length in mm (255 lines per command)."""
    lines = int(round(mm * FEED_DPI / 25.4))
    out = bytearray()
    while lines > 0:
        step = min(lines, 255)
        out += skiplines(step)
        lines -= step
    return bytes(out)


def read_pbm_header(stream):
    """Read the P4 magic, then the whitespace-separated width/height line.

    Handles comment lines (starting with #) per the PBM spec.
    """
    signature = stream.read(2)
    if signature != b"P4":
        raise ValueError(f"unsupported PBM signature: {signature!r}")
    fields = []
    while len(fields) < 2:
        line = stream.readline()
        if not line:
            raise ValueError("truncated PBM header")
        content = line.split(b"#")[0]   # anything from '#' onward is comment
        for token in content.split():
            fields.append(int(token))
        if len(fields) >= 2:
            # width and height may share one line; the height token ends the
            # header and the very next byte starts pixel data.
            remainder = content.split(maxsplit=2)
            if len(remainder) == 3:
                extra = remainder[2]
                if extra.strip():
                    raise ValueError("PBM height tokens must end the header line")
            break
    try:
        width, height = fields[0], fields[1]
    except IndexError:
        raise ValueError("incomplete PBM header") from None
    return width, height


def read_pbm_page(stream):
    """Parse one P4 PBM page; returns (width, height, packed rows or None).

    Rows are padded to byte boundaries exactly as ESC/POS raster rows of the
    same width are, so banding can consume them without repacking.
    """
    width, height = read_pbm_header(stream)
    row_bytes = (width + 7) // 8
    data = stream.read(row_bytes * height)
    if len(data) < row_bytes * height:
        raise ValueError("truncated PBM pixel data")
    rows = [data[i * row_bytes:(i + 1) * row_bytes] for i in range(height)]
    return width, height, rows


def rasterize_rows(rows, settings, profile=None):
    """Band a raster page into ESC/POS, ported from rastertozj.c main loop.

    profile is the paper profile the caller snapshotted for this job. When
    it is omitted the active profile is read once at entry; callers that
    rasterise several pages must pass the same value to every page.

    Fully blank rows are skipped (ESC J per blank row, chunked at
    SKIPPED_BLANK_LINES; trailing blank rows are printed out only when
    blank_space == 0); printed bands flush with ESC J 0. Page-End feeds
    feed_dist x ESC J 0x18, then the extra feed length, then per-page cutting
    when cutting == 1.
    """
    if profile is None:
        profile = current_paper_profile()
    out = bytearray()
    total = len(rows)
    row_bytes = len(rows[0]) if rows else 0
    width_bytes = min(row_bytes, profile.max_width_bytes)

    y = 0
    zero_rows = 0
    while y < total:
        rest = total - y
        if rest > MAX_BAND_LINES:
            rest = MAX_BAND_LINES
        y += rest

        band = bytearray(width_bytes * rest)
        for j in range(rest):
            band[j * width_bytes:(j + 1) * width_bytes] = rows[y - rest + j][:width_bytes]

        if not any(band):
            zero_rows += rest
            continue

        while zero_rows > 0:
            step = min(zero_rows, SKIPPED_BLANK_LINES)
            out += skiplines(step)
            zero_rows -= step

        out += raster_header(width_bytes, rest)
        out += band
        out += skiplines(0)

    if not settings.blank_space:
        while zero_rows > 0:
            step = min(zero_rows, SKIPPED_BLANK_LINES)
            out += skiplines(step)
            zero_rows -= step

    for _ in range(settings.feed_dist):
        out += skiplines(ENDPAGE_FEED)
    out += feed_lines(settings.extra_feed_mm)
    if settings.cutting == 1:
        out += bytes((ESC, 0x69))
    return bytes(out)


def job_setup(settings):
    """ESC/POS preamble: cash drawers before print, then ESC @ reset."""
    out = bytearray()
    if settings.cash_drawer1 == 1:
        out += CASH_DRAWER[0]
    if settings.cash_drawer2 == 1:
        out += CASH_DRAWER[1]
    out += bytes((ESC, 0x40))
    return bytes(out)


def job_finish(settings):
    """ESC/POS trailer: job-end cut, drawers after print, ESC @ reset."""
    out = bytearray()
    if settings.cutting == 2:
        out += bytes((ESC, 0x69))
    if settings.cash_drawer1 == 2:
        out += CASH_DRAWER[0]
    if settings.cash_drawer2 == 2:
        out += CASH_DRAWER[1]
    out += bytes((ESC, 0x40))
    return bytes(out)


def render_all(input_bytes, settings, profile=None):
    """Complete ESC/POS job for one or more concatenated PBM pages.

    The paper profile is snapshotted once here and used for every page, so a
    panel width change between pages cannot mix widths inside one job.
    """
    if profile is None:
        profile = current_paper_profile()
    stream = io.BytesIO(input_bytes)
    out = bytearray()
    out += job_setup(settings)
    pages = 0
    # read_pbm_page consumes exactly one page per call until EOF; a trailing
    # parse failure after at least one page is trailing whitespace, not fatal.
    while True:
        try:
            _, _, rows = read_pbm_page(stream)
        except ValueError as exc:
            if pages > 0 and "unsupported PBM signature" in str(exc):
                break
            raise
        pages += 1
        out += rasterize_rows(rows, settings, profile)
    out += job_finish(settings)
    return bytes(out), pages


def selftest_pbm(width=384, height=480):
    """Deterministic border + diagonal pattern for regression testing."""
    row_bytes = (width + 7) // 8
    rows = bytearray()
    for y in range(height):
        row = bytearray(row_bytes)
        if y in (0, height - 1):
            for i in range(row_bytes):
                row[i] = 0xFF
        else:
            row[0] |= 0x80
            row[row_bytes - 1] |= 0x01
            col = (y * (width - 1)) // height
            row[col // 8] |= 0x80 >> (col % 8)
        rows += row
    return b"P4\n%d %d\n" % (width, height) + bytes(rows)


def main():
    """CLI: read PBM from stdin or a file argument, write ESC/POS to stdout.

    --selftest emits a known pattern instead of reading input.
    """
    if "--selftest" in sys.argv:
        input_bytes = selftest_pbm()
        settings = EscposSettings()
    else:
        if len(sys.argv) > 1:
            with open(sys.argv[1], "rb") as fh:
                input_bytes = fh.read()
        else:
            input_bytes = sys.stdin.buffer.read()
        settings = EscposSettings.from_env()

    out, _pages = render_all(input_bytes, settings)
    sys.stdout.buffer.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())