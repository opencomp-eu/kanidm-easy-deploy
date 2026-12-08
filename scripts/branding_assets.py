"""Replace Kanidm's bundled Ferris images with the operator's logo.

Kanidm serves its web UI images from ``/hpkg/img`` inside the server image.
Every one of them is Ferris the crab: the header and sign-in logos, the
browser favicon, the PWA/touch icons, the fallback icon for OAuth2 apps that
have no image of their own, and the admin navigation icons.

This module renders replacements into a state directory and describes the
bind mounts that lay them over the originals. Kanidm also ships brotli
pre-compressed ``.br`` siblings of its SVGs. 1.12 does not serve them, but a
release that turns on pre-compressed serving would hand the crab to every
browser that accepts ``br``, so each replaced SVG gets a matching ``.br``.
"""

from __future__ import annotations

import base64
import shutil
import sys
from pathlib import Path

CONTAINER_IMG_DIR = "/hpkg/img"

# Image slots that show the logo. kani-waving is the "you're signed out" mascot;
# icon-oauth2 is what the Applications page shows for an app without an image.
LOGO_SVG_SLOTS = ("logo.svg", "logo-square.svg", "kani-waving.svg", "icon-oauth2.svg")

# Raster slots referenced by Kanidm's HTML head and web manifest, with the
# pixel size each is rendered at.
LOGO_PNG_SLOTS = {
    "favicon.png": 64,
    "apple-touch-icon.png": 180,
    "logo-180.png": 180,
    "logo-192.png": 192,
    "logo-256.png": 256,
    "logo-512.png": 512,
}

# Admin navigation icons. These stand for people, groups and service accounts,
# so they get neutral glyphs rather than the logo.
UI_ICON_SLOTS = ("icon-accounts.svg", "icon-groups.svg", "icon-person.svg", "icon-robot.svg")

_RASTER_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


def square_wrapper_svg(logo: Path, size: int = 512) -> str:
    """An SVG that centres ``logo`` (any supported type) on a square canvas."""
    mime = _RASTER_MIME.get(logo.suffix.lower())
    if mime is None:
        raise ValueError(f"Unsupported logo type for Kanidm UI images: {logo.suffix}")
    data = base64.b64encode(logo.read_bytes()).decode("ascii")
    href = f"data:{mime};base64,{data}"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{size}" height="{size}" viewBox="0 0 {size} {size}">'
        f'<image x="0" y="0" width="{size}" height="{size}" '
        'preserveAspectRatio="xMidYMid meet" '
        f'href="{href}" xlink:href="{href}"/>'
        "</svg>\n"
    )


def _render_png(svg: str, size: int) -> bytes:
    import resvg_py

    return bytes(resvg_py.svg_to_bytes(svg_string=svg, width=size, height=size))


def _brotli(data: bytes) -> bytes:
    import brotli

    return brotli.compress(data, quality=11)


def _write(path: Path, data: bytes) -> None:
    # Truncate and rewrite rather than replace: a file bind mount follows the
    # original inode, so a replaced file would not reach a running container.
    if path.is_file() and path.read_bytes() == data:
        return
    path.write_bytes(data)


def render_kanidm_images(logo: Path, out_dir: Path, ui_icons_dir: Path) -> list[str]:
    """Render every replacement image into ``out_dir``.

    Returns the file names written, all of which map 1:1 onto
    ``/hpkg/img/<name>`` in the Kanidm container.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    wrapper = square_wrapper_svg(logo)
    # A source SVG is used as-is so it stays crisp and keeps its own
    # proportions; raster logos are wrapped so they can sit in an .svg slot.
    svg_bytes = logo.read_bytes() if logo.suffix.lower() == ".svg" else wrapper.encode()
    svg_br = _brotli(svg_bytes)
    for name in LOGO_SVG_SLOTS:
        _write(out_dir / name, svg_bytes)
        _write(out_dir / f"{name}.br", svg_br)
        written.extend([name, f"{name}.br"])

    for name in UI_ICON_SLOTS:
        icon = (ui_icons_dir / name).read_bytes()
        _write(out_dir / name, icon)
        _write(out_dir / f"{name}.br", _brotli(icon))
        written.extend([name, f"{name}.br"])

    try:
        for name, size in LOGO_PNG_SLOTS.items():
            _write(out_dir / name, _render_png(wrapper, size))
            written.append(name)
    except Exception as exc:  # noqa: BLE001 - keep the SVG slots on any render failure
        print(
            f"Warning: could not render PNG icons from {logo.name} ({exc}); "
            "the favicon and touch icons stay Kanidm's default.",
            file=sys.stderr,
        )
        written = [name for name in written if name not in LOGO_PNG_SLOTS]
        for name in LOGO_PNG_SLOTS:
            (out_dir / name).unlink(missing_ok=True)

    return written


def clear_kanidm_images(out_dir: Path) -> None:
    shutil.rmtree(out_dir, ignore_errors=True)


def compose_override(out_dir: Path, names: list[str]) -> str:
    """A compose file that mounts the rendered images over Kanidm's own."""
    import yaml

    volumes = [
        f"{(out_dir / name).resolve()}:{CONTAINER_IMG_DIR}/{name}:ro" for name in sorted(names)
    ]
    body = yaml.safe_dump({"services": {"kanidm": {"volumes": volumes}}}, sort_keys=False)
    return "# Generated by kanidm-easy-deploy (branding.logo). Do not edit.\n" + body
