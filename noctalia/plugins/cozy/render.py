# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy", "opencv-python"]
# ///

"""Recolor the room masks and write a wallpaper PNG.

Usage: render.py <job.json> <out-dir> <theme>

job.json is {"mode": "light"|"dark", "colors": {name: [r, g, b], ...}} with
channels in 0..255. The PNG is named <theme>-<mode>-<hash>. A new palette is a
new path, and an existing file is reused.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
MASKS = HERE / "masks"
STAMP_VERSION = "1"


def theme_slug(value: str) -> str:
    slug = value.strip().lower()
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"[/\\:\0]", "", slug)
    slug = re.sub(r"-+", "-", slug).strip("-.")
    return slug or "theme"


def digest(mode: str, colors: dict) -> str:
    payload = json.dumps(
        {"v": STAMP_VERSION, "mode": mode, "colors": colors},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def rgb(value) -> np.ndarray:
    arr = np.asarray(value, dtype=np.float64)
    if arr.shape != (3,):
        raise SystemExit(f"expected [r, g, b], got {value!r}")
    return arr / 255.0


def blend(a, b, alpha):
    return b * (1 - alpha) + a * alpha


def multiply(a, b, alpha):
    return blend(a * b, a, alpha)


def add(a, b, alpha):
    return blend(np.clip(a + b, 0, 1), a, alpha)


def screen(a, b, alpha):
    return blend(1 - (1 - a) * (1 - b), a, alpha)


def soft_light(a, b, alpha):
    return blend((1 - 2 * b) * a * a + 2 * b * a, a, alpha)


def load_color(path: Path) -> np.ndarray:
    import cv2

    img = cv2.imread(path, cv2.IMREAD_COLOR_RGB)
    if img is None:
        raise SystemExit(f"failed to load {path}")
    return img.astype(np.float64) / 255.0


def color_of(colors: dict[str, np.ndarray], name: str) -> np.ndarray:
    if name == "brown":
        return (colors["red"] * 0.5 + colors["yellow"] * 0.5) * 0.7 + colors["black"] * 0.3
    if name == "darkbrown":
        return (colors["red"] * 0.5 + colors["yellow"] * 0.5) * 0.4 + colors["black"] * 0.6
    color = colors.get(name)
    if color is None:
        raise SystemExit(f"color {name} is missing")
    return color


def generate(colors: dict[str, np.ndarray]) -> np.ndarray:
    layers = sorted((MASKS / "layers").glob("*.png"))
    if not layers:
        raise SystemExit(f"no masks in {MASKS / 'layers'}")

    fx = MASKS / "fx"
    loaded = {path: load_color(path) for path in layers}
    height, width = next(iter(loaded.values())).shape[:2]
    res = np.empty((height, width, 3), dtype=np.float64)
    res[:, :, :] = colors["dark"]

    for path in layers:
        name = path.stem.split("-", 1)[1]
        alpha = loaded[path]
        color = color_of(colors, name)
        res = alpha * color + (1 - alpha) * res

    def fx_of(name: str) -> np.ndarray:
        return load_color(fx / name)

    res = multiply(res, colors["shadow"], fx_of("18-shadows.png") * 0.35)
    res = soft_light(res, colors["yellow"], fx_of("19-window-hl.png") * 1)
    res = multiply(res, colors["shadow"], fx_of("20-ao.png") * 0.25)
    res = screen(res, colors["blue"], fx_of("21-screen.png") * 0.12)
    res = soft_light(res, colors["yellow"], fx_of("22-bloom-yellow.png") * 0.6)
    res = soft_light(res, colors["blue"], fx_of("23-bloom-blue.png") * 0.8)

    line = add(np.zeros(3), colors["lightest"], fx_of("25-lineart-hl.png"))
    noise = load_color(fx / "26-noise.png")
    noise = (noise - 0.5) * 0.06 + 1
    res = np.clip(res * noise, 0, 1)
    res = blend(line, res, fx_of("24-lineart.png"))

    import cv2

    return cv2.cvtColor((res * 255).astype(np.uint8), cv2.COLOR_BGR2RGB)


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit("usage: render.py <job.json> <out-dir> <theme>")
    job_path = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    theme = theme_slug(sys.argv[3])
    job = json.loads(job_path.read_text())
    mode = job.get("mode")
    raw = job.get("colors")
    if mode not in ("light", "dark") or not isinstance(raw, dict):
        raise SystemExit("job.json needs mode light|dark and a colors object")

    out = out_dir / f"{theme}-{mode}-{digest(mode, raw)[:12]}.png"
    if out.is_file():
        print(out.resolve())
        return

    needed = (
        "darkest",
        "dark",
        "light",
        "lightest",
        "shadow",
        "primary",
        "secondary",
        "tertiary",
        "error",
        "white",
        "gray",
        "black",
        "red",
        "yellow",
        "green",
        "blue",
        "purple",
    )
    colors = {name: rgb(raw[name]) for name in needed}

    import cv2

    image = generate(colors)
    out_dir.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.stem + ".partial.png")
    if not cv2.imwrite(partial, image):
        raise SystemExit(f"failed to write {partial}")
    partial.replace(out)
    print(out.resolve())


if __name__ == "__main__":
    main()
