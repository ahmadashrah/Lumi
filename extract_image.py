#!/usr/bin/env python3
"""Gemini extraction from one or more image files (screenshots or saved PNGs/JPGs).

Single image: runs extract -> critic on it.
Multiple images: treats each as a region, then runs a merge pass that synthesizes
per-room totals (same logic as PDF grid mode).
"""
import argparse
import json
import os
import pathlib
import re
import sys
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types

from prompts import SYSTEM_PROMPT, CRITIC_INSTRUCTIONS, QUADRANT_INSTRUCTIONS, MERGE_INSTRUCTIONS

MODEL = "gemini-2.5-pro"
MAX_TOKENS = 64000


def build_image_part_from_file(path):
    data = pathlib.Path(path).read_bytes()
    suffix = pathlib.Path(path).suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix, "image/png")
    return types.Part.from_bytes(data=data, mime_type=mime), len(data)


def build_config(effort):
    thinking_budget = {"low": 1024, "medium": 4096, "high": 16384, "xhigh": 24576, "max": -1}.get(effort, -1)
    return types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        max_output_tokens=MAX_TOKENS,
        thinking_config=types.ThinkingConfig(thinking_budget=thinking_budget),
    )


def call_gemini(client, parts, effort):
    resp = client.models.generate_content(model=MODEL, contents=parts, config=build_config(effort))
    text = resp.text or ""
    return text, resp.usage_metadata


def fmt_usage(u):
    if u is None: return ""
    parts = []
    if getattr(u, "prompt_token_count", None): parts.append(f"in={u.prompt_token_count}")
    if getattr(u, "candidates_token_count", None): parts.append(f"out={u.candidates_token_count}")
    if getattr(u, "thoughts_token_count", None): parts.append(f"think={u.thoughts_token_count}")
    if getattr(u, "cached_content_token_count", None): parts.append(f"cache_r={u.cached_content_token_count}")
    return " ".join(parts)


def extract_json_and_summary(text):
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*", text)
    if fence:
        rest = text[fence.end():]
        close = rest.find("```")
        if close >= 0:
            try:
                return json.loads(rest[:close].strip()), rest[close + 3:].strip()
            except json.JSONDecodeError:
                pass
    start = text.find("{")
    if start < 0: return None, text
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        c = text[i]
        if esc: esc = False; continue
        if c == "\\": esc = True; continue
        if c == '"': in_str = not in_str; continue
        if in_str: continue
        if c == "{": depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try: return json.loads(text[start:i+1]), text[i+1:].strip()
                except json.JSONDecodeError: return None, text
    return None, text


def run_extract(client, image_part, file_label, context, effort):
    parts = [image_part, (
        f"Source: {file_label}\n"
        f"{context}\n\n"
        "Perform your extraction per the system prompt. Output the JSON, then a human-readable summary."
    )]
    return call_gemini(client, parts, effort)


def run_critic(client, image_part, prior_text, file_label, context, effort):
    parts = [image_part, (
        f"Source: {file_label}\n"
        f"{context}\n\n"
        f"{CRITIC_INSTRUCTIONS}\n\n"
        f"First-pass output:\n---\n{prior_text}\n---"
    )]
    return call_gemini(client, parts, effort)


def run_region(client, image_part, region_label, file_label, context, effort):
    parts = [image_part, (
        f"Source: {file_label}\n"
        f"{context}\n\n"
        f"{QUADRANT_INSTRUCTIONS.replace('{quadrant_label}', region_label)}"
    )]
    return call_gemini(client, parts, effort)


def run_merge(client, region_outputs, file_label, context, effort):
    parts = []
    header = f"Source: {file_label}\n{context}\n\n{MERGE_INSTRUCTIONS}\n\nNote: no full-page reference image is available; rely on the region outputs and your spatial reasoning to merge.\n"
    for label, out in region_outputs.items():
        header += f"\n===== REGION {label} OUTPUT =====\n{out}\n"
    parts.append(header)
    return call_gemini(client, parts, effort)


def main():
    parser = argparse.ArgumentParser(description="Extract dimensions from one or more image files.")
    parser.add_argument("images", nargs="+", help="One or more image paths (PNG/JPG/WEBP).")
    parser.add_argument("--effort", default="max", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--no-critic", action="store_true", help="Skip critic pass (single-image only)")
    parser.add_argument("--region-labels", default=None, help="Comma-separated labels for multi-image inputs (e.g. 'TL,TR,BL,BR'). Defaults to R1,R2,...")
    parser.add_argument("--context", default="", help="Free-form context: building name, sheet number, what region this is, etc.")
    parser.add_argument("--output", default=None, help="Output JSON path (default: <first-image-stem>.image.json)")
    parser.add_argument("--summary", default=None, help="Markdown summary path")
    args = parser.parse_args()

    load_dotenv()
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY not set. Run set_gemini_key.py.", file=sys.stderr)
        sys.exit(1)

    image_paths = [pathlib.Path(p).expanduser().resolve() for p in args.images]
    for p in image_paths:
        if not p.exists():
            print(f"ERROR: file not found: {p}", file=sys.stderr); sys.exit(1)

    output_path = pathlib.Path(args.output) if args.output else image_paths[0].with_suffix(".image.json")
    summary_path = pathlib.Path(args.summary) if args.summary else image_paths[0].with_suffix(".image.md")

    client = genai.Client(api_key=api_key)
    print(f"Model: {MODEL}   effort={args.effort}   images={len(image_paths)}")

    t0 = time.time()
    final_extraction = None
    final_summary = ""
    final_text = ""
    raw_region_outputs = {}

    if len(image_paths) == 1:
        path = image_paths[0]
        img_part, sz = build_image_part_from_file(path)
        print(f"  loaded {path.name} ({sz // 1024} KB)")
        print("  pass 1: extracting...")
        text, usage = run_extract(client, img_part, path.name, args.context, args.effort)
        print(f"    {fmt_usage(usage)}")
        final_text = text
        if not args.no_critic:
            print("  pass 2: critic reviewing...")
            text, usage = run_critic(client, img_part, text, path.name, args.context, args.effort)
            print(f"    {fmt_usage(usage)}")
            final_text = text
        final_extraction, final_summary = extract_json_and_summary(final_text)
    else:
        labels = args.region_labels.split(",") if args.region_labels else [f"R{i+1}" for i in range(len(image_paths))]
        if len(labels) != len(image_paths):
            print(f"ERROR: --region-labels count ({len(labels)}) must match number of images ({len(image_paths)})", file=sys.stderr)
            sys.exit(1)
        for path, label in zip(image_paths, labels):
            img_part, sz = build_image_part_from_file(path)
            print(f"  region {label}: {path.name} ({sz // 1024} KB) — extracting...")
            text, usage = run_region(client, img_part, label, path.name, args.context, args.effort)
            print(f"    {fmt_usage(usage)}")
            raw_region_outputs[label] = text
        print("  merge pass: synthesizing per-room totals...")
        merged_text, usage = run_merge(client, raw_region_outputs, ", ".join(p.name for p in image_paths), args.context, args.effort)
        print(f"    {fmt_usage(usage)}")
        final_text = merged_text
        final_extraction, final_summary = extract_json_and_summary(final_text)

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s")

    final = {
        "source_images": [str(p) for p in image_paths],
        "context": args.context,
        "extraction": final_extraction,
        "summary": final_summary,
        "raw_output": final_text if final_extraction is None else None,
        "raw_region_outputs": raw_region_outputs if raw_region_outputs else None,
    }
    output_path.write_text(json.dumps(final, indent=2), encoding="utf-8")
    print(f"JSON written: {output_path}")

    md = [f"# Image extraction — {image_paths[0].name}\n"]
    if final_extraction:
        ext = final_extraction
        md.append(f"- Measurements: **{len(ext.get('measurements') or [])}**")
        md.append(f"- Rooms: **{len(ext.get('rooms') or [])}**")
        md.append(f"- Tables: **{len(ext.get('schedules_and_tables') or [])}**")
        md.append(f"- Unresolved: **{len(ext.get('unresolved') or [])}**\n")
    if final_summary:
        md.append(final_summary)
    summary_path.write_text("\n".join(md), encoding="utf-8")
    print(f"Summary written: {summary_path}")


if __name__ == "__main__":
    main()
