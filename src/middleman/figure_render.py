"""
Out-of-process figure renderer for the middle-man agent (#063 MM12).

Isolated subprocess execution so matplotlib never blocks the main app,
can be cleanly terminated on timeout, and never imports into the main process.
Uses Figure and FigureCanvasAgg only; never pyplot.
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time

# Ensure matplotlib environment is configured before importing matplotlib
os.environ["MPLBACKEND"] = "Agg"

from src.config import MIDDLEMAN_CONFIG

if MIDDLEMAN_CONFIG.figure_cache_dir:
    os.environ.setdefault("MPLCONFIGDIR", MIDDLEMAN_CONFIG.figure_cache_dir)
    try:
        os.makedirs(MIDDLEMAN_CONFIG.figure_cache_dir, exist_ok=True)
    except OSError:
        pass

import matplotlib
matplotlib.rcdefaults()
matplotlib.rcParams["text.usetex"] = False
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
import numpy as np
from PIL import Image

from src.middleman.figures import PALETTE, FigureRefusal, check_spec


def render_figure(spec: dict, png_path: str, thumb_path: str) -> None:
    """Renders the figure specification to full PNG and thumbnail files atomically."""
    checked = check_spec(spec)

    fig = Figure(figsize=(8.0, 5.0), dpi=150, facecolor="white")
    canvas = FigureCanvasAgg(fig)
    ax = fig.subplots()
    ax.set_facecolor("white")

    if checked.title:
        ax.set_title(checked.title)

    if checked.grid:
        ax.grid(True, linestyle="--", alpha=0.5)

    color_idx = 0

    # Axes setup
    if checked.x:
        ax.set_xlim(checked.x.min, checked.x.max)
        if checked.x.log:
            ax.set_xscale("log")
        if checked.x.label:
            ax.set_xlabel(checked.x.label)

    if checked.y:
        if checked.y.min is not None and checked.y.max is not None:
            ax.set_ylim(checked.y.min, checked.y.max)
        elif checked.y.min is not None:
            ax.set_ylim(bottom=checked.y.min)
        elif checked.y.max is not None:
            ax.set_ylim(top=checked.y.max)
        if checked.y.log:
            ax.set_yscale("log")
        if checked.y.label:
            ax.set_ylabel(checked.y.label)

    # Shaded regions
    for sh in checked.shade:
        x_start = sh.from_x
        x_end = sh.to_x
        if checked.x and checked.x.log:
            xs = np.geomspace(x_start, x_end, 600)
        else:
            xs = np.linspace(x_start, x_end, 600)
        color = PALETTE[color_idx % len(PALETTE)]
        color_idx += 1
        if sh.under is not None:
            _, compiled = sh.under
            ys = compiled.evaluate(xs)
            ax.fill_between(xs, ys, 0, alpha=0.3, label=sh.label, color=color)
        elif sh.between is not None:
            (_, c1), (_, c2) = sh.between
            y1 = c1.evaluate(xs)
            y2 = c2.evaluate(xs)
            ax.fill_between(xs, y1, y2, alpha=0.3, label=sh.label, color=color)

    # Function curves
    for fn in checked.functions:
        x_start = fn.fn_from if fn.fn_from is not None else (checked.x.min if checked.x else 0.0)
        x_end = fn.fn_to if fn.fn_to is not None else (checked.x.max if checked.x else 1.0)
        if checked.x and checked.x.log:
            xs = np.geomspace(x_start, x_end, 600)
        else:
            xs = np.linspace(x_start, x_end, 600)
        ys = fn.compiled.evaluate(xs)
        linestyle = {"solid": "-", "dashed": "--", "dotted": ":"}[fn.style]
        color = PALETTE[color_idx % len(PALETTE)]
        color_idx += 1
        ax.plot(xs, ys, linestyle=linestyle, label=fn.label, color=color)

    # Series
    for s in checked.series:
        pts = np.array(s.points, dtype=np.float64)
        xs = pts[:, 0]
        ys = pts[:, 1]
        color = PALETTE[color_idx % len(PALETTE)]
        color_idx += 1
        if s.kind == "scatter":
            ax.scatter(xs, ys, label=s.label, color=color, s=25)
        else:
            ax.plot(xs, ys, label=s.label, color=color)

    # Bars
    if checked.bars:
        cats = checked.bars.categories
        groups = checked.bars.groups
        n_cats = len(cats)
        n_groups = len(groups)
        x_indices = np.arange(n_cats)
        width = 0.8 / max(1, n_groups)
        for i, g in enumerate(groups):
            offset = (i - (n_groups - 1) / 2.0) * width
            color = PALETTE[color_idx % len(PALETTE)]
            color_idx += 1
            ax.bar(x_indices + offset, g.values, width, label=g.label, color=color)
        ax.set_xticks(x_indices)
        ax.set_xticklabels(cats)

    # Marked points
    for pt in checked.points:
        ax.scatter([pt.x], [pt.y], color="#1E293B", zorder=5)
        if pt.label:
            ax.annotate(pt.label, (pt.x, pt.y), textcoords="offset points", xytext=(5, 5))

    # Annotations
    for a in checked.annotations:
        ax.annotate(a.text, (a.x, a.y))

    # Legend: shown when any item has a label (or legend is True)
    handles, labels = ax.get_legend_handles_labels()
    show_legend = checked.legend is True or (checked.legend is not False and bool(labels))
    if show_legend and labels:
        ax.legend()

    fig.tight_layout()

    # Save full PNG through temporary file in same folder
    png_abs = os.path.abspath(png_path)
    png_dir = os.path.dirname(png_abs)
    os.makedirs(png_dir, exist_ok=True)
    temp_png = tempfile.NamedTemporaryFile(dir=png_dir, suffix=".png", delete=False)
    temp_png.close()
    try:
        canvas.print_png(temp_png.name)
        os.replace(temp_png.name, png_abs)
    except Exception:
        if os.path.exists(temp_png.name):
            try:
                os.remove(temp_png.name)
            except OSError:
                pass
        raise

    # Save 320 px wide thumbnail through temporary file in same folder
    thumb_abs = os.path.abspath(thumb_path)
    thumb_dir = os.path.dirname(thumb_abs)
    os.makedirs(thumb_dir, exist_ok=True)
    temp_thumb = tempfile.NamedTemporaryFile(dir=thumb_dir, suffix=".png", delete=False)
    temp_thumb.close()
    try:
        with Image.open(png_abs) as im:
            aspect = im.height / im.width
            thumb_height = max(1, round(320 * aspect))
            thumb_im = im.resize((320, thumb_height), Image.Resampling.LANCZOS)
            thumb_im.save(temp_thumb.name, format="PNG")
        os.replace(temp_thumb.name, thumb_abs)
    except Exception:
        if os.path.exists(temp_thumb.name):
            try:
                os.remove(temp_thumb.name)
            except OSError:
                pass
        raise


def main() -> None:
    try:
        raw_input_data = sys.stdin.read()
        if not raw_input_data:
            print(json.dumps({"ok": False, "field": "spec", "reason": "empty input on stdin"}))
            sys.exit(1)
        payload = json.loads(raw_input_data)
    except Exception as e:
        print(json.dumps({"ok": False, "field": "spec", "reason": f"invalid JSON on stdin: {e}"}))
        sys.exit(1)

    # Optional sleep hook for testing timeout handling
    if payload.get("_sleep_hook") is not None:
        try:
            time.sleep(float(payload["_sleep_hook"]))
        except (TypeError, ValueError) as exc:
            # Keep stdout reserved for JSON responses; report invalid test hook to stderr.
            print(f"[figure_render] _sleep_hook ignored: {exc}", file=sys.stderr)

    spec = payload.get("spec")
    png_path = payload.get("png")
    thumb_path = payload.get("thumb")

    if not png_path or not thumb_path:
        print(json.dumps({"ok": False, "field": "spec", "reason": "png and thumb paths required"}))
        sys.exit(1)

    try:
        render_figure(spec, png_path, thumb_path)
        print(json.dumps({"ok": True}))
        sys.exit(0)
    except FigureRefusal as e:
        print(json.dumps({"ok": False, "field": e.field, "reason": e.reason}))
        sys.exit(1)
    except Exception as e:
        print(json.dumps({"ok": False, "field": "drawing", "reason": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
