#!/usr/bin/env python3
"""Cheap, fast page classifier: tells you what each page contains so you can pick the right ones to extract.

Uses gemini-2.5-flash + low DPI for speed. One call per page.
"""
import argparse
import json
import os
import pathlib
import sys
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types

import pdf_utils

MODEL = "gemini-2.5-flash"

CLASSIFY_PROMPT = """You are scanning one page from an architectural drawing set. In ONE concise JSON object, classify what this page contains and what dimensional information it carries. Schema:

{
  "sheet_number": "e.g. A-101 or A201 or null if not visible",
  "sheet_title": "from title block",
  "page_type": "one of: cover, drawing_index, site_plan, demo_plan, floor_plan, enlarged_unit_plan, reflected_ceiling_plan, electrical_plan, mechanical_plan, plumbing_plan, structural_plan, elevation, section, detail, schedule, room_finish_schedule, door_schedule, window_schedule, area_schedule, suite_area_schedule, specifications, notes_legend, other",
  "scale": "e.g. 1/8\\" = 1'-0\\", or AS NOTED, or null",
  "has_per_room_dimensions": true/false,
  "has_area_schedule": true/false,
  "has_ceiling_heights": true/false,
  "has_unit_layouts": true/false,
  "rooms_or_units_visible": ["list of room numbers or unit codes you see, max 20"],
  "estimated_extraction_value": "high|medium|low — how useful this page would be for a per-room/per-unit area extraction",
  "one_line_summary": "what the sheet shows, in 12 words or less"
}

Output ONLY the JSON object. No prose.
"""


def main():
    parser = argparse.ArgumentParser(description="Fast page classifier for an architectural PDF.")
    parser.add_argument("pdf", help="Path to the PDF file")
    parser.add_argument("--pages", default=None, help="Page spec (e.g. '1-30' or '17,18,20'). Default: all pages.")
    parser.add_argument("--dpi", type=int, default=100, help="Render DPI for classification (default 100, very fast)")
    parser.add_argument("--output", default=None, help="Output JSON path (default: <pdf>.scan.json)")
    args = parser.parse_args()

    load_dotenv()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY not set.", file=sys.stderr); sys.exit(1)

    pdf_path = pathlib.Path(args.pdf).expanduser().resolve()
    if not pdf_path.exists():
        print(f"ERROR: file not found: {pdf_path}", file=sys.stderr); sys.exit(1)

    output_path = pathlib.Path(args.output) if args.output else pdf_path.with_suffix(pdf_path.suffix + ".scan.json")
    total_pages = pdf_utils.page_count(str(pdf_path))
    page_indices = pdf_utils.parse_page_spec(args.pages, total_pages)

    print(f"PDF: {pdf_path}")
    print(f"Pages in file: {total_pages}")
    print(f"Scanning: {len(page_indices)} page(s) at {args.dpi} DPI with {MODEL}\n")

    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(max_output_tokens=2000)
    results = []

    for idx in page_indices:
        page_num = idx + 1
        t0 = time.time()
        img_bytes = pdf_utils.render_page_png_bytes(str(pdf_path), idx, args.dpi)
        img_part = types.Part.from_bytes(data=img_bytes, mime_type="image/png")
        text_part = f"Page {page_num} of {total_pages}.\n\n{CLASSIFY_PROMPT}"
        try:
            resp = client.models.generate_content(model=MODEL, contents=[img_part, text_part], config=config)
            text = (resp.text or "").strip()
            if text.startswith("```"):
                text = text.strip("`").lstrip("json").strip()
                if "```" in text:
                    text = text.split("```")[0].strip()
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                obj = {"raw_output": text, "parse_error": True}
        except Exception as e:
            obj = {"error": str(e)}
        elapsed = time.time() - t0
        obj["_page_number"] = page_num
        obj["_elapsed_s"] = round(elapsed, 1)
        results.append(obj)

        sheet = obj.get("sheet_number") or "?"
        ptype = obj.get("page_type") or "?"
        val = obj.get("estimated_extraction_value") or "?"
        summary = obj.get("one_line_summary") or obj.get("error") or "(no summary)"
        flags = []
        if obj.get("has_per_room_dimensions"): flags.append("dims")
        if obj.get("has_area_schedule"): flags.append("areas")
        if obj.get("has_ceiling_heights"): flags.append("ceilings")
        if obj.get("has_unit_layouts"): flags.append("units")
        flag_str = ",".join(flags) if flags else "-"
        print(f"  p{page_num:>3}  [{val:>6s}]  {sheet:<12s} {ptype:<26s} [{flag_str:<22s}]  {summary} ({elapsed:.1f}s)")

        output_path.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print(f"\nScan written: {output_path}")
    high = [r for r in results if r.get("estimated_extraction_value") == "high"]
    print(f"\nHigh-value pages: {[r['_page_number'] for r in high]}")


if __name__ == "__main__":
    main()
