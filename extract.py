#!/usr/bin/env python3
"""Extract dimensional measurements from PDF drawings/datasheets.

Two-pass extraction: extractor then critic. Triggers a high-DPI recrop pass
if the critic output still has unresolved or low-confidence measurements.
System prompt is cached across all API calls.
"""
import argparse
import json
import os
import pathlib
import re
import sys
import time

import anthropic
from dotenv import load_dotenv

import pdf_utils
from prompts import SYSTEM_PROMPT, CRITIC_INSTRUCTIONS, RECROP_INSTRUCTIONS

MODEL = "claude-opus-4-7"
MAX_TOKENS = 64000


def build_system():
    return [{
        "type": "text",
        "text": SYSTEM_PROMPT,
        "cache_control": {"type": "ephemeral"},
    }]


def build_image_block(b64_png):
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": b64_png},
    }


def stream_call(client, system, user_content, effort):
    """Single streaming call to Claude. Returns (text, usage)."""
    with client.messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        thinking={"type": "adaptive"},
        output_config={"effort": effort},
        system=system,
        messages=[{"role": "user", "content": user_content}],
    ) as stream:
        msg = stream.get_final_message()
    text = "".join(b.text for b in msg.content if b.type == "text")
    return text, msg.usage


def extract_json_and_summary(text):
    """Pull out the first top-level JSON object plus the trailing summary text."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*", text)
    if fence:
        rest = text[fence.end():]
        close = rest.find("```")
        if close >= 0:
            candidate = rest[:close].strip()
            try:
                obj = json.loads(candidate)
                summary = rest[close + 3:].strip()
                return obj, summary
            except json.JSONDecodeError:
                pass

    start = text.find("{")
    if start < 0:
        return None, text
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if esc:
            esc = False
            continue
        if c == "\\":
            esc = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                json_str = text[start:i + 1]
                summary = text[i + 1:].strip()
                try:
                    return json.loads(json_str), summary
                except json.JSONDecodeError:
                    return None, text
    return None, text


def needs_recrop(page_json):
    if not page_json:
        return True
    if page_json.get("unresolved"):
        return True
    for m in page_json.get("measurements", []) or []:
        if (m.get("confidence") or "").lower() == "low":
            return True
    return False


def context_header(file_name, page_num, dpi):
    return f"File: {file_name}\nPage: {page_num}\nRender DPI: {dpi}"


def _instructions_block(instructions):
    if not instructions or not instructions.strip():
        return ""
    return (
        "Special instructions from the user for this document (treat as authoritative "
        "context alongside the system prompt):\n---\n"
        f"{instructions.strip()}\n"
        "---\n\n"
    )


def run_first_pass(client, image_b64, text_layer, file_name, page_num, dpi, effort, instructions=""):
    user = [
        build_image_block(image_b64),
        {"type": "text", "text": (
            f"{context_header(file_name, page_num, dpi)}\n\n"
            f"{_instructions_block(instructions)}"
            "Text layer extracted from the PDF (may be empty for scanned PDFs or images; "
            "reconcile against the image which is authoritative for drawings):\n"
            "---\n"
            f"{text_layer}\n"
            "---\n\n"
            "Perform your extraction per the system prompt. Think through the reasoning "
            "steps silently, then output the JSON, then the human-readable summary."
        )},
    ]
    return stream_call(client, build_system(), user, effort)


def run_critic_pass(client, image_b64, text_layer, first_pass_text, file_name, page_num, dpi, effort, instructions=""):
    user = [
        build_image_block(image_b64),
        {"type": "text", "text": (
            f"{context_header(file_name, page_num, dpi)}\n\n"
            f"{_instructions_block(instructions)}"
            f"{CRITIC_INSTRUCTIONS}\n\n"
            "Text layer:\n---\n"
            f"{text_layer}\n"
            "---\n\n"
            "First-pass output (JSON + summary):\n---\n"
            f"{first_pass_text}\n"
            "---"
        )},
    ]
    return stream_call(client, build_system(), user, effort)


def run_recrop_pass(client, hi_image_b64, prior_text, file_name, page_num, hi_dpi, effort, instructions=""):
    user = [
        build_image_block(hi_image_b64),
        {"type": "text", "text": (
            f"{context_header(file_name, page_num, hi_dpi)}\n\n"
            f"{_instructions_block(instructions)}"
            f"{RECROP_INSTRUCTIONS}\n\n"
            "Prior pass output (JSON + notes):\n---\n"
            f"{prior_text}\n"
            "---"
        )},
    ]
    return stream_call(client, build_system(), user, effort)


def fmt_usage(u):
    parts = [
        f"in={u.input_tokens}",
        f"out={u.output_tokens}",
    ]
    if getattr(u, "cache_creation_input_tokens", None):
        parts.append(f"cache_w={u.cache_creation_input_tokens}")
    if getattr(u, "cache_read_input_tokens", None):
        parts.append(f"cache_r={u.cache_read_input_tokens}")
    return " ".join(parts)


def process_page(client, pdf_path, page_idx, file_name, dpi, hi_dpi, effort, do_critic, do_recrop, instructions=""):
    page_num = page_idx + 1
    print(f"\n=== Page {page_num} ===", flush=True)

    t0 = time.time()
    image_b64, img_bytes = pdf_utils.render_page_png_b64(pdf_path, page_idx, dpi)
    text_layer = pdf_utils.get_text_layer(pdf_path, page_idx)
    print(f"  rendered {dpi} DPI ({img_bytes // 1024} KB), text layer {len(text_layer)} chars", flush=True)

    print("  pass 1: extracting...", flush=True)
    first_text, first_usage = run_first_pass(
        client, image_b64, text_layer, file_name, page_num, dpi, effort, instructions=instructions
    )
    print(f"    {fmt_usage(first_usage)}", flush=True)

    current_text = first_text
    current_json, current_summary = extract_json_and_summary(current_text)
    passes = ["extract"]

    if do_critic:
        print("  pass 2: critic reviewing...", flush=True)
        critic_text, critic_usage = run_critic_pass(
            client, image_b64, text_layer, current_text,
            file_name, page_num, dpi, effort, instructions=instructions,
        )
        print(f"    {fmt_usage(critic_usage)}", flush=True)
        current_text = critic_text
        current_json, current_summary = extract_json_and_summary(current_text)
        passes.append("critic")

    if do_recrop and needs_recrop(current_json):
        print(f"  pass 3: recrop @ {hi_dpi} DPI (unresolved or low-confidence present)...", flush=True)
        hi_b64, hi_bytes = pdf_utils.render_page_png_b64(pdf_path, page_idx, hi_dpi)
        print(f"    rendered {hi_dpi} DPI ({hi_bytes // 1024} KB)", flush=True)
        recrop_text, recrop_usage = run_recrop_pass(
            client, hi_b64, current_text, file_name, page_num, hi_dpi, effort, instructions=instructions,
        )
        print(f"    {fmt_usage(recrop_usage)}", flush=True)
        current_text = recrop_text
        current_json, current_summary = extract_json_and_summary(current_text)
        passes.append("recrop")

    elapsed = time.time() - t0
    print(f"  done in {elapsed:.1f}s ({' -> '.join(passes)})", flush=True)

    if current_json is None:
        print("  WARNING: could not parse JSON from final output — storing raw text", flush=True)

    return {
        "page_number": page_num,
        "passes_run": passes,
        "render_dpi": dpi,
        "hi_render_dpi": hi_dpi if "recrop" in passes else None,
        "extraction": current_json,
        "summary": current_summary,
        "raw_output": current_text if current_json is None else None,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Extract every dimensional measurement from a PDF drawing or datasheet."
    )
    parser.add_argument("pdf", help="Path to the PDF file")
    parser.add_argument("--dpi", type=int, default=400, help="Primary render DPI (default 400)")
    parser.add_argument("--hi-dpi", type=int, default=600, help="Recrop pass DPI (default 600)")
    parser.add_argument("--pages", default=None, help="Page spec, e.g. '1-3,5'. Default: all pages.")
    parser.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"],
                        help="Thinking/output effort. 'max' = most careful, slowest, most expensive.")
    parser.add_argument("--no-critic", action="store_true", help="Skip the critic pass")
    parser.add_argument("--no-recrop", action="store_true", help="Skip the high-DPI recrop pass")
    parser.add_argument("--instructions", default="", help="Special instructions passed to the model alongside the system prompt")
    parser.add_argument("--output", default=None, help="Output JSON path (default: <pdf>.measurements.json)")
    parser.add_argument("--summary", default=None, help="Markdown summary path (default: <pdf>.summary.md)")
    args = parser.parse_args()

    load_dotenv()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY is not set. Put it in a .env file or export it.", file=sys.stderr)
        sys.exit(1)

    pdf_path = pathlib.Path(args.pdf).expanduser().resolve()
    if not pdf_path.exists():
        print(f"ERROR: file not found: {pdf_path}", file=sys.stderr)
        sys.exit(1)

    output_path = pathlib.Path(args.output) if args.output else pdf_path.with_suffix(pdf_path.suffix + ".measurements.json")
    summary_path = pathlib.Path(args.summary) if args.summary else pdf_path.with_suffix(pdf_path.suffix + ".summary.md")

    total_pages = pdf_utils.page_count(str(pdf_path))
    page_indices = pdf_utils.parse_page_spec(args.pages, total_pages)
    if not page_indices:
        print("ERROR: no pages selected", file=sys.stderr)
        sys.exit(1)

    print(f"PDF: {pdf_path}")
    print(f"Pages in file: {total_pages}")
    print(f"Processing: {len(page_indices)} page(s) -> {[i + 1 for i in page_indices]}")
    print(f"Model: {MODEL}   effort={args.effort}   DPI={args.dpi} (recrop {args.hi_dpi})")
    print(f"Passes: extract" + ("" if args.no_critic else " -> critic") + ("" if args.no_recrop else " -> recrop (conditional)"))

    client = anthropic.Anthropic()

    pages_output = []
    total_measurements = 0
    total_unresolved = 0

    for idx in page_indices:
        result = process_page(
            client,
            str(pdf_path),
            idx,
            pdf_path.name,
            args.dpi,
            args.hi_dpi,
            args.effort,
            do_critic=not args.no_critic,
            do_recrop=not args.no_recrop,
            instructions=args.instructions,
        )
        pages_output.append(result)
        if result["extraction"]:
            total_measurements += len(result["extraction"].get("measurements") or [])
            total_unresolved += len(result["extraction"].get("unresolved") or [])

    document_totals = {
        "file_name": pdf_path.name,
        "pages_processed": len(pages_output),
        "total_measurements": total_measurements,
        "total_unresolved": total_unresolved,
    }

    final = {
        "document_totals": document_totals,
        "pages": pages_output,
    }

    output_path.write_text(json.dumps(final, indent=2), encoding="utf-8")
    print(f"\nJSON written: {output_path}")

    summary_lines = [f"# Measurement Extraction Summary — {pdf_path.name}\n"]
    summary_lines.append(f"- Pages processed: **{document_totals['pages_processed']}**")
    summary_lines.append(f"- Total measurements extracted: **{document_totals['total_measurements']}**")
    summary_lines.append(f"- Total unresolved entries: **{document_totals['total_unresolved']}**\n")
    for p in pages_output:
        summary_lines.append(f"## Page {p['page_number']}")
        summary_lines.append(f"*Passes: {' -> '.join(p['passes_run'])}*\n")
        if p["summary"]:
            summary_lines.append(p["summary"])
        else:
            summary_lines.append("_(no summary returned)_")
        summary_lines.append("")
    summary_path.write_text("\n".join(summary_lines), encoding="utf-8")
    print(f"Summary written: {summary_path}")


if __name__ == "__main__":
    main()
