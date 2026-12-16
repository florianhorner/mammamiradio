"""Every copy of the brand mark matches its source (scripts/sync_brand_assets.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import sync_brand_assets as brand


def test_brand_copies_and_pngs_are_in_step() -> None:
    assert brand.problems() == []


def test_check_names_a_stale_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A logo edit without re-rendering, or a hand-edited copy, is reported."""
    root = tmp_path
    for rel in [*brand.SVG_COPIES, *brand.PNG_RENDERS, brand.MASKABLE]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"old")
    logo = root / "logo.svg"
    small = root / "small.svg"
    logo.write_bytes(b"new logo")
    small.write_bytes(b"old")
    lock = root / "hashes.json"
    lock.write_text(json.dumps({"logo_sha256": "stale", "png_sha256": {}}), encoding="utf-8")
    copies = {rel: (logo if src == brand.LOGO else small) for rel, src in brand.SVG_COPIES.items()}
    monkeypatch.setattr(brand, "ROOT", root)
    monkeypatch.setattr(brand, "LOCK", lock)
    monkeypatch.setattr(brand, "LOGO", logo)
    monkeypatch.setattr(brand, "SVG_COPIES", copies)
    found = brand.problems()
    assert "docs/explainer/public/logo.svg differs from logo.svg" in found
    assert "logo.svg changed since the PNGs were rendered" in found
    assert any("ha-addon/mammamiradio/icon.png" in line for line in found)
    assert any("icon-maskable.svg" in line for line in found)
    assert "ha-addon/mammamiradio/icon.png is not a 256x256 PNG" in found
    assert brand.main(["--check"]) == 1


def test_app_icons_follow_the_small_mark() -> None:
    """icon-512 is a copy and the maskable icon is derived, so a small-mark edit reaches both."""
    assert brand.SVG_COPIES["mammamiradio/web/static/icon-512.svg"] == brand.SMALL
    mask = brand.maskable_svg().decode("utf-8")
    assert 'rx="12"' not in mask.split("\n")[1], "the maskable background is a full square."
    assert "scale(.74)" in mask, "the radio sits inside the launcher safe zone."
    assert (brand.ROOT / brand.MASKABLE).read_bytes() == brand.maskable_svg()


def test_rendered_pngs_have_their_store_size() -> None:
    """The lock pins bytes; the size check says which render is the wrong size."""
    for rel, size in brand.PNG_RENDERS.items():
        assert brand.png_size(brand.ROOT / rel) == (size, size), rel
    assert brand.png_size(brand.LOGO) is None
