"""Keep every copy of the brand mark in step with its source.

Sources: ``mammamiradio/assets/logo.svg`` (the radio with sound waves) and
``mammamiradio/web/static/icon-192.svg`` (the small radio, used below 64px and
as the favicon). Copies: the static favicon, the 512 and maskable app icons, the explainer site's copies, and
the Home Assistant PNGs, rendered from the logo with cairosvg.

    python scripts/sync_brand_assets.py          # copy, render, refresh the lock
    python scripts/sync_brand_assets.py --check  # fail if anything is out of step

``--check`` needs no cairosvg: it compares the PNGs with the hashes recorded in
``docs/design/brand-assets-hashes.json`` when they were last rendered from the
current logo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGO = ROOT / "mammamiradio" / "assets" / "logo.svg"
SMALL = ROOT / "mammamiradio" / "web" / "static" / "icon-192.svg"
LOCK = ROOT / "docs" / "design" / "brand-assets-hashes.json"

SVG_COPIES: dict[str, Path] = {
    "mammamiradio/web/static/favicon.svg": SMALL,
    "mammamiradio/web/static/icon-512.svg": SMALL,
    "docs/explainer/public/favicon.svg": SMALL,
    "docs/explainer/public/icon-192.svg": SMALL,
    "docs/explainer/public/logo.svg": LOGO,
}
MASKABLE = "mammamiradio/web/static/icon-maskable.svg"
# The maskable icon is the small mark with a square background and the radio
# scaled into the launcher safe zone (the inner 80% circle).
_MASK_EDITS = (
    ('<rect width="64" height="64" rx="12" fill="#2a2320"/>', '<rect width="64" height="64" fill="#2a2320"/>'),
    ("  <g>\n", '  <g transform="translate(32 32) scale(.74) translate(-32 -31.5)">\n'),
)
PNG_RENDERS: dict[str, int] = {
    "ha-addon/mammamiradio/icon.png": 256,
    "ha-addon/mammamiradio/logo.png": 512,
    "ha-addon/mammamiradio-edge/icon.png": 256,
    "ha-addon/mammamiradio-edge/logo.png": 512,
    "custom_components/mammamiradio/brand/icon.png": 256,
}


def maskable_svg() -> bytes:
    """The maskable icon derived from the small mark."""
    text = SMALL.read_text(encoding="utf-8")
    for old, new in _MASK_EDITS:
        if text.count(old) != 1:
            raise ValueError(f"icon-192.svg no longer has exactly one {old.strip()!r}; update _MASK_EDITS")
        text = text.replace(old, new)
    return text.encode("utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def png_size(path: Path) -> tuple[int, int] | None:
    """Width and height from the PNG header, or None when the file is not a PNG."""
    head = path.read_bytes()[:24]
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def problems() -> list[str]:
    """Every copy that differs from its source, or a PNG not rendered from the current logo."""
    out = [
        f"{rel} differs from {source.relative_to(ROOT)}"
        for rel, source in SVG_COPIES.items()
        if (ROOT / rel).read_bytes() != source.read_bytes()
    ]
    if (ROOT / MASKABLE).read_bytes() != maskable_svg():
        out.append(f"{MASKABLE} differs from the small mark in its safe zone")
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    if lock.get("logo_sha256") != _sha(LOGO):
        out.append("logo.svg changed since the PNGs were rendered")
    for rel, size in PNG_RENDERS.items():
        if lock.get("png_sha256", {}).get(rel) != _sha(ROOT / rel):
            out.append(f"{rel} does not match the lock")
        if png_size(ROOT / rel) != (size, size):
            out.append(f"{rel} is not a {size}x{size} PNG")
    return out


def sync() -> None:
    import cairosvg  # type: ignore[import-untyped]  # local tool only

    for rel, source in SVG_COPIES.items():
        shutil.copyfile(source, ROOT / rel)
    (ROOT / MASKABLE).write_bytes(maskable_svg())
    for rel, size in PNG_RENDERS.items():
        cairosvg.svg2png(url=str(LOGO), write_to=str(ROOT / rel), output_width=size, output_height=size)
    lock = {
        "logo_sha256": _sha(LOGO),
        "png_sha256": {rel: _sha(ROOT / rel) for rel in PNG_RENDERS},
    }
    LOCK.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if any copy is out of step")
    args = parser.parse_args(argv)
    if not args.check:
        sync()
    found = problems()
    for line in found:
        print(f"brand assets: {line}. Run: python scripts/sync_brand_assets.py", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
