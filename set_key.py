#!/usr/bin/env python3
"""Prompt for ANTHROPIC_API_KEY and write it to .env in the same folder.

Input is hidden (getpass). Validates shape. Overwrites .env.
"""
import getpass
import pathlib
import sys


def main():
    key = getpass.getpass("Paste your ANTHROPIC_API_KEY (input hidden), then press Enter: ").strip()

    if not key:
        print("ERROR: no key entered.", file=sys.stderr)
        sys.exit(1)

    issues = []
    if not key.startswith("sk-ant-"):
        issues.append(f"does not start with 'sk-ant-' (starts with {key[:6]!r})")
    if len(key) < 80 or len(key) > 200:
        issues.append(f"unusual length: {len(key)} (expected ~100-110)")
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
    env_path.write_text(f"ANTHROPIC_API_KEY={key}\n", encoding="utf-8")
    env_path.chmod(0o600)

    print(f"OK: wrote key (length {len(key)}, last 4 chars {key[-4:]!r}) to {env_path}")
    print("File permissions set to 600 (owner read/write only).")


if __name__ == "__main__":
    main()
