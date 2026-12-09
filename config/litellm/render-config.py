#!/usr/bin/env python3
"""Render ember.yaml.tmpl by substituting ${VAR} from the environment. Fails on any missing variable."""
import os
import sys
from collections.abc import Mapping
from string import Template


def render(template_text: str, env: Mapping[str, str]) -> str:
    # Safe defaults for vars the deployed app config can't carry (litellm app env is
    # middleware-owned on the Z6); real env values always win.
    defaults = {
        "QWEN4_BASE_URL": "http://172.20.142.4:11599",
        "QWEN4_MODEL": "qwen4",
        "QWEN4_API_KEY": "sk-local-qwen4",
    }
    merged = {**defaults, **dict(env)}
    return Template(template_text).substitute(merged)  # KeyError names the missing variable


if __name__ == "__main__":
    src, dst = sys.argv[1], sys.argv[2]
    with open(src, encoding="utf-8") as f:
        rendered = render(f.read(), os.environ)
    with open(dst, "w", encoding="utf-8") as f:
        f.write(rendered)
    print(f"rendered {src} -> {dst}")
