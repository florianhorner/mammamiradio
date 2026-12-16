"""Keep every copy of the brand mark in step with its source.

Sources: ``mammamiradio/assets/logo.svg`` (the radio with sound waves) and
``mammamiradio/web/static/icon-192.svg`` (the small radio, used below 64px and
as the favicon). Copies: the static favicon, the explainer site's copies, and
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
    "docs/explainer/public/favicon.svg": SMALL,
    "docs/explainer/public/icon-192.svg": SMALL,
    "docs/explainer/public/logo.svg": LOGO,
}
PNG_RENDERS: dict[str, int] = {
    "ha-addon/mammamiradio/icon.png": 256,
    "ha-addon/mammamiradio/logo.png": 512,
    "ha-addon/mammamiradio-edge/icon.png": 256,
    "ha-addon/mammamiradio-edge/logo.png": 512,
    "custom_components/mammamiradio/brand/icon.png": 256,
}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def problems() -> list[str]:
    """Every copy that differs from its source, or a PNG not rendered from the current logo."""
    out = [
        f"{rel} differs from {source.relative_to(ROOT)}"
        for rel, source in SVG_COPIES.items()
        if (ROOT / rel).read_bytes() != source.read_bytes()
    ]
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    if lock.get("logo_sha256") != _sha(LOGO):
        out.append("logo.svg changed since the PNGs were rendered")
    for rel in PNG_RENDERS:
        if lock.get("png_sha256", {}).get(rel) != _sha(ROOT / rel):
            out.append(f"{rel} does not match the lock")
    return out


def sync() -> None:
    import cairosvg  # type: ignore[import-untyped]  # local tool only

    for rel, source in SVG_COPIES.items():
        shutil.copyfile(source, ROOT / rel)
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
