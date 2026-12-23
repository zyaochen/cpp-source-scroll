#!/usr/bin/env python3
"""Build the article figures from their hand-drawn sketch specs.

Every figure is a spec, figures/<article>/NN.json, rendered to book/assets/<article>/fig-NN.svg
by the sketch-figure engine (Excalidraw / 手账涂鸦风，纯标准库，双层描边抖动)。

  python3 tools/build_figures.py                 # every chapter
  python3 tools/build_figures.py 02 05-obs      # articles whose folder starts with an argument
  python3 tools/build_figures.py --preview 02    # also render 2x PNG previews to figures/.preview/
  python3 tools/build_figures.py --check         # rebuild into a temp dir, fail if any
                                                 # committed SVG differs from its spec

The engine is not part of this repository: set SKETCH_FIGURE to its sketch.py (default
~/.claude/skills/sketch-figure/scripts/sketch.py). The committed SVGs need nothing to view.
Exit code 1 if a spec fails the engine's checks or an SVG is stale; 2 if the engine is missing.
"""

import glob
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
FIG = os.path.join(ROOT, "figures")
ASSETS = os.path.join(ROOT, "book", "assets")
ENGINE = os.environ.get(
    "SKETCH_FIGURE",
    os.path.expanduser("~/.claude/skills/sketch-figure/scripts/sketch.py"),
)


def specs(prefixes):
    out = sorted(glob.glob(os.path.join(FIG, "*", "[0-9][0-9].json")))
    if prefixes:
        out = [
            p
            for p in out
            if any(os.path.basename(os.path.dirname(p)).startswith(x) for x in prefixes)
        ]
    return out


def build(spec, tmp, preview):
    """Render one spec into tmp; return (svg text, problems).

    sketch.py exits non-zero (and prints E-* lines to stderr) when the geometric
    linter or SVG safety checks fail. Stdout is human-readable, not JSON.
    """
    out_svg = os.path.join(tmp, os.path.splitext(os.path.basename(spec))[0] + ".svg")
    cmd = [sys.executable, ENGINE, "build", spec, "-o", out_svg]
    if preview:
        cmd.append("--preview")
    r = subprocess.run(cmd, check=False, capture_output=True, text=True)
    problems = []
    for line in (r.stderr or "").splitlines():
        line = line.strip()
        if line.startswith(("E-", "W-")):
            problems.append(line)
    if r.returncode != 0 and not problems:
        tail = (r.stderr or r.stdout or "engine failed").strip().splitlines()
        problems.append(tail[-1] if tail else "engine failed")
    if not os.path.isfile(out_svg):
        return None, problems + ["no SVG written"]
    png_path = os.path.splitext(out_svg)[0] + ".png"
    png = png_path if os.path.isfile(png_path) else None
    with open(out_svg, encoding="utf-8") as f:
        svg = f.read()
    return (svg, png), problems


def main(argv):
    check = "--check" in argv
    preview = "--preview" in argv
    prefixes = [a for a in argv if not a.startswith("--")]
    if not os.path.isfile(ENGINE):
        print(
            f"sketch-figure engine not found at {ENGINE}; set SKETCH_FIGURE",
            file=sys.stderr,
        )
        return 2
    todo = specs(prefixes)
    if not todo:
        print("no figure specs matched", file=sys.stderr)
        return 1
    bad = 0
    for spec in todo:
        rel = os.path.relpath(spec, ROOT)
        article = os.path.basename(os.path.dirname(spec))
        target = os.path.join(
            ASSETS, article, "fig-" + os.path.basename(spec)[:-5] + ".svg"
        )
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            result, problems = build(spec, tmp, preview and not check)
            if result is None:
                bad += 1
                print(f"FAIL  {rel}")
                for p in problems:
                    print(f"      {p}")
                continue
            svg, png = result
            if png and preview and not check:
                prev = os.path.join(FIG, ".preview", article)
                os.makedirs(prev, exist_ok=True)
                shutil.copy(png, os.path.join(prev, os.path.basename(png)))
        for p in problems:
            print(f"WARN  {rel}: {p}")
        if check:
            old = None
            if os.path.isfile(target):
                with open(target, encoding="utf-8") as f:
                    old = f.read()
            if old != svg:
                bad += 1
                print(
                    f"STALE {os.path.relpath(target, ROOT)}: rebuild with tools/build_figures.py"
                )
                continue
            print(f"OK    {rel}")
        else:
            with open(target, "w", encoding="utf-8") as f:
                f.write(svg)
            print(f"BUILT {os.path.relpath(target, ROOT)}")
    print(f"{len(todo) - bad}/{len(todo)} figures ok")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
