#!/usr/bin/env python3
"""Prompt for GEMINI_API_KEY and append it to .env.

Input is hidden (getpass). Preserves any existing ANTHROPIC_API_KEY line.
"""
import getpass
import pathlib
import sys


def main():
    key = getpass.getpass("Paste your GEMINI_API_KEY (input hidden), then press Enter: ").strip()

    if not key:
        print("ERROR: no key entered.", file=sys.stderr)
        sys.exit(1)

    issues = []
    if len(key) < 20 or len(key) > 200:
        issues.append(f"unusual length: {len(key)} (Gemini keys are typically ~39 chars, starting 'AIza')")
    if key.startswith(('"', "'")) or key.endswith(('"', "'")):
        issues.append("has surrounding quotes")
    if any(c.isspace() for c in key):
        issues.append("contains whitespace")

    if issues:
        print("WARNING: key shape looks off:")
        for i in issues:
            print(f"  - {i}")
        confirm = input("Save anyway? [y/N]: ").strip().lower()
        if confirm != "y":
            print("Aborted.")
            sys.exit(1)

    env_path = pathlib.Path(__file__).resolve().parent / ".env"
    lines = []
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("GEMINI_API_KEY=") or line.strip().startswith("GOOGLE_API_KEY="):
                continue
            lines.append(line)
    lines.append(f"GEMINI_API_KEY={key}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env_path.chmod(0o600)

    print(f"OK: wrote Gemini key (length {len(key)}, last 4 chars {key[-4:]!r}) to {env_path}")
    print("File permissions set to 600 (owner read/write only).")
    print("Existing ANTHROPIC_API_KEY (if any) was preserved.")


if __name__ == "__main__":
    main()
