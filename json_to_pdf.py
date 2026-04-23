#!/usr/bin/env python3
"""Render a measurement-extraction result.json into a simple per-room PDF report.

Usage:
    python json_to_pdf.py path/to/result.json [-o output.pdf]

Layout:
  1. Room summary table: one row per room (width / depth / area / ceiling height)
  2. Per-room cards: room name + every measurement tagged to that room
  3. Doors section: door schedule (D101, D102, …)
  4. Windows section: window measurements pulled from keynotes/tags
"""
import argparse
import json
import pathlib
import re
from collections import OrderedDict, defaultdict

from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    PageBreak,
    KeepTogether,
)

ROOM_WORDS = (
    "room", "washroom", "exam", "dispensary", "reception", "waiting",
    "lobby", "kitchen", "living", "corridor", "pre-test", "pretest",
    "optical", "office", "hall", "storage", "vestibule",
)

# Tags that look "room-ish" by word but aren't actual rooms — exclude these.
NOT_ROOM = re.compile(
    r"^(ACT|GB|GWB|W\d|L-\d|S-\d|WC|LAV|LAVS|FD|TM-|BARE|EX\.|SAN|DHW|DCW|CG|"
    r"ELECTRIC|BRANCH|FULL RADIUS|SPLITTER|DIFFUSER|DUCT|WALLFIN|PIPE|HEAT(?:ING)?|"
    r"FAN POWERED|V\.A\.V\.|FLEXIBLE|COLD|LINEAR|KEYNOTE|REVISION|"
    r"DISPLAY|RECEPTION DESK|DISPENSARY DESK|DISPENSARY STANDING|TEMPERATURE|"
    r"TRANSFORMATION|TRUNK|GRID|ORIGINAL|SINGLE|NOTE:|DOOR TYPE|DOOR\b)",
    re.I,
)

DOOR_TAG = re.compile(r"^D\d+\b", re.I)
WINDOW_FEATURE = re.compile(r"window", re.I)
FINISH_PATTERN = re.compile(
    r"paint|finish|colou?r|sheen|coat|primer|stain|brand|"
    r"sherwin|benjamin\s*moore|dulux|behr|para|cloverdale|latex|acrylic|enamel|"
    r"eggshell|semi[-\s]?gloss|satin|matte|flat\b|gloss|pearl|velvet|"
    r"gypsum.*finish|level\s*[345]\b|wallpaper|accent wall",
    re.I,
)


def _is_proposed(view: str) -> bool:
    """Keep a measurement if its view relates to the proposed/final scope.
    Explicit 'Proposed' wins. Pure demolition/existing views are dropped.
    Generic detail/schedule views (door schedule, wall types, keynotes, details,
    revisions, etc.) are kept since they describe the final construction."""
    v = (view or "").lower()
    if "proposed" in v:
        return True
    if "demolition" in v:
        return False
    if "demo plan" in v:
        return False
    return True


def _filter_pages(pages):
    """Return pages with each measurement list pruned to proposed-scope items only."""
    filtered = []
    for pg in pages:
        ex = pg.get("extraction") or {}
        ms = ex.get("measurements") or []
        keep = [m for m in ms if _is_proposed(m.get("view_or_location") or "")]
        new_pg = dict(pg)
        new_ex = dict(ex)
        new_ex["measurements"] = keep
        new_pg["extraction"] = new_ex
        filtered.append(new_pg)
    return filtered


def _style(name, **kw):
    base = getSampleStyleSheet()["BodyText"]
    return ParagraphStyle(name=name, parent=base, **kw)


def _clean(s, n=80):
    if s is None:
        return ""
    s = str(s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _table(rows, col_widths=None, small=True, highlight_first_col=False):
    t = Table(rows, colWidths=col_widths, repeatRows=1)
    fs = 9 if small else 10
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), fs),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d1d5db")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    if highlight_first_col:
        style.append(("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"))
        style.append(("BACKGROUND", (0, 1), (0, -1), colors.HexColor("#eef2ff")))
    t.setStyle(TableStyle(style))
    return t


# ─────────────────────────────────────────────────────────────
#  Room grouping
# ─────────────────────────────────────────────────────────────

NUMBER_SUFFIX = re.compile(r"\s+(\d{2,4})\s*$")
TRAILING_RM = re.compile(r"\s+R[Mm]\.?\s*$")


def _is_room_tag(tag: str) -> bool:
    if not tag:
        return False
    if NOT_ROOM.match(tag.strip()):
        return False
    low = tag.lower()
    return any(w in low for w in ROOM_WORDS)


def _canonical_room_key(tag: str):
    """Return (canonical_key, display_name) for a room tag.
    Rooms with a numeric suffix keep it; 'Dispensary' and 'Dispensary RM' merge."""
    raw = tag.strip()
    # Peel a trailing room number first ("Exam RM 104")
    num_match = NUMBER_SUFFIX.search(raw)
    number = num_match.group(1) if num_match else ""
    base = NUMBER_SUFFIX.sub("", raw)
    # Strip trailing "RM"/"Rm" on the base
    base = TRAILING_RM.sub("", base).strip()
    base_key = base.lower()
    key = base_key + ("|" + number if number else "")
    display = (base + (" " + number if number else "")).strip()
    # Title-case common all-caps names (but keep numbers)
    if display.isupper():
        display = display.title()
    return key, display


def _group_rooms(pages):
    """{canonical_key: {'name': display, 'entries': [(pg, meas), ...]}}"""
    rooms = OrderedDict()
    for pg in pages:
        for m in (pg.get("extraction") or {}).get("measurements", []) or []:
            tag = (m.get("component_or_tag") or "").strip()
            if not _is_room_tag(tag):
                continue
            key, display = _canonical_room_key(tag)
            if key not in rooms:
                rooms[key] = {"name": display, "entries": []}
            rooms[key]["entries"].append((pg["page_number"], m))
    return rooms


# ─────────────────────────────────────────────────────────────
#  Distilling the headline numbers per room
# ─────────────────────────────────────────────────────────────

def _combine_value(m):
    v = _clean(m.get("value"), 30)
    u = _clean(m.get("unit"), 10)
    if u and u not in v:
        return f"{v} {u}".strip()
    return v


def _pick_first(entries, *keywords, measurement_type=None):
    """Return first measurement from entries whose feature matches any keyword."""
    for pg_num, m in entries:
        f = (m.get("feature") or "").lower()
        mt = (m.get("measurement_type") or "").lower()
        if measurement_type and mt != measurement_type.lower():
            continue
        if any(k in f for k in keywords):
            return _combine_value(m)
    return ""


def _room_summary(room_entries):
    """Extract headline dims for the summary table."""
    width = _pick_first(room_entries, "width") or ""
    # "depth" or "length" (some rooms use "length")
    depth = _pick_first(room_entries, "depth", "length") or ""
    area = _pick_first(room_entries, "area", measurement_type="area") or ""
    ceiling = _pick_first(room_entries, "ceiling")
    return width, depth, area, ceiling


def _global_ceiling(pages):
    """If every room has 9'-0" ceilings per notes, grab that as a fallback."""
    for pg in pages:
        for m in (pg.get("extraction") or {}).get("measurements", []) or []:
            f = (m.get("feature") or "").lower()
            if "ceiling height" in f:
                return _combine_value(m)
    return ""


def _doors(pages):
    """Door schedule entries (component_or_tag like D101, D102, …)."""
    doors = defaultdict(list)
    for pg in pages:
        for m in (pg.get("extraction") or {}).get("measurements", []) or []:
            tag = (m.get("component_or_tag") or "").strip()
            if DOOR_TAG.match(tag):
                doors[tag].append((pg["page_number"], m))
    return doors


def _windows(pages):
    """Any measurement whose feature mentions 'window'."""
    out = []
    for pg in pages:
        for m in (pg.get("extraction") or {}).get("measurements", []) or []:
            if WINDOW_FEATURE.search(m.get("feature") or ""):
                out.append((pg["page_number"], m))
    return out


def _finishes(pages):
    """Any measurement that mentions paint/finish/colour/sheen/brand/coats anywhere."""
    out = []
    for pg in pages:
        for m in (pg.get("extraction") or {}).get("measurements", []) or []:
            blob = " | ".join(
                str(m.get(k) or "")
                for k in ("feature", "component_or_tag", "view_or_location",
                          "notes", "modifier", "value", "measurement_type")
            )
            if FINISH_PATTERN.search(blob):
                out.append((pg["page_number"], m))
    return out


# ─────────────────────────────────────────────────────────────
#  PDF build
# ─────────────────────────────────────────────────────────────

def build_pdf(json_path: pathlib.Path, out_path: pathlib.Path, all_views: bool = False):
    data = json.loads(json_path.read_text())
    totals = data.get("document_totals", {})
    raw_pages = data.get("pages", [])
    pages = raw_pages if all_views else _filter_pages(raw_pages)
    kept = sum(len((p.get("extraction") or {}).get("measurements") or []) for p in pages)
    total = sum(len((p.get("extraction") or {}).get("measurements") or []) for p in raw_pages)

    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=LETTER,
        leftMargin=0.55 * inch, rightMargin=0.55 * inch,
        topMargin=0.65 * inch, bottomMargin=0.55 * inch,
        title=f"Rooms — {totals.get('file_name','')}",
    )

    title_s = _style("title", fontSize=18, leading=22, spaceAfter=10, textColor=colors.HexColor("#111827"))
    h2_s = _style("h2", fontSize=14, leading=18, spaceBefore=14, spaceAfter=8, textColor=colors.HexColor("#1f2937"))
    h3_s = _style("h3", fontSize=12, leading=16, spaceBefore=10, spaceAfter=4, textColor=colors.HexColor("#1f2937"))
    meta_s = _style("meta", fontSize=10, leading=14, textColor=colors.HexColor("#4b5563"))

    story = []
    story.append(Paragraph("Room Measurement Report", title_s))
    story.append(Paragraph(f"<b>File:</b> {totals.get('file_name','')}", meta_s))
    scope = "all views" if all_views else "proposed/final scope only"
    story.append(Paragraph(
        f"<b>Pages:</b> {totals.get('pages_processed','—')}   "
        f"<b>Measurements shown:</b> {kept} of {total} "
        f"<b>(scope:</b> {scope}<b>)</b>", meta_s))
    story.append(Spacer(1, 14))

    # ── 1. Summary table ──
    rooms = _group_rooms(pages)
    fallback_ceiling = _global_ceiling(pages)

    if rooms:
        story.append(Paragraph("Room summary", h2_s))
        header = ["Room", "Width", "Depth / Length", "Area", "Ceiling height"]
        rows = [header]
        for info in rooms.values():
            w, d, a, c = _room_summary(info["entries"])
            if not c:
                c = fallback_ceiling
            rows.append([info["name"], w or "—", d or "—", a or "—", c or "—"])
        story.append(_table(rows,
                            col_widths=[2.3 * inch, 1.2 * inch, 1.5 * inch, 1.0 * inch, 1.3 * inch],
                            highlight_first_col=True))
        story.append(Spacer(1, 10))
        story.append(Paragraph(
            "“Depth / Length” uses whichever label the drawing used. Blank values mean the "
            "drawing didn’t call that dimension out explicitly for that room.", meta_s))
        story.append(PageBreak())

        # ── 2. One card per room ──
        story.append(Paragraph("Per-room detail", h2_s))
        for info in rooms.values():
            header = ["Pg", "Type", "Feature", "Value", "View / Location"]
            body = [header]
            for pg_num, m in info["entries"]:
                body.append([
                    str(pg_num),
                    _clean(m.get("measurement_type"), 12),
                    _clean(m.get("feature"), 38),
                    _combine_value(m),
                    _clean(m.get("view_or_location"), 28),
                ])
            story.append(KeepTogether([
                Paragraph(info["name"], h3_s),
                _table(body, col_widths=[0.35 * inch, 0.8 * inch, 2.5 * inch, 1.3 * inch, 2.1 * inch]),
                Spacer(1, 8),
            ]))
    else:
        story.append(Paragraph("No rooms could be identified by tag.", meta_s))

    story.append(PageBreak())

    # ── 3. Doors ──
    doors = _doors(pages)
    story.append(Paragraph("Doors", h2_s))
    if doors:
        header = ["Tag", "Width", "Height", "Thickness", "Page"]
        rows = [header]
        for tag, entries in sorted(doors.items()):
            w = _pick_first(entries, "width") or "—"
            h = _pick_first(entries, "height") or "—"
            th = _pick_first(entries, "thickness") or "—"
            pages_seen = ", ".join(str(n) for n, _ in entries)
            rows.append([tag, w, h, th, pages_seen])
        story.append(_table(rows,
                            col_widths=[1.0 * inch, 1.2 * inch, 1.2 * inch, 1.2 * inch, 1.0 * inch],
                            highlight_first_col=True))
    else:
        story.append(Paragraph("No door schedule entries were detected.", meta_s))

    story.append(Spacer(1, 14))

    # ── 4. Windows ──
    windows = _windows(pages)
    story.append(Paragraph("Windows", h2_s))
    if windows:
        header = ["Pg", "Feature", "Value", "Tag", "View / Location"]
        rows = [header]
        for pg_num, m in windows:
            rows.append([
                str(pg_num),
                _clean(m.get("feature"), 36),
                _combine_value(m),
                _clean(m.get("component_or_tag"), 18),
                _clean(m.get("view_or_location"), 28),
            ])
        story.append(_table(rows, col_widths=[0.35 * inch, 2.6 * inch, 1.4 * inch, 1.2 * inch, 1.5 * inch]))
    else:
        story.append(Paragraph("No window measurements detected on these pages.", meta_s))

    story.append(Spacer(1, 14))

    # ── 5. Finish schedule / paint ──
    story.append(Paragraph("Finish schedule & paint", h2_s))
    finishes = _finishes(pages)
    if finishes:
        header = ["Pg", "Tag / Code", "Feature", "Value", "View / Location"]
        rows = [header]
        for pg_num, m in finishes:
            rows.append([
                str(pg_num),
                _clean(m.get("component_or_tag"), 16),
                _clean(m.get("feature"), 30),
                _combine_value(m),
                _clean(m.get("view_or_location"), 26),
            ])
        story.append(_table(rows, col_widths=[0.35 * inch, 1.1 * inch, 2.3 * inch, 1.4 * inch, 1.85 * inch]))
    else:
        story.append(Paragraph(
            "No finish schedule data found in this drawing set. Paint brand, colour, "
            "and sheen are typically in a separate Finish Schedule sheet or the "
            "Specifications Manual — ask the architect for those if not supplied.", meta_s))

    doc.build(story)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("json_path", help="Path to result.json")
    ap.add_argument("-o", "--output", default=None, help="Output PDF path (default: <json>.pdf)")
    ap.add_argument("--all-views", action="store_true",
                    help="Include demolition and existing views too (default: proposed only).")
    args = ap.parse_args()
    jp = pathlib.Path(args.json_path).expanduser().resolve()
    out = pathlib.Path(args.output) if args.output else jp.with_suffix(".pdf")
    build_pdf(jp, out, all_views=args.all_views)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
