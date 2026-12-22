"""Read docs/tokens.json (DTCG 2025.10): flatten it, resolve aliases, give colours as sRGB, and measure contrast.

Shared by refresh_tables.py and check_ds.py. No third-party imports.
"""
import argparse
import json
import pathlib
import re

TOKENS = pathlib.Path("docs/tokens.json")
ALIAS = re.compile(r"^\{([a-z0-9.\-]+)\}$")


def load(path=None):
    """Every token as {dotted.path: token dict}, in file order."""
    if path is None:
        path = TOKENS
    flat = {}

    def walk(d, pre=""):
        for k, v in d.items():
            if k.startswith("$"):
                continue
            p = f"{pre}.{k}" if pre else k
            if isinstance(v, dict) and "$value" in v:
                flat[p] = v
            elif isinstance(v, dict):
                walk(v, p)

    walk(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))
    return flat


def resolve(flat, p, seen=()):
    """A token's final $value, following {alias} chains."""
    if p in seen:
        raise ValueError(f"alias loop: {' -> '.join(seen + (p,))}")
    v = flat[p]["$value"]
    m = ALIAS.match(v) if isinstance(v, str) else None
    return resolve(flat, m.group(1), seen + (p,)) if m else v


def rgba(flat, p):
    """A colour token as (r, g, b, alpha) with 0-255 channels, from its hex and alpha."""
    v = resolve(flat, p)
    h = v["hex"].lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), float(v.get("alpha", 1.0))


def over(c, ground):
    """Composite an (r, g, b, a) colour over an opaque (r, g, b) ground; returns (r, g, b)."""
    a = c[3]
    return tuple(round(c[i] * a + ground[i] * (1 - a)) for i in range(3))


def _channel(c):
    c /= 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def contrast(fg, bg):
    """WCAG 2.2 contrast ratio of two opaque (r, g, b) colours, rounded to 2 places."""
    la = 0.2126 * _channel(fg[0]) + 0.7152 * _channel(fg[1]) + 0.0722 * _channel(fg[2])
    lb = 0.2126 * _channel(bg[0]) + 0.7152 * _channel(bg[1]) + 0.0722 * _channel(bg[2])
    a, b = max(la, lb), min(la, lb)
    return round((a + 0.05) / (b + 0.05), 2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="repository root")
    a = ap.parse_args(argv)
    flat = load(pathlib.Path(a.root) / TOKENS)
    for k in flat:
        resolve(flat, k)
    print(f"tokens: {len(flat)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
