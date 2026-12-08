#!/usr/bin/env python3
"""kanidm-easy-deploy configuration engine."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "easydeploy-lib" / "python"))
import hostfs  # noqa: E402
import edlog  # noqa: E402
from backup_config import load_backup_settings  # noqa: E402
from backup_plan import load_plan  # noqa: E402
from backup_schedule import reconcile as reconcile_backup_timer  # noqa: E402

from scripts import branding_assets  # noqa: E402

COMPOSE_DIR = PROJECT_ROOT / "compose"
COMPOSE_PROJECT_NAME = "kanidm-easy-deploy"
STATE_DIR = PROJECT_ROOT / ".kanidm-easy-deploy"
SECRETS_PATH = STATE_DIR / "secrets.yaml"
COMPOSE_ENV_PATH = STATE_DIR / "compose.env"
DEPLOY_PATH = PROJECT_ROOT / "deploy.yaml"
CADDY_TEMPLATE = PROJECT_ROOT / "caddy" / "Caddyfile.template"
CADDYFILE = PROJECT_ROOT / "caddy" / "Caddyfile"
INTEGRATION_DIR = STATE_DIR / "integration"
INTEGRATION_CADDY_FRAGMENT = INTEGRATION_DIR / "caddy.caddy"
EMBED_SIDECAR = INTEGRATION_DIR / "embed.yaml"
DEFAULT_INTEGRATE_NETWORK = "easydeploy-net"
DEFAULT_KANIDM_TAG = "1.11.1"
DEFAULT_LOGO_PATH = PROJECT_ROOT / "assets" / "branding" / "default-logo.svg"
APP_ICONS_DIR = PROJECT_ROOT / "assets" / "branding" / "apps"
# Used when a client's landing page has no Kanidm-compatible favicon.
BUNDLED_OAUTH2_ICONS = {
    "kanidm_admin_ui": DEFAULT_LOGO_PATH,
    "headscale": APP_ICONS_DIR / "headscale.svg",
    "matrix": APP_ICONS_DIR / "matrix.svg",
    "nextcloud": APP_ICONS_DIR / "nextcloud.svg",
    "opencloud": APP_ICONS_DIR / "opencloud.svg",
    "stalwart-webui": APP_ICONS_DIR / "webmail.svg",
}
BRANDING_DIR = STATE_DIR / "branding"
# Logo-derived replacements for Kanidm's bundled Ferris images (see branding_assets).
KANIDM_IMAGES_DIR = BRANDING_DIR / "kanidm-img"
BRANDING_COMPOSE_PATH = STATE_DIR / "compose.branding.yml"
UI_ICONS_DIR = PROJECT_ROOT / "assets" / "branding" / "ui-icons"
MAX_BRANDING_IMAGE_BYTES = 256 * 1024
SUPPORTED_BRANDING_IMAGE_TYPES = frozenset({"png", "jpg", "jpeg", "gif", "svg", "webp"})
KANIDM_CLIENT_CONFIG_BASENAME = "kanidm-client-config"
KANIDM_TOKENS_BASENAME = "kanidm_tokens"

SECRET_KEYS = (
    "IDM_ADMIN_PASSWORD",
    "ADMIN_PASSWORD",
    "LDAP_TOKEN",
)

DEFAULT_OIDC_SCOPES = ["openid", "profile", "email", "groups", "groups_name"]
DEFAULT_OPENCLOUD_CLAIM_MAPS = [
    {
        "claim": "opencloudRoles",
        "join": "array",
        "mappings": [
            {"group": "opencloud-admin", "values": ["admin"]},
            {"group": "opencloud-user", "values": ["user"]},
            {"group": "opencloud-guest", "values": ["guest"]},
        ],
    }
]

ADMIN_UI_CLIENT_ID = "kanidm_admin_ui"
ADMIN_UI_SERVICE_ACCOUNT = "admin_ui_svc"
ADMIN_UI_DEFAULT_ADMIN_GROUP = "idm_admins"
ADMIN_UI_DEFAULT_IMAGE = "ghcr.io/opencomp-eu/kanidm-admin-ui"
ADMIN_UI_DEFAULT_TAG = "v0.2.0"
ADMIN_UI_SCOPES = ["openid", "profile", "email"]


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def managed_is_false(section: dict | None) -> bool:
    value = (section or {}).get("managed")
    if value is False:
        return True
    return str(value or "").strip().lower() in {"false", "no", "0"}


def load_yaml(path: Path) -> dict:
    with path.open() as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a mapping")
    return data


def save_yaml(path: Path, data: dict) -> None:
    path = hostfs.prepare_writable_file(path) if path.exists() or path.parent.exists() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        yaml.safe_dump(data, handle, default_flow_style=False, sort_keys=False)


def proxy_mode(config: dict) -> str:
    mode = str((config.get("proxy") or {}).get("mode") or "standalone").strip().lower()
    if mode not in {"standalone", "integrate"}:
        raise ValueError("proxy.mode must be 'standalone' or 'integrate'")
    return mode


def integrate_network_name(config: dict) -> str:
    integrate = (config.get("proxy") or {}).get("integrate") or {}
    name = str(integrate.get("network") or DEFAULT_INTEGRATE_NETWORK).strip()
    return name or DEFAULT_INTEGRATE_NETWORK


def load_config(path: Path = DEPLOY_PATH) -> dict:
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path.name}. Copy deploy.yaml.example to deploy.yaml or run wizard.sh."
        )
    config = load_yaml(path)
    apply_engine_embed_sidecar(config)
    return config


def validate_config(config: dict) -> None:
    kanidm = config.get("kanidm") or {}
    if not isinstance(kanidm, dict):
        raise ValueError("kanidm section must be a mapping")

    domain = str(kanidm.get("domain") or "").strip()
    if not domain or domain == "idm.example.com":
        raise ValueError("kanidm.domain must be set to your real identity domain")

    data_dir = str(kanidm.get("data_dir") or "").strip()
    if not data_dir:
        raise ValueError("kanidm.data_dir must be set")

    proxy_type = (config.get("proxy") or {}).get("type", "caddy")
    if proxy_type != "caddy":
        raise ValueError("proxy.type must be 'caddy' in v1")

    users = config.get("users") or []
    if not isinstance(users, list) or not users:
        raise ValueError("users must contain at least one person for first-boot bootstrap")
    for user in users:
        username = str((user or {}).get("username") or "").strip().lower()
        if username in {"admin", "idm_admin"}:
            raise ValueError(
                f"users username {username!r} is reserved by Kanidm; "
                "choose a person username such as 'operator'"
            )

    if admin_ui_enabled(config):
        admin_domain = admin_ui_domain(config)
        if not admin_domain:
            raise ValueError("admin_ui.domain must be set when the admin UI is enabled")
        if admin_domain == domain:
            raise ValueError(
                "admin_ui.domain must differ from kanidm.domain; both would claim the same Caddy site"
            )

    embed = config.get("embed")
    if embed is not None:
        if not isinstance(embed, dict):
            raise ValueError("embed must be a mapping")
        ancestors = embed.get("frame_ancestors")
        if ancestors is not None:
            if isinstance(ancestors, str):
                ancestors = [ancestors]
            if not isinstance(ancestors, list) or any(not str(item or "").strip() for item in ancestors):
                raise ValueError("embed.frame_ancestors must be a list of hostnames or https origins")
    proxy_mode(config)


def kanidm_origin(domain: str) -> str:
    return f"https://{str(domain).strip().rstrip('/')}"


def kanidm_issuer_url(domain: str, client_id: str) -> str:
    """Kanidm uses a per-client OpenID issuer."""
    return f"{kanidm_origin(domain)}/oauth2/openid/{client_id}"


def ldap_base_dn(domain: str) -> str:
    labels = [part for part in str(domain).strip().lower().split(".") if part]
    if not labels:
        raise ValueError("cannot derive LDAP base DN from an empty domain")
    return ",".join(f"dc={label}" for label in labels)


IDENTITY_HOST_LABELS = frozenset({"auth", "idm", "sso", "kanidm", "login", "accounts"})


def org_mail_domain(kanidm_domain: str) -> str:
    """Organisation mail domain: auth.opencomp.eu → opencomp.eu."""
    labels = [part for part in str(kanidm_domain).strip().lower().split(".") if part]
    if len(labels) >= 3 and labels[0] in IDENTITY_HOST_LABELS:
        return ".".join(labels[1:])
    sibling = PROJECT_ROOT.parent / "stalwart-easy-deploy" / "deploy.yaml"
    if sibling.is_file():
        try:
            domain = str((load_yaml(sibling).get("stalwart") or {}).get("domain") or "").strip()
        except ValueError:
            domain = ""
        if domain and domain not in {"example.com"}:
            return domain.lower()
    return str(kanidm_domain).strip().lower()


def person_mail_address(username: str, email: str, kanidm_domain: str) -> str:
    if email.strip():
        return email.strip()
    return f"{username}@{org_mail_domain(kanidm_domain)}"


def default_display_name(domain: str) -> str:
    labels = [part for part in str(domain).strip().lower().split(".") if part]
    if len(labels) >= 2 and labels[0] in IDENTITY_HOST_LABELS:
        label = labels[1]
    elif labels:
        label = labels[0]
    else:
        label = str(domain).strip()
    return label.replace("-", " ").title()


def branding_disabled(value: Any) -> bool:
    if value is False:
        return True
    return str(value or "").strip().lower() in {"false", "no", "off", "0"}


def oauth2_icons_enabled(config: dict) -> bool:
    branding = config.get("branding") or {}
    if not isinstance(branding, dict):
        return True
    return not branding_disabled(branding.get("oauth2_icons", True))


def image_type_for_path(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "jpeg":
        return "jpg"
    if suffix not in SUPPORTED_BRANDING_IMAGE_TYPES:
        raise ValueError(
            f"Unsupported branding image type {suffix!r}; "
            f"expected one of {', '.join(sorted(SUPPORTED_BRANDING_IMAGE_TYPES))}"
        )
    return suffix


def validate_image_file(path: Path) -> None:
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"branding image is empty: {path}")
    if size > MAX_BRANDING_IMAGE_BYTES:
        raise ValueError(
            f"branding image exceeds Kanidm's 256 KB limit ({size} bytes): {path}"
        )


def _download_url(url: str, dest: Path, *, max_bytes: int = MAX_BRANDING_IMAGE_BYTES) -> None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "kanidm-easy-deploy/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        content_type = str(response.headers.get("Content-Type") or "").lower()
        if content_type and not content_type.startswith(("image/", "application/octet-stream")):
            raise ValueError(f"URL did not return an image ({content_type}): {url}")
        data = bytearray()
        while True:
            chunk = response.read(8192)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > max_bytes:
                raise ValueError(f"downloaded image exceeds 256 KB limit: {url}")
    if not data:
        raise ValueError(f"downloaded image is empty: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def _png_embedded_in_ico(content: bytes) -> bytes | None:
    """Return a PNG payload stored inside an ICO, which Kanidm can accept."""
    signature = b"\x89PNG\r\n\x1a\n"
    start = content.find(signature)
    if start < 0:
        return None
    png = content[start:]
    end = png.find(b"IEND")
    if end < 0:
        return None
    return png[: end + 8]


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """Encode tightly packed RGBA pixels as a PNG Kanidm will accept."""
    rows = bytearray()
    stride = width * 4
    for y in range(height):
        rows.append(0)
        rows.extend(rgba[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(rows))) + _png_chunk(b"IEND", b"")


def _ico_entries(content: bytes) -> list[tuple[int, int, bytes]]:
    """Images declared by an ICO directory: (width, height, payload)."""
    if len(content) < 6 or content[:4] != b"\x00\x00\x01\x00":
        return []
    count = struct.unpack_from("<H", content, 4)[0]
    entries: list[tuple[int, int, bytes]] = []
    for index in range(count):
        start = 6 + 16 * index
        if start + 16 > len(content):
            break
        width_b, height_b, _colors, _reserved, _planes, _bpp, size, offset = struct.unpack_from("<BBBBHHII", content, start)
        width = 256 if width_b == 0 else width_b
        height = 256 if height_b == 0 else height_b
        if size <= 0 or offset < 0 or offset + size > len(content):
            continue
        if width > 1024 or height > 1024:
            continue
        entries.append((width, height, content[offset : offset + size]))
    return entries


def _png_from_dib(width: int, height: int, blob: bytes) -> bytes | None:
    """Convert one uncompressed ICO bitmap (24- or 32-bit) into a PNG."""
    if len(blob) < 40 or blob.startswith(b"\x89PNG"):
        return None
    header_size = struct.unpack_from("<I", blob, 0)[0]
    if header_size < 40 or header_size > len(blob):
        return None
    bit_count = struct.unpack_from("<H", blob, 14)[0]
    compression = struct.unpack_from("<I", blob, 16)[0]
    if compression != 0 or bit_count not in (24, 32):
        return None
    pixels = blob[header_size:]
    stride = ((width * bit_count + 31) // 32) * 4
    xor_size = stride * height
    if len(pixels) < xor_size:
        return None
    rgba = bytearray(width * height * 4)
    opaque = False
    for y in range(height):
        src = pixels[(height - 1 - y) * stride : (height - y) * stride]
        for x in range(width):
            if bit_count == 32:
                blue, green, red, alpha = src[x * 4 : x * 4 + 4]
                opaque = opaque or alpha != 0
            else:
                blue, green, red = src[x * 3 : x * 3 + 3]
                alpha = 255
                opaque = True
            dest = (y * width + x) * 4
            rgba[dest : dest + 4] = bytes((red, green, blue, alpha))
    if bit_count == 32 and not opaque:
        for offset in range(3, len(rgba), 4):
            rgba[offset] = 255
    return _encode_png(width, height, bytes(rgba))


def _png_from_ico(content: bytes) -> bytes | None:
    """The best Kanidm-compatible PNG inside an ICO.

    Nextcloud's theming favicon is an ICO of BMP images served from a URL
    that does not end in ``.ico``. Kanidm rejects that file.
    """
    pngs = [(width * height, blob) for width, height, blob in _ico_entries(content) if blob.startswith(b"\x89PNG")]
    if pngs:
        pngs.sort(reverse=True)
        return pngs[0][1]
    converted: list[tuple[int, bytes]] = []
    for width, height, blob in _ico_entries(content):
        png = _png_from_dib(width, height, blob)
        if png is not None:
            converted.append((width * height, png))
    if converted:
        converted.sort(reverse=True)
        return converted[0][1]
    return _png_embedded_in_ico(content)


def _sniff_image_extension(content: bytes) -> str | None:
    """Image type from the bytes. The URL path is not a reliable hint."""
    if content.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    if content.startswith((b"<svg", b"<?xml")) or b"<svg" in content[:256]:
        return "svg"
    if content.startswith(b"\x89PNG"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "webp"
    return None


def _guess_extension(url: str, content: bytes) -> str:
    sniffed = _sniff_image_extension(content)
    if sniffed:
        return sniffed
    path = urllib.parse.urlparse(url).path.lower()
    for ext in ("svg", "png", "jpg", "jpeg", "gif", "webp", "ico"):
        if path.endswith(f".{ext}"):
            return "jpg" if ext == "jpeg" else ext
    return "png"


def resolve_image_source(source: str, *, cache_name: str) -> Path:
    value = str(source or "").strip()
    if not value:
        raise ValueError("branding image source must not be empty")
    if value.startswith(("http://", "https://")):
        BRANDING_DIR.mkdir(parents=True, exist_ok=True)
        cache_base = BRANDING_DIR / cache_name
        temp = cache_base.with_suffix(".download")
        _download_url(value, temp)
        content = temp.read_bytes()
        ext = _guess_extension(value, content)
        # Kanidm does not accept ICO. Keep an embedded PNG, or convert a BMP icon.
        if ext == "ico":
            png = _png_from_ico(content)
            temp.unlink(missing_ok=True)
            if png is None:
                raise ValueError(f"ICO favicons are not supported by Kanidm: {value}")
            content = png
            ext = "png"
            dest = cache_base.with_suffix(".png")
            dest.write_bytes(content)
            validate_image_file(dest)
            return dest
        if ext not in SUPPORTED_BRANDING_IMAGE_TYPES:
            temp.unlink(missing_ok=True)
            raise ValueError(f"Unsupported downloaded image type from {value!r}")
        dest = cache_base.with_suffix(f".{ext}")
        temp.replace(dest)
        validate_image_file(dest)
        return dest
    path = Path(value)
    if not path.is_absolute():
        path = (PROJECT_ROOT / path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"branding image not found: {source}")
    validate_image_file(path)
    return path


class FaviconLinkParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.icons: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "link":
            return
        attr_map = {key.lower(): (value or "") for key, value in attrs}
        rel = str(attr_map.get("rel") or "").lower()
        if "icon" not in rel.split():
            return
        href = str(attr_map.get("href") or "").strip()
        if not href:
            return
        url = urllib.parse.urljoin(self.base_url, href)
        priority = 0 if url.lower().endswith(".svg") else 1
        if "apple-touch-icon" in rel:
            priority = 2
        self.icons.append((priority, url))


def landing_origin(landing_url: str) -> str:
    parsed = urllib.parse.urlparse(str(landing_url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def discover_favicon_urls(landing_url: str) -> list[str]:
    origin = landing_origin(landing_url)
    if not origin:
        return []
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        normalized = url.strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)

    try:
        request = urllib.request.Request(
            landing_url,
            headers={"User-Agent": "kanidm-easy-deploy/1.0"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if "html" in content_type:
                html = response.read(256_000).decode("utf-8", errors="replace")
                parser = FaviconLinkParser(landing_url)
                parser.feed(html)
                for _, icon_url in sorted(parser.icons):
                    add(icon_url)
    except (urllib.error.URLError, TimeoutError, ValueError):
        pass

    for candidate in (
        f"{origin}/favicon.svg",
        f"{origin}/favicon.png",
        f"{origin}/favicon.ico",
        f"{origin}/apple-touch-icon.png",
        f"{origin}/apple-touch-icon-precomposed.png",
    ):
        add(candidate)
    return urls


def fetch_landing_favicon(landing_url: str, *, cache_name: str) -> Path | None:
    for index, url in enumerate(discover_favicon_urls(landing_url)):
        try:
            return resolve_image_source(url, cache_name=f"{cache_name}-{index}")
        except (OSError, ValueError, urllib.error.URLError):
            continue
    return None


_portal_logo_cache: dict[str, Path] = {}


def branding_settings(config: dict) -> dict | None:
    """The branding mapping, or None when branding is switched off entirely."""
    branding = config.get("branding")
    if branding is False:
        return None
    if branding is None:
        return {}
    if not isinstance(branding, dict):
        raise ValueError("branding must be a mapping when set")
    return branding


def portal_logo_path(config: dict) -> Path | None:
    """The organisation logo: branding.logo, else the bundled default.

    None when branding or the logo is switched off. URL logos are downloaded
    once per run.
    """
    branding = branding_settings(config)
    if branding is None:
        return None
    if "logo" in branding and branding_disabled(branding.get("logo")):
        return None
    source = str(branding.get("logo") or "").strip()
    if not source:
        validate_image_file(DEFAULT_LOGO_PATH)
        return DEFAULT_LOGO_PATH
    if source not in _portal_logo_cache:
        _portal_logo_cache[source] = resolve_image_source(source, cache_name="portal-logo")
    return _portal_logo_cache[source]


def replace_kanidm_images_enabled(config: dict) -> bool:
    branding = branding_settings(config)
    if branding is None:
        return False
    return not branding_disabled(branding.get("replace_kanidm_images", True))


def render_kanidm_image_overrides(config: dict) -> None:
    """Render logo-based replacements for Kanidm's Ferris images, or clear them."""
    logo = portal_logo_path(config) if replace_kanidm_images_enabled(config) else None
    if logo is None:
        branding_assets.clear_kanidm_images(KANIDM_IMAGES_DIR)
        BRANDING_COMPOSE_PATH.unlink(missing_ok=True)
        return
    names = branding_assets.render_kanidm_images(logo, KANIDM_IMAGES_DIR, UI_ICONS_DIR)
    BRANDING_COMPOSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BRANDING_COMPOSE_PATH.write_text(branding_assets.compose_override(KANIDM_IMAGES_DIR, names))


def resolve_oauth2_client_image(config: dict, client: dict) -> Path | None:
    image_setting = client.get("image")
    client_id = str(client.get("client_id") or "client").strip() or "client"
    if branding_disabled(image_setting):
        return None
    if image_setting:
        return resolve_image_source(str(image_setting), cache_name=f"oauth2-{client_id}")
    if not oauth2_icons_enabled(config):
        return None
    landing = str(client.get("landing_url") or "").strip()
    if not landing:
        redirects = client.get("redirect_uris") or []
        if redirects:
            landing = str(redirects[0]).strip()
    fetched = None
    if landing and oauth2_icons_enabled(config):
        fetched = fetch_landing_favicon(landing, cache_name=f"oauth2-{client_id}")
    if fetched:
        return fetched
    if oauth2_icons_enabled(config):
        if client_id == ADMIN_UI_CLIENT_ID:
            return portal_logo_path(config) or DEFAULT_LOGO_PATH
        bundled = BUNDLED_OAUTH2_ICONS.get(client_id)
        if bundled and bundled.is_file():
            return bundled
        # No favicon and no bundled icon: show the organisation logo, not Ferris.
        return portal_logo_path(config)
    return None


def set_kanidm_domain_image(image_path: Path) -> None:
    image_type = image_type_for_path(image_path)
    container_path = f"/tmp/kanidm-branding{image_path.suffix.lower() or '.img'}"
    result = kanidm_cli(
        "system",
        "domain",
        "set-image",
        container_path,
        image_type,
        "--name",
        "admin",
        mounts=[(str(image_path.resolve()), f"{container_path}:ro")],
    )
    if not cli_ok(result):
        raise RuntimeError(
            "Could not set Kanidm portal image: "
            f"{cli_output(result).strip()[:500]}"
        )


def set_kanidm_oauth2_image(client_id: str, image_path: Path) -> None:
    image_type = image_type_for_path(image_path)
    container_path = f"/tmp/kanidm-branding-{client_id}{image_path.suffix.lower() or '.img'}"
    result = kanidm_cli(
        "system",
        "oauth2",
        "set-image",
        client_id,
        container_path,
        image_type,
        "--name",
        "idm_admin",
        mounts=[(str(image_path.resolve()), f"{container_path}:ro")],
    )
    if not cli_ok(result):
        raise RuntimeError(
            f"Could not set OAuth2 image for {client_id!r}: "
            f"{cli_output(result).strip()[:500]}"
        )


def apply_portal_branding(config: dict) -> None:
    branding = branding_settings(config)
    if branding is None:
        return

    display_name = str(branding.get("display_name") or "").strip()
    if not display_name:
        display_name = default_display_name(str(config["kanidm"]["domain"]))
    named = kanidm_cli(
        "system",
        "domain",
        "set-displayname",
        display_name,
        "--name",
        "admin",
    )
    if not cli_ok(named):
        raise RuntimeError(
            "Could not set Kanidm portal display name: "
            f"{cli_output(named).strip()[:500]}"
        )

    logo_path = portal_logo_path(config)
    if logo_path is None:
        return
    set_kanidm_domain_image(logo_path)
    print(f"  Portal branding: {display_name}")


def apply_oauth2_client_image(config: dict, client: dict) -> None:
    client_id = str(client.get("client_id") or "").strip()
    if not client_id:
        return
    try:
        image_path = resolve_oauth2_client_image(config, client)
    except (OSError, ValueError) as exc:
        print(
            f"Warning: could not resolve OAuth2 image for {client_id!r}: {exc}",
            file=sys.stderr,
        )
        return
    if not image_path:
        print(
            f"Warning: no icon for OAuth2 client {client_id!r}; "
            "the Applications page will show the generic application icon.",
            file=sys.stderr,
        )
        return
    try:
        set_kanidm_oauth2_image(client_id, image_path)
    except RuntimeError as exc:
        print(
            f"Warning: could not set OAuth2 image for {client_id!r}: {exc}",
            file=sys.stderr,
        )
        return
    if image_path in BUNDLED_OAUTH2_ICONS.values():
        print(f"  OAuth2 icon set: {client_id} (bundled; favicon unavailable)")
    elif image_path == portal_logo_path(config):
        print(f"  OAuth2 icon set: {client_id} (organisation logo; favicon unavailable)")
    else:
        print(f"  OAuth2 icon set: {client_id}")


def load_engine_oidc_clients() -> list[Any]:
    directory = INTEGRATION_DIR / "oidc-clients.d"
    if not directory.is_dir():
        return []
    clients: list[Any] = []
    for path in sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml")):
        data = load_yaml(path)
        if isinstance(data, dict) and data.get("client_id"):
            clients.append(data)
    return clients


def merge_oidc_clients(engine_clients: list[Any], operator_clients: list[Any]) -> list[Any]:
    by_id: dict[str, dict[str, Any]] = {}
    for client in engine_clients:
        if not isinstance(client, dict):
            continue
        client_id = str(client.get("client_id") or "").strip()
        if client_id:
            by_id[client_id] = dict(client)
    for client in operator_clients:
        if not isinstance(client, dict):
            continue
        client_id = str(client.get("client_id") or "").strip()
        if not client_id:
            continue
        if client_id in by_id:
            merged = dict(by_id[client_id])
            merged.update({key: value for key, value in client.items() if value not in (None, "")})
            by_id[client_id] = merged
        else:
            by_id[client_id] = dict(client)
    return list(by_id.values())


def admin_ui_config(config: dict) -> dict:
    section = config.get("admin_ui")
    return section if isinstance(section, dict) else {}


def admin_ui_enabled(config: dict) -> bool:
    return not branding_disabled(admin_ui_config(config).get("enabled", True))


def admin_ui_domain(config: dict) -> str:
    """Admin UI host: explicit override, else admin.<organisation domain>."""
    domain = str(admin_ui_config(config).get("domain") or "").strip()
    if domain:
        return domain.rstrip("/")
    return f"admin.{org_mail_domain(str(config['kanidm']['domain']))}"


def admin_ui_external_url(config: dict) -> str:
    return kanidm_origin(admin_ui_domain(config))


def admin_ui_oidc_client(config: dict) -> dict:
    """Built-in confidential client for the admin UI; operator entries override it."""
    external = admin_ui_external_url(config)
    return {
        "client_id": ADMIN_UI_CLIENT_ID,
        "client_name": "Kanidm Admin UI",
        "landing_url": external,
        "redirect_uris": [f"{external}/api/auth/callback"],
        "scopes": list(ADMIN_UI_SCOPES),
    }


def oidc_clients(config: dict) -> list[Any]:
    oidc = config.get("oidc") or {}
    operator: list[Any] = []
    if to_bool(oidc.get("enabled", True)) or (oidc.get("clients") or []):
        clients = oidc.get("clients") or []
        if isinstance(clients, list):
            operator = clients
    engine = [] if managed_is_false(oidc) else load_engine_oidc_clients()
    merged = merge_oidc_clients(engine, operator)
    if admin_ui_enabled(config):
        merged = merge_oidc_clients([admin_ui_oidc_client(config)], merged)
    return merged


def _client_group_list(config: dict, key: str) -> list[str]:
    """Group names OAuth2 clients declare under ``key`` (groups / operator_groups)."""
    names: list[str] = []
    for client in oidc_clients(config):
        if not isinstance(client, dict):
            continue
        raw = client.get(key) or []
        if not isinstance(raw, list):
            continue
        for name in raw:
            group = str(name or "").strip()
            if group and group not in names:
                names.append(group)
    return names


def client_groups(config: dict) -> list[str]:
    """Groups an app needs to exist, e.g. for its claim map (Nextcloud admins)."""
    return _client_group_list(config, "groups")


def operator_groups(config: dict) -> list[str]:
    """Groups the first configured user (the operator) joins, declared by app clients."""
    return _client_group_list(config, "operator_groups")


def configured_groups(config: dict) -> list[str]:
    groups: list[str] = []
    seen: set[str] = set()
    # Apps declare the groups they need on their OAuth2 client (easydeploy-engine
    # sidecars), so a workspace only gets groups for apps it runs.
    for name in list(config.get("groups") or []) + client_groups(config):
        group = str(name or "").strip()
        if group and group not in seen:
            seen.add(group)
            groups.append(group)
    for user in config.get("users") or []:
        if not isinstance(user, dict):
            continue
        for name in user.get("groups") or []:
            group = str(name or "").strip()
            if group and group not in seen:
                seen.add(group)
                groups.append(group)
    for group in operator_groups(config):
        if group not in seen:
            seen.add(group)
            groups.append(group)
    return groups


def user_groups(config: dict, user: dict, *, is_operator: bool) -> list[str]:
    """A user's groups from deploy.yaml, plus client operator_groups for the operator."""
    names = [str(name or "").strip() for name in user.get("groups") or []]
    if is_operator:
        names.extend(operator_groups(config))
    return list(dict.fromkeys(name for name in names if name))


def compose_file_paths(config: dict) -> list[Path]:
    files = [COMPOSE_DIR / "docker-compose.yml"]
    admin_files: list[str] = []
    if admin_ui_enabled(config):
        admin_files.append("admin-ui.yml")
    if proxy_mode(config) == "integrate":
        files.append(COMPOSE_DIR / "integrate.yml")
        if admin_files:
            admin_files.append("admin-ui-integrate.yml")
    else:
        files.append(COMPOSE_DIR / "caddy.yml")
    files.extend(COMPOSE_DIR / name for name in admin_files)
    if BRANDING_COMPOSE_PATH.is_file():
        files.append(BRANDING_COMPOSE_PATH)
    return files


def derive_compose_files(config: dict) -> list[str]:
    files = ["docker-compose.yml"]
    integrate = proxy_mode(config) == "integrate"
    files.append("integrate.yml" if integrate else "caddy.yml")
    if admin_ui_enabled(config):
        files.append("admin-ui.yml")
        if integrate:
            files.append("admin-ui-integrate.yml")
    return files


def backup_secret_keys(config: dict) -> tuple[str, ...]:
    """BORG_PASSPHRASE lives in secrets.yaml when backups are enabled (shared contract v1)."""
    backup = config.get("backup")
    if isinstance(backup, dict) and to_bool(backup.get("enabled")):
        return ("BORG_PASSPHRASE",)
    return ()


def load_or_create_secrets(config: dict | None = None) -> dict:
    if config is None:
        config = {}
    if SECRETS_PATH.is_file():
        data = load_yaml(SECRETS_PATH)
    else:
        data = {}
    for key in SECRET_KEYS + backup_secret_keys(config):
        if key not in data or not str(data.get(key) or "").strip():
            data[key] = secrets.token_urlsafe(16 if key == "ADMIN_PASSWORD" else 24)
    save_yaml(SECRETS_PATH, data)
    SECRETS_PATH.chmod(0o600)
    return data


def render_template(template: str, values: dict[str, str]) -> str:
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    if "{{" in rendered:
        missing = sorted({part.split("}")[0] for part in rendered.split("{{")[1:]})
        raise ValueError(f"Unresolved template placeholders: {', '.join(missing)}")
    return rendered


def build_server_toml(config: dict) -> str:
    domain = str(config["kanidm"]["domain"]).strip()
    origin = kanidm_origin(domain)
    ldap_bind = "[::]:3636" if to_bool((config.get("kanidm") or {}).get("ldap", True)) else ""
    lines = [
        'bindaddress = "[::]:8443"',
        'db_path = "/data/kanidm.db"',
        'tls_chain = "/data/chain.pem"',
        'tls_key = "/data/key.pem"',
        f'domain = "{domain}"',
        f'origin = "{origin}"',
        "trust_x_forward_for = false",
        'log_level = "info"',
    ]
    if ldap_bind:
        lines.append(f'ldapbindaddress = "{ldap_bind}"')
    return "\n".join(lines) + "\n"


def build_client_toml(domain: str) -> str:
    return (
        f'uri = "https://kanidm:8443"\n'
        f"verify_ca = false\n"
        f"# Public origin is {kanidm_origin(domain)}\n"
    )


def kanidm_client_config_path(data_dir: Path) -> Path:
    return data_dir / KANIDM_CLIENT_CONFIG_BASENAME


def kanidm_tokens_path(data_dir: Path) -> Path:
    return data_dir / KANIDM_TOKENS_BASENAME


def ensure_kanidm_cli_state(data_dir: Path) -> None:
    tokens = kanidm_tokens_path(data_dir)
    reset_tokens = not tokens.is_file()
    if tokens.is_file():
        try:
            token_data = json.loads(tokens.read_text() or "{}")
            reset_tokens = not isinstance(token_data.get("instances"), dict)
        except (json.JSONDecodeError, AttributeError):
            reset_tokens = True
    if reset_tokens:
        tokens.write_text('{"instances": {}}\n')
    tokens.chmod(0o600)


def kanidm_cli_volume_mounts(data_dir: str | Path) -> list[str]:
    root = Path(data_dir)
    ensure_kanidm_cli_state(root)
    config = kanidm_client_config_path(root)
    tokens = kanidm_tokens_path(root)
    if not config.is_file():
        raise FileNotFoundError(f"Missing Kanidm client config: {config}")
    return [
        "-v",
        f"{config}:/root/.config/kanidm:ro",
        "-v",
        f"{tokens}:/root/.cache/kanidm_tokens",
    ]


def generate_tls_material(data_dir: Path, domain: str) -> bool:
    """Ensure a local-CA-signed server certificate exists. Returns True when replaced.

    Kanidm's TLS material is a two-tier setup: a long-lived local CA (ca.pem +
    ca-key.pem) signs the server certificate (key.pem; chain.pem carries the leaf
    plus the CA so the full chain is served). Clients that verify strictly trust
    the CA — rustls rejects both self-signed end-entity certificates used as
    their own anchor (UnknownIssuer) and CA:TRUE certificates presented as a
    server certificate (CaUsedAsEndEntity), so only this shape is portable.
    """
    ca = data_dir / "ca.pem"
    ca_key = data_dir / "ca-key.pem"
    chain = data_dir / "chain.pem"
    key = data_dir / "key.pem"
    had_server_cert = chain.is_file() and key.is_file() and chain.stat().st_size > 0

    if not (ca.is_file() and ca_key.is_file()):
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
                "-days", "3650", "-nodes",
                "-keyout", str(ca_key), "-out", str(ca),
                "-subj", "/CN=kanidm-easy-deploy local CA",
            ],
            check=True,
            capture_output=True,
        )
        ca.chmod(0o644)
        ca_key.chmod(0o600)

    trusted = False
    if had_server_cert:
        trusted = (
            subprocess.run(
                ["openssl", "verify", "-CAfile", str(ca), str(chain)],
                check=False,
                capture_output=True,
            ).returncode
            == 0
        )
    if had_server_cert and trusted:
        return False

    hostfs.ensure_writable_directory(data_dir)
    csr = data_dir / "kanidm-leaf.csr"
    ext = data_dir / "kanidm-leaf.ext"
    subprocess.run(
        [
            "openssl", "req", "-new", "-newkey", "rsa:2048", "-sha256", "-nodes",
            "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={domain}",
        ],
        check=True,
        capture_output=True,
    )
    ext.write_text(
        f"subjectAltName=DNS:{domain},DNS:kanidm,DNS:localhost,IP:127.0.0.1\n"
        "basicConstraints=critical,CA:FALSE\n"
    )
    subprocess.run(
        [
            "openssl", "x509", "-req", "-sha256", "-days", "3650",
            "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key),
            "-CAcreateserial", "-extfile", str(ext), "-out", str(chain),
        ],
        check=True,
        capture_output=True,
    )
    csr.unlink(missing_ok=True)
    ext.unlink(missing_ok=True)
    key.chmod(0o600)
    chain.chmod(0o644)
    return had_server_cert


def https_origin(value: Any) -> str:
    """Normalize a hostname or URL to `https://host`."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" in text:
        scheme, rest = text.split("://", 1)
        if scheme.lower() not in {"http", "https"}:
            return ""
        host = rest.split("/")[0].split("?")[0].split("#")[0].strip().lower()
    else:
        host = text.split("/")[0].split("?")[0].split("#")[0].strip().lower()
    if not host or any(char in host for char in " @\\"):
        return ""
    return f"https://{host}"


def unique_https_origins(values: Any) -> list[str]:
    origins: list[str] = []
    seen: set[str] = set()
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return origins
    for item in values:
        origin = https_origin(item)
        if origin and origin not in seen:
            seen.add(origin)
            origins.append(origin)
    return origins


def apply_engine_embed_sidecar(config: dict, sidecar_path: Path | None = None) -> None:
    """Merge parents allowed to iframe the login UI (Bulwark webmail)."""
    path = sidecar_path or EMBED_SIDECAR
    embed = config.get("embed")
    if embed is None:
        embed = {}
    elif not isinstance(embed, dict):
        return
    if managed_is_false(embed):
        return
    extra: list[Any] = []
    if path.is_file():
        sidecar = load_yaml(path)
        if isinstance(sidecar, dict):
            extra = sidecar.get("frame_ancestors") or []
    current = embed.get("frame_ancestors") or []
    merged = unique_https_origins(list(current) + list(extra))
    if merged:
        target = config.setdefault("embed", {})
        if isinstance(target, dict):
            target["frame_ancestors"] = merged


def embed_frame_ancestors(config: dict) -> list[str]:
    embed = config.get("embed") or {}
    if not isinstance(embed, dict):
        return []
    self_origin = https_origin((config.get("kanidm") or {}).get("domain"))
    return [origin for origin in unique_https_origins(embed.get("frame_ancestors")) if origin != self_origin]


def _site_label(host: str) -> str:
    """Registrable-domain guess (last two labels) for a same-site CORP decision."""
    labels = [label for label in host.lower().split(".") if label]
    if len(labels) >= 2:
        return ".".join(labels[-2:])
    return ".".join(labels)


def corp_for_frame_ancestors(domain: str, ancestors: list[str]) -> str:
    """CORP value that still lets the configured parents embed the login page."""
    site = _site_label(str(domain).split("/")[0])
    for origin in ancestors:
        host = origin.removeprefix("https://").split("/")[0]
        if _site_label(host) != site:
            return "cross-origin"
    return "same-site"


def kanidm_portal_caddy_block(domain: str, frame_ancestors: list[str] | None = None) -> str:
    ancestors = [item for item in (frame_ancestors or []) if item]
    framing = ""
    if ancestors:
        policy = " ".join(["'self'", *ancestors])
        corp = corp_for_frame_ancestors(domain, ancestors)
        # Kanidm sends frame-ancestors 'none' (twice) and CORP same-origin, so a
        # webmail iframe cannot show the OAuth login. Relax both only for the
        # parents this install explicitly allows.
        framing = (
            "\n"
            '        header_down Content-Security-Policy "frame-ancestors \'none\'" '
            f'"frame-ancestors {policy}"\n'
            f"        header_down Cross-Origin-Resource-Policy {corp}"
        )
    return f"""# kanidm-easy-deploy — identity portal
{domain} {{
    reverse_proxy https://kanidm:8443 {{
        transport http {{
            tls_insecure_skip_verify
        }}
        header_up Host {{host}}
        header_up X-Forwarded-Host {{host}}
        header_up X-Forwarded-Proto {{scheme}}
        # Kanidm 1.7.x rejects malformed X-Forwarded-For; use the proxy TCP
        # address instead (trust_x_forward_for = false in server.toml).
        header_up -X-Forwarded-For{framing}
    }}
    encode gzip
    log
}}"""


def admin_ui_caddy_block(domain: str) -> str:
    return f"""# kanidm-easy-deploy — admin UI
{domain} {{
    reverse_proxy admin-ui:8080
    encode gzip
    log
}}"""


def render_caddyfile(config: dict) -> None:
    domain = str(config["kanidm"]["domain"])
    block = kanidm_portal_caddy_block(domain, embed_frame_ancestors(config))
    rendered = render_template(
        CADDY_TEMPLATE.read_text(),
        {
            "IDM_DOMAIN_BLOCK": block.strip(),
            "ADMIN_UI_DOMAIN_BLOCK": (
                admin_ui_caddy_block(admin_ui_domain(config)).strip()
                if admin_ui_enabled(config)
                else ""
            ),
        },
    )
    CADDYFILE.parent.mkdir(parents=True, exist_ok=True)
    CADDYFILE.write_text(rendered + "\n")


def render_integration_fragment(config: dict) -> None:
    domain = str(config["kanidm"]["domain"])
    INTEGRATION_DIR.mkdir(parents=True, exist_ok=True)
    fragment = kanidm_portal_caddy_block(domain, embed_frame_ancestors(config))
    if admin_ui_enabled(config):
        fragment += "\n" + admin_ui_caddy_block(admin_ui_domain(config))
    INTEGRATION_CADDY_FRAGMENT.write_text(fragment + "\n")


def write_compose_env(config: dict, secrets: dict) -> None:
    kanidm = config["kanidm"]
    image = f"{kanidm.get('image', 'docker.io/kanidm/server')}:{kanidm.get('tag', DEFAULT_KANIDM_TAG)}"
    tools = f"{kanidm.get('tools_image', 'docker.io/kanidm/tools')}:{kanidm.get('tools_tag', kanidm.get('tag', DEFAULT_KANIDM_TAG))}"
    lines = [
        f"KANIDM_IMAGE={image}",
        f"KANIDM_TOOLS_IMAGE={tools}",
        f"KANIDM_DATA_DIR={kanidm['data_dir']}",
    ]
    if proxy_mode(config) == "standalone":
        lines.append(f"KED_CADDYFILE={CADDYFILE.resolve()}")
    if admin_ui_enabled(config):
        admin = admin_ui_config(config)
        admin_image = (
            f"{admin.get('image', ADMIN_UI_DEFAULT_IMAGE)}:{admin.get('tag', ADMIN_UI_DEFAULT_TAG)}"
        )
        lines.extend(
            [
                f"ADMIN_UI_IMAGE={admin_image}",
                "ADMIN_UI_KANIDM_URL=https://kanidm:8443",
                f"ADMIN_UI_KANIDM_PUBLIC_URL={kanidm_origin(str(kanidm['domain']))}",
                f"ADMIN_UI_EXTERNAL_URL={admin_ui_external_url(config)}",
                f"ADMIN_UI_ADMIN_GROUP={str(admin.get('admin_group') or ADMIN_UI_DEFAULT_ADMIN_GROUP)}",
                f"ADMIN_UI_OIDC_ISSUER_URL={kanidm_issuer_url(str(kanidm['domain']), ADMIN_UI_CLIENT_ID)}",
                f"ADMIN_UI_API_TOKEN={secrets.get('ADMIN_UI_API_TOKEN') or ''}",
                f"ADMIN_UI_COOKIE_SECRET={secrets.get('ADMIN_UI_COOKIE_SECRET') or ''}",
                f"ADMIN_UI_OIDC_SECRET={secrets.get(f'OIDC_SECRET_{ADMIN_UI_CLIENT_ID.upper()}') or ''}",
            ]
        )
    COMPOSE_ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    COMPOSE_ENV_PATH.write_text("\n".join(lines) + "\n")
    COMPOSE_ENV_PATH.chmod(0o600)


def render_runtime_artifacts(config: dict, secrets: dict) -> bool:
    kanidm = config["kanidm"]
    data_dir = hostfs.ensure_writable_directory(kanidm["data_dir"])
    tls_regenerated = generate_tls_material(data_dir, str(kanidm["domain"]))
    (data_dir / "server.toml").write_text(build_server_toml(config))
    client_config = build_client_toml(str(kanidm["domain"]))
    kanidm_client_config_path(data_dir).write_text(client_config)
    # Legacy alias; the kanidm CLI reads ~/.config/kanidm, not client.toml.
    (data_dir / "client.toml").write_text(client_config)
    ensure_kanidm_cli_state(data_dir)
    if proxy_mode(config) == "integrate":
        render_integration_fragment(config)
    else:
        render_caddyfile(config)
    write_compose_env(config, secrets)
    render_kanidm_image_overrides(config)
    identity = {
        "provider": "kanidm",
        "domain": str(kanidm["domain"]),
        "origin": kanidm_origin(str(kanidm["domain"])),
        "ldap_url": "ldaps://kanidm:3636",
        "ldap_base_dn": ldap_base_dn(str(kanidm["domain"])),
        "ldap_bind_dn": "dn=token",
        "account_url": kanidm_origin(str(kanidm["domain"])) + "/",
    }
    write_sidecar(INTEGRATION_DIR / "identity.yaml", identity)


def write_sidecar(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Generated by kanidm-easy-deploy. Re-apply the kit after domain changes.\n"
    )
    path.write_text(header + yaml.safe_dump(data, default_flow_style=False, sort_keys=False))


def stop_standalone_caddy() -> None:
    if subprocess.run(["docker", "inspect", "kanidm_caddy"], capture_output=True).returncode == 0:
        print("Stopping standalone kanidm_caddy (integrate mode uses easydeploy-engine Caddy)…")
        subprocess.run(["docker", "stop", "kanidm_caddy"], check=False)
        subprocess.run(["docker", "rm", "kanidm_caddy"], check=False)


def ensure_docker_network(name: str) -> None:
    if subprocess.run(["docker", "network", "inspect", name], capture_output=True).returncode != 0:
        subprocess.run(["docker", "network", "create", name], check=True)


def docker_compose_cmd() -> list[str]:
    if shutil.which("docker"):
        result = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return ["docker", "compose"]
    compose = shutil.which("docker-compose")
    if compose:
        return [compose]
    raise RuntimeError("Docker Compose v2 is required (docker compose)")


def run_compose(*args: str) -> None:
    cmd = docker_compose_cmd()
    for compose_file in compose_file_paths(load_config()):
        cmd.extend(["-f", str(compose_file)])
    cmd.extend(args)
    env = os.environ.copy()
    env["COMPOSE_PROJECT_NAME"] = COMPOSE_PROJECT_NAME
    if COMPOSE_ENV_PATH.is_file():
        for line in COMPOSE_ENV_PATH.read_text().splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    subprocess.run(cmd, cwd=COMPOSE_DIR, check=True, env=env)


def kanidm_cli(
    *args: str,
    password: str | None = None,
    input_text: str | None = None,
    mounts: list[tuple[str, str]] | None = None,
) -> subprocess.CompletedProcess[str]:
    config = load_config()
    kanidm = config["kanidm"]
    tools = f"{kanidm.get('tools_image', 'docker.io/kanidm/tools')}:{kanidm.get('tools_tag', kanidm.get('tag', DEFAULT_KANIDM_TAG))}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "kanidm-net",
        *kanidm_cli_volume_mounts(kanidm["data_dir"]),
    ]
    for host_path, container_path in mounts or []:
        cmd.extend(["-v", f"{host_path}:{container_path}"])
    if password:
        cmd.extend(["-e", f"KANIDM_PASSWORD={password}"])
    cmd.extend([tools, "kanidm", *args])
    return subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _kanidmd_admin(
    name: str,
    subcommand: str,
    *,
    scripting: bool = False,
    use_exec: bool = True,
) -> subprocess.CompletedProcess[str]:
    config = load_config()
    image = f"{config['kanidm'].get('image', 'docker.io/kanidm/server')}:{config['kanidm'].get('tag', DEFAULT_KANIDM_TAG)}"
    base_cmd = ["kanidmd"]
    if scripting:
        base_cmd.append("scripting")
    base_cmd.extend([subcommand, name])
    if not scripting:
        base_cmd.extend(["-c", "/data/server.toml"])
    if use_exec:
        cmd = ["docker", "exec", "-i", "kanidm", *base_cmd]
    else:
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            "-v",
            f"{config['kanidm']['data_dir']}:/data",
            image,
            *base_cmd,
        ]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )


def recovered_password(result: subprocess.CompletedProcess[str]) -> str:
    output = f"{result.stdout}\n{result.stderr}"
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and str(value.get("output") or "").strip():
            return str(value["output"]).strip()
    match = re.search(r'new_password:\s*"([^"]+)"', output)
    return match.group(1) if match else ""


def recover_account(name: str) -> str:
    """Recover a break-glass account and return Kanidm's generated password."""
    # Kanidm 1.11+ uses the machine-readable scripting interface.
    result = _kanidmd_admin(name, "recover-account", scripting=True, use_exec=True)
    if result.returncode == 0:
        generated = recovered_password(result)
        if generated:
            return generated
        raise RuntimeError(
            f"Kanidm recovered {name!r} but its generated password could not be parsed:\n"
            f"{result.stdout}\n{result.stderr}"
        )

    detail = (result.stderr or result.stdout or "").strip()
    # Kanidm <= 1.8 uses the legacy command.
    result = _kanidmd_admin(name, "recover-account", use_exec=True)
    if result.returncode == 0:
        generated = recovered_password(result)
        if generated:
            return generated
        raise RuntimeError(
            f"Kanidm recovered {name!r} but its generated password could not be parsed:\n"
            f"{result.stdout}\n{result.stderr}"
        )
    detail = (result.stderr or result.stdout or detail).strip()

    # Kanidm 1.7.3: repeat recover-account can duplicate account_valid_from; the
    # release notes say to disable then recover when recover fails.
    disable = _kanidmd_admin(name, "disable-account", use_exec=True)
    if disable.returncode == 0:
        retry = _kanidmd_admin(name, "recover-account", use_exec=True)
        if retry.returncode == 0:
            generated = recovered_password(retry)
            if generated:
                return generated
        detail = (retry.stderr or retry.stdout or detail).strip()

    fallback = _kanidmd_admin(name, "recover-account", use_exec=False)
    if fallback.returncode != 0:
        if _kanidmd_admin(name, "disable-account", use_exec=False).returncode == 0:
            fallback = _kanidmd_admin(name, "recover-account", use_exec=False)
    if fallback.returncode == 0:
        generated = recovered_password(fallback)
        if generated:
            return generated

    raise RuntimeError(
        f"Failed to recover Kanidm account {name!r}:\n{detail}\n{fallback.stderr or fallback.stdout}"
    )


def cli_output(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout or ''}\n{result.stderr or ''}"


def cli_ok(result: subprocess.CompletedProcess[str], *ok_fragments: str) -> bool:
    combined = cli_output(result).lower()
    if any(fragment in combined for fragment in ok_fragments):
        return True
    # Some Kanidm CLI commands historically return exit code 0 even when the
    # operation failed. Treat logged errors as failures too.
    has_logged_error = bool(re.search(r"(?m)\bERROR\b", cli_output(result)))
    return result.returncode == 0 and not has_logged_error


def cli_exists(result: subprocess.CompletedProcess[str]) -> bool:
    """True when a get/list command found an existing Kanidm entry.

    Kanidm 1.11 prints ``No matching group 'name'`` and exits 0 when a group
    is absent. That is not an error line, so it must be detected on its own.
    """
    combined = cli_output(result).lower()
    if any(
        fragment in combined
        for fragment in (
            "nomatchingentries",
            "item not found",
            "no matching",
        )
    ):
        return False
    return cli_ok(result)


def cli_json_field(result: subprocess.CompletedProcess[str], *fields: str) -> str:
    """Extract a string field from Kanidm JSON output."""
    output = result.stdout or ""

    def find_field(value: Any) -> str:
        if isinstance(value, dict):
            for field in fields:
                field_value = value.get(field)
                if isinstance(field_value, str) and field_value.strip():
                    return field_value.strip()
                if field_value is not None:
                    nested = find_field(field_value)
                    if nested:
                        return nested
            for nested_value in value.values():
                nested = find_field(nested_value)
                if nested:
                    return nested
        elif isinstance(value, list):
            for item in value:
                nested = find_field(item)
                if nested:
                    return nested
        return ""

    # Kanidm 1.11 emits pretty-printed, multi-line JSON.
    try:
        parsed = json.loads(output.strip())
    except json.JSONDecodeError:
        parsed = None
    if parsed is not None:
        value = find_field(parsed)
        if value:
            return value

    # Retain support for one JSON object per output line.
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        found = find_field(value)
        if found:
            return found

    # Last resort for JSON mixed with non-JSON diagnostic lines.
    for field in fields:
        match = re.search(
            rf'"{re.escape(field)}"\s*:\s*"((?:\\.|[^"\\])*)"',
            output,
        )
        if match:
            try:
                return json.loads(f'"{match.group(1)}"')
            except json.JSONDecodeError:
                return match.group(1)
    return ""


def login_idm_admin(password: str) -> subprocess.CompletedProcess[str]:
    return kanidm_cli("login", "--name", "idm_admin", password=password)


def login_admin(password: str) -> subprocess.CompletedProcess[str]:
    return kanidm_cli("login", "--name", "admin", password=password)


def ensure_idm_admin_login(password: str) -> str:
    """Login with the configured secret, recovering only on a fresh/stale account."""
    login = login_idm_admin(password)
    if cli_ok(login):
        return password
    try:
        generated_password = recover_account("idm_admin")
    except RuntimeError as exc:
        print(f"Warning: could not recover idm_admin: {exc}", file=sys.stderr)
        return ""

    secrets_data = load_yaml(SECRETS_PATH)
    secrets_data["IDM_ADMIN_PASSWORD"] = generated_password
    save_yaml(SECRETS_PATH, secrets_data)
    SECRETS_PATH.chmod(0o600)

    retry = login_idm_admin(generated_password)
    if cli_ok(retry):
        print("Updated IDM_ADMIN_PASSWORD in secrets.yaml after Kanidm recovery.")
        return generated_password
    print(
        "Warning: kanidm CLI login as idm_admin failed. "
        f"{(retry.stderr or retry.stdout or '').strip()[:400]}",
        file=sys.stderr,
    )
    return ""


def ensure_admin_login(password: str) -> str:
    """Login with the system admin account (required for domain branding)."""
    login = login_admin(password)
    if cli_ok(login):
        return password
    try:
        generated_password = recover_account("admin")
    except RuntimeError as exc:
        print(f"Warning: could not recover admin: {exc}", file=sys.stderr)
        return ""

    secrets_data = load_yaml(SECRETS_PATH)
    secrets_data["ADMIN_PASSWORD"] = generated_password
    save_yaml(SECRETS_PATH, secrets_data)
    SECRETS_PATH.chmod(0o600)

    retry = login_admin(generated_password)
    if cli_ok(retry):
        print("Updated ADMIN_PASSWORD in secrets.yaml after Kanidm recovery.")
        return generated_password
    print(
        "Warning: kanidm CLI login as admin failed. "
        f"{(retry.stderr or retry.stdout or '').strip()[:400]}",
        file=sys.stderr,
    )
    return ""


def credential_status(username: str) -> subprocess.CompletedProcess[str]:
    return kanidm_cli(
        "person",
        "credential",
        "status",
        username,
        "--name",
        "idm_admin",
    )


def create_enrollment_link(username: str, domain: str) -> str:
    """Create a one-day web enrollment link for a person without credentials."""
    result = kanidm_cli(
        "person",
        "credential",
        "create-reset-token",
        username,
        "--ttl",
        "86400",
        "--name",
        "idm_admin",
    )
    if not cli_ok(result):
        # Kanidm <= 1.8 accepted TTL as a positional argument.
        result = kanidm_cli(
            "person",
            "credential",
            "create-reset-token",
            username,
            "86400",
            "--name",
            "idm_admin",
        )
    if not cli_ok(result):
        print(
            f"Warning: could not create enrollment link for {username!r}: "
            f"{(result.stderr or result.stdout or '').strip()[:300]}",
            file=sys.stderr,
        )
        return ""
    output = f"{result.stdout}\n{result.stderr}"
    link = next(
        (
            line.split("This link:", 1)[1].strip()
            for line in output.splitlines()
            if "This link:" in line
        ),
        "",
    )
    if link:
        # The CLI connects on the internal Docker hostname, but users need the
        # public origin in the enrollment URL.
        link = link.replace("https://kanidm:8443", kanidm_origin(domain))
    return link


def save_enrollment_links(links: dict[str, str], credentialed: set[str]) -> None:
    path = STATE_DIR / "enrollment-links.yaml"
    existing = load_yaml(path) if path.is_file() else {}
    for username in credentialed:
        existing.pop(username, None)
    existing.update(links)
    if not existing:
        if path.is_file():
            path.unlink()
        return
    save_yaml(path, existing)
    path.chmod(0o600)


def bootstrap_identity(config: dict, secrets: dict) -> None:
    """Create the first person, groups, OIDC clients, and LDAP token."""
    print("Bootstrapping Kanidm identity (idm_admin, groups, OIDC, LDAP)…")
    idm_admin_password = ensure_idm_admin_login(secrets["IDM_ADMIN_PASSWORD"])
    if not idm_admin_password:
        raise RuntimeError(
            "Kanidm bootstrap cannot authenticate as idm_admin; refusing to "
            "report a partially configured deployment.\n"
            "For Kanidm 1.11+, recover manually with:\n"
            "  docker exec kanidm kanidmd scripting recover-account idm_admin\n"
            "Then copy the generated password into IDM_ADMIN_PASSWORD in "
            ".kanidm-easy-deploy/secrets.yaml."
        )
    secrets["IDM_ADMIN_PASSWORD"] = idm_admin_password
    admin_password = ensure_admin_login(secrets["ADMIN_PASSWORD"])
    if not admin_password:
        raise RuntimeError(
            "Kanidm bootstrap cannot authenticate as admin; portal branding "
            "requires the system admin account.\n"
            "For Kanidm 1.11+, recover manually with:\n"
            "  docker exec kanidm kanidmd scripting recover-account admin\n"
            "Then copy the generated password into ADMIN_PASSWORD in "
            ".kanidm-easy-deploy/secrets.yaml."
        )
    secrets["ADMIN_PASSWORD"] = admin_password
    apply_portal_branding(config)

    for group in configured_groups(config):
        existing_group = kanidm_cli("group", "get", group, "--name", "idm_admin")
        if not cli_exists(existing_group):
            created = kanidm_cli("group", "create", group, "--name", "idm_admin")
            if not cli_ok(created, "already exists", "duplicate", "attributeuniqueness"):
                raise RuntimeError(
                    f"Could not create group {group!r}: "
                    f"{cli_output(created).strip()[:500]}"
                )

    enrollment_links: dict[str, str] = {}
    credentialed: set[str] = set()
    operator_seen = False
    for user in config.get("users") or []:
        if not isinstance(user, dict):
            continue
        username = str(user.get("username") or "").strip()
        if not username:
            continue
        is_operator = not operator_seen
        operator_seen = True
        display = str(user.get("display_name") or username)
        email = person_mail_address(
            username,
            str(user.get("email") or ""),
            str(config["kanidm"]["domain"]),
        )
        if str(user.get("password") or "").strip():
            password_note = (
                f"Note: users[{username!r}].password is not applied to web login. "
                "Kanidm uses a one-time enrollment link to set portal/OIDC credentials."
            )
        else:
            password_note = ""
        existing_person = kanidm_cli("person", "get", username, "--name", "idm_admin")
        if not cli_exists(existing_person):
            created = kanidm_cli(
                "person", "create", username, display, "--name", "idm_admin"
            )
            if not cli_ok(created, "already exists", "duplicate", "attributeuniqueness"):
                raise RuntimeError(
                    f"Could not create person {username!r}: "
                    f"{cli_output(created).strip()[:500]}"
                )
        if email:
            kanidm_cli(
                "person", "update", username, "--mail", email,
                "--name", "idm_admin",
            )
        kanidm_cli("person", "posix", "set", username, "--name", "idm_admin")
        for name in user_groups(config, user, is_operator=is_operator):
            added = kanidm_cli(
                "group", "add-members", name, username,
                "--name", "idm_admin",
            )
            if not cli_ok(added, "already", "duplicate", "members already"):
                raise RuntimeError(
                    f"Could not add {username!r} to group {name!r}: "
                    f"{cli_output(added).strip()[:500]}"
                )
        status = credential_status(username)
        if not cli_ok(status) or "no credentials" in f"{status.stdout}\n{status.stderr}".lower():
            if password_note:
                print(password_note, file=sys.stderr)
            link = create_enrollment_link(username, str(config["kanidm"]["domain"]))
            if link:
                enrollment_links[username] = link
        else:
            credentialed.add(username)

    # Let LDAP/Unix authentication use the person's primary password when no
    # separate POSIX password exists.
    kanidm_cli(
        "group",
        "account-policy",
        "allow-primary-cred-fallback",
        "mail-users",
        "true",
    )
    save_enrollment_links(enrollment_links, credentialed)

    kanidm_cli("system", "domain", "set-ldap-allow-unix-password-bind", "true")
    ensure_ldap_token(secrets)
    ensure_ldap_mail_read()
    if admin_ui_enabled(config):
        ensure_admin_ui_cookie_secret(secrets)
        ensure_admin_ui_service_account(secrets)
        ensure_admin_ui_admin_members(config)
    apply_oauth2_clients(config, secrets)
    write_stalwart_identity_secrets(secrets)


def parse_api_token(result: subprocess.CompletedProcess[str]) -> str:
    secret = cli_json_field(result, "result", "token", "secret")
    if secret:
        return secret
    # Compatibility with older Kanidm text output.
    value = (result.stdout or "").strip().splitlines()
    secret = next(
        (
            line.strip()
            for line in reversed(value)
            if line.strip()
            and " " not in line.strip()
            and not line.strip().startswith(("{", "}"))
            and "success" not in line.lower()
            and "displayed once" not in line.lower()
        ),
        "",
    )
    return secret


def looks_like_api_token(value: str) -> bool:
    """Kanidm API tokens are compact JWS (three dot-separated parts); the seeded placeholder is not."""
    return value.count(".") == 2 and all(value.split("."))


def list_api_token_ids(account: str, label: str) -> list[str]:
    status = kanidm_cli(
        "service-account", "api-token", "status", account, "--name", "idm_admin"
    )
    if not cli_ok(status):
        return []
    ids: list[str] = []
    token_id = ""
    for raw in (status.stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("token: "):
            line = line[len("token: "):]
        if line.startswith("token_id:"):
            token_id = line.split(":", 1)[1].strip()
        elif line.startswith("label:") and token_id:
            if line.split(":", 1)[1].strip() == label:
                ids.append(token_id)
            token_id = ""
    return ids


def destroy_api_tokens(account: str, token_ids: list[str]) -> None:
    for token_id in token_ids:
        result = kanidm_cli(
            "service-account", "api-token", "destroy", account, token_id,
            "--name", "idm_admin",
        )
        if not cli_ok(result):
            print(
                f"Warning: could not remove old API token {token_id} from {account}: "
                f"{cli_output(result).strip()[:300]}",
                file=sys.stderr,
            )


def ensure_ldap_token(secrets: dict) -> None:
    current = str(secrets.get("LDAP_TOKEN") or "").strip()
    if current and str(secrets.get("LDAP_TOKEN_CREATED") or ""):
        return
    if looks_like_api_token(current):
        secrets["LDAP_TOKEN_CREATED"] = "1"
        save_yaml(SECRETS_PATH, secrets)
        return
    existing = kanidm_cli(
        "service-account", "get", "stalwart-ldap", "--name", "idm_admin"
    )
    if not cli_exists(existing):
        account = kanidm_cli(
            "service-account",
            "create",
            "stalwart-ldap",
            "Stalwart LDAP",
            "idm_admins",
            "--name",
            "idm_admin",
        )
        if not cli_ok(account, "already exists", "duplicate", "attributeuniqueness"):
            raise RuntimeError(
                "Could not create stalwart-ldap service account: "
                f"{cli_output(account).strip()[:800]}"
            )
        existing = kanidm_cli(
            "service-account", "get", "stalwart-ldap", "--name", "idm_admin"
        )
        if not cli_exists(existing):
            raise RuntimeError(
                "Created stalwart-ldap but it is still missing: "
                f"{cli_output(existing).strip()[:800]}"
            )
    stale_ids = list_api_token_ids("stalwart-ldap", "stalwart")
    token = kanidm_cli(
        "-o", "json",
        "service-account", "api-token", "generate",
        "stalwart-ldap", "stalwart", "--name", "idm_admin",
    )
    if not cli_ok(token):
        raise RuntimeError(
            "Could not generate stalwart-ldap API token: "
            f"{cli_output(token).strip()[:800]}"
        )
    secret = parse_api_token(token)
    if not secret:
        raise RuntimeError(
            "Kanidm generated an LDAP API token but its value could not be parsed:\n"
            f"{cli_output(token).strip()[:800]}"
        )
    secrets["LDAP_TOKEN"] = secret
    secrets["LDAP_TOKEN_CREATED"] = "1"
    save_yaml(SECRETS_PATH, secrets)
    destroy_api_tokens("stalwart-ldap", stale_ids)


def ensure_ldap_mail_read() -> None:
    """Kanidm treats mail as PII; Stalwart's login filter needs to see it."""
    for group in ("idm_mail_servers", "idm_people_pii_read"):
        added = kanidm_cli(
            "group", "add-members", group, "stalwart-ldap", "--name", "idm_admin"
        )
        if not cli_ok(added, "already", "duplicate", "members already"):
            raise RuntimeError(
                f"Could not add stalwart-ldap to {group}: "
                f"{cli_output(added).strip()[:500]}"
            )


def ensure_admin_ui_cookie_secret(secrets: dict) -> None:
    """Persistent AES-GCM session key for the admin UI (base64 of 32 random bytes)."""
    if str(secrets.get("ADMIN_UI_COOKIE_SECRET") or "").strip():
        return
    secrets["ADMIN_UI_COOKIE_SECRET"] = base64.b64encode(os.urandom(32)).decode()
    save_yaml(SECRETS_PATH, secrets)


def ensure_admin_ui_service_account(secrets: dict) -> None:
    """Create the admin UI service account and generate its read-write API token."""
    if str(secrets.get("ADMIN_UI_API_TOKEN") or "").strip():
        return
    existing = kanidm_cli(
        "service-account", "get", ADMIN_UI_SERVICE_ACCOUNT, "--name", "idm_admin"
    )
    if not cli_exists(existing):
        created = kanidm_cli(
            "service-account",
            "create",
            ADMIN_UI_SERVICE_ACCOUNT,
            "Kanidm Admin UI",
            ADMIN_UI_DEFAULT_ADMIN_GROUP,
            "--name",
            "idm_admin",
        )
        if not cli_ok(created, "already exists", "duplicate", "attributeuniqueness"):
            raise RuntimeError(
                f"Could not create {ADMIN_UI_SERVICE_ACCOUNT} service account: "
                f"{cli_output(created).strip()[:800]}"
            )
    membership = kanidm_cli(
        "group",
        "add-members",
        ADMIN_UI_DEFAULT_ADMIN_GROUP,
        ADMIN_UI_SERVICE_ACCOUNT,
        "--name",
        "idm_admin",
    )
    if not cli_ok(membership, "already", "duplicate", "members already"):
        raise RuntimeError(
            f"Could not add {ADMIN_UI_SERVICE_ACCOUNT} to {ADMIN_UI_DEFAULT_ADMIN_GROUP}: "
            f"{cli_output(membership).strip()[:500]}"
        )
    stale_ids = list_api_token_ids(ADMIN_UI_SERVICE_ACCOUNT, "admin-ui")
    token = kanidm_cli(
        "-o",
        "json",
        "service-account",
        "api-token",
        "generate",
        ADMIN_UI_SERVICE_ACCOUNT,
        "admin-ui",
        "--readwrite",
        "--name",
        "idm_admin",
    )
    if not cli_ok(token):
        raise RuntimeError(
            f"Could not generate {ADMIN_UI_SERVICE_ACCOUNT} API token: "
            f"{cli_output(token).strip()[:800]}"
        )
    secret = parse_api_token(token)
    if not secret:
        raise RuntimeError(
            f"Kanidm generated an {ADMIN_UI_SERVICE_ACCOUNT} API token but its value "
            f"could not be parsed:\n{cli_output(token).strip()[:800]}"
        )
    secrets["ADMIN_UI_API_TOKEN"] = secret
    save_yaml(SECRETS_PATH, secrets)
    destroy_api_tokens(ADMIN_UI_SERVICE_ACCOUNT, stale_ids)


def ensure_admin_ui_admin_members(config: dict) -> None:
    """Admin UI logins require admin_group membership; enroll the initial people."""
    group = str(admin_ui_config(config).get("admin_group") or ADMIN_UI_DEFAULT_ADMIN_GROUP)
    for user in config.get("users") or []:
        if not isinstance(user, dict):
            continue
        username = str(user.get("username") or "").strip()
        if not username:
            continue
        added = kanidm_cli(
            "group", "add-members", group, username, "--name", "idm_admin"
        )
        if not cli_ok(added, "already", "duplicate", "members already"):
            raise RuntimeError(
                f"Could not add {username!r} to {group!r}: "
                f"{cli_output(added).strip()[:500]}"
            )


def apply_oauth2_clients(config: dict, secrets: dict) -> None:
    domain = str(config["kanidm"]["domain"])
    clients = oidc_clients(config)
    if not clients:
        print(
            "Warning: no OIDC client definitions found. In an engine deployment, "
            "check .kanidm-easy-deploy/integration/oidc-clients.d/ and ensure the "
            "application services are enabled in easydeploy-engine/engine.yaml.",
            file=sys.stderr,
        )
        return
    for client in clients:
        if not isinstance(client, dict):
            continue
        client_id = str(client.get("client_id") or "").strip()
        if not client_id:
            continue
        name = str(client.get("client_name") or client_id)
        landing = str(client.get("landing_url") or "").strip()
        redirects = [str(item).strip() for item in (client.get("redirect_uris") or []) if str(item).strip()]
        if not landing and redirects:
            landing = redirects[0].rsplit("/", 1)[0] if redirects[0].count("/") > 2 else redirects[0]
        if not landing:
            print(f"Warning: OIDC client {client_id!r} has no landing_url/redirect_uris; skipped.", file=sys.stderr)
            continue
        public = to_bool(client.get("public"))
        existing = kanidm_cli("system", "oauth2", "get", client_id, "--name", "idm_admin")
        if not cli_exists(existing):
            if public:
                created = kanidm_cli(
                    "system", "oauth2", "create-public", client_id, name, landing,
                    "--name", "idm_admin",
                )
            else:
                created = kanidm_cli(
                    "system", "oauth2", "create", client_id, name, landing,
                    "--name", "idm_admin",
                )
            if not cli_ok(created):
                raise RuntimeError(
                    f"Could not create OAuth2 client {client_id!r}: "
                    f"{(created.stderr or created.stdout or '').strip()[:500]}"
                )
        else:
            kanidm_cli(
                "system", "oauth2", "set-landing-url", client_id, landing,
                "--name", "idm_admin",
            )
            kanidm_cli(
                "system", "oauth2", "set-displayname", client_id, name,
                "--name", "idm_admin",
            )
        for url in redirects:
            result = kanidm_cli(
                "system", "oauth2", "add-redirect-url", client_id, url,
                "--name", "idm_admin",
            )
            if not cli_ok(result, "already", "duplicate"):
                raise RuntimeError(
                    f"Could not add redirect URL to OAuth2 client {client_id!r}: "
                    f"{(result.stderr or result.stdout or '').strip()[:500]}"
                )
        scopes = [str(item) for item in (client.get("scopes") or DEFAULT_OIDC_SCOPES) if str(item).strip()]
        scope_group = str(client.get("scope_group") or "idm_all_persons").strip() or "idm_all_persons"
        if scopes:
            result = kanidm_cli(
                "system", "oauth2", "update-scope-map", client_id,
                scope_group, *scopes, "--name", "idm_admin",
            )
            if not cli_ok(result):
                raise RuntimeError(
                    f"Could not configure scopes for OAuth2 client {client_id!r}: "
                    f"{(result.stderr or result.stdout or '').strip()[:500]}"
                )
            # Only the configured group may sign in: drop maps left by an
            # earlier scope_group (or Kanidm's idm_all_persons default).
            for stale in oauth2_scope_map_groups(client_id):
                if stale != scope_group:
                    kanidm_cli(
                        "system", "oauth2", "delete-scope-map", client_id,
                        stale, "--name", "idm_admin",
                    )
        if to_bool(client.get("require_mfa")):
            ensure_group_requires_mfa(scope_group, label=name)
        if to_bool(client.get("prefer_short_username", True)):
            kanidm_cli(
                "system", "oauth2", "prefer-short-username", client_id,
                "--name", "idm_admin",
            )
        apply_oauth2_claim_maps(client_id, client)
        if to_bool(client.get("legacy_crypto")):
            kanidm_cli("system", "oauth2", "warning-enable-legacy-crypto", client_id)
        if to_bool(client.get("disable_pkce")):
            kanidm_cli("system", "oauth2", "warning-insecure-client-disable-pkce", client_id)
        if not public:
            shown = kanidm_cli(
                "-o", "json", "system", "oauth2", "show-basic-secret", client_id,
                "--name", "idm_admin",
            )
            value = cli_json_field(shown, "secret", "result")
            if not value:
                secret = (shown.stdout or "").strip().splitlines()
                value = next((line.strip() for line in reversed(secret) if line.strip() and not line.lower().startswith("name")), "")
            if value:
                secrets[f"OIDC_SECRET_{client_id.upper()}"] = value
                save_yaml(SECRETS_PATH, secrets)
                write_consumer_secret(client_id, value, domain)
        verified = kanidm_cli(
            "system", "oauth2", "get", client_id, "--name", "idm_admin"
        )
        if not cli_ok(verified):
            raise RuntimeError(
                f"OAuth2 client {client_id!r} could not be verified after apply: "
                f"{(verified.stderr or verified.stdout or '').strip()[:500]}"
            )
        apply_oauth2_client_image(config, client)
        print(f"  OIDC client ready: {client_id} → {landing}")
    remove_stale_oauth2_clients({str(item.get("client_id") or "").strip() for item in clients if isinstance(item, dict)})


def _json_attrs(result: subprocess.CompletedProcess[str]) -> dict:
    """attrs of the entry a ``kanidm -o json ... get`` printed, or {}."""
    for line in reversed((result.stdout or "").strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("attrs"), dict):
            return data["attrs"]
    return {}


def _entry_name(value: str) -> str:
    """'tailnet-users@idm.example.com: {...}' or 'alice@idm.example.com' → the bare name."""
    return value.split(":", 1)[0].split("@", 1)[0].strip()


def oauth2_scope_map_groups(client_id: str) -> list[str]:
    shown = kanidm_cli("-o", "json", "system", "oauth2", "get", client_id, "--name", "idm_admin")
    return [_entry_name(str(item)) for item in _json_attrs(shown).get("oauth2_rs_scope_map") or []]


# Kanidm's credential-type-minimum values, weakest first.
CREDENTIAL_TYPES = ("any", "mfa", "passkey", "attested_passkey")
MFA_PENDING_PREFIX = "MFA pending for"


def _requires_mfa(attrs: dict) -> bool:
    values = [str(item) for item in attrs.get("credential_type_minimum") or []]
    return any(value in CREDENTIAL_TYPES[1:] for value in values)


def person_has_mfa(username: str) -> bool | None:
    """True with a passkey or password + TOTP, False with a password alone,
    None before the person has set any credential (enrollment then has to
    meet the group's minimum)."""
    attrs = _json_attrs(kanidm_cli("-o", "json", "person", "get", username, "--name", "idm_admin"))
    if attrs.get("passkeys") or attrs.get("attested_passkeys"):
        return True
    if not attrs.get("primary_credential"):
        return None
    status = cli_output(credential_status(username))
    lines = [line.strip() for line in status.splitlines()]
    if "totp:" not in lines:
        return False
    after = lines[lines.index("totp:") + 1:]
    return bool(after) and after[0].startswith("*")


def ensure_group_requires_mfa(group: str, *, label: str) -> None:
    """Require a passkey or password + TOTP for the members of ``group``.

    Kanidm applies the strictest minimum of all of a person's groups, and a
    minimum above someone's credential blocks every sign-in they make, so the
    minimum is only raised once every member already meets it. Otherwise the
    people still missing a second factor are listed and nothing changes.
    """
    attrs = _json_attrs(kanidm_cli("-o", "json", "group", "get", group, "--name", "idm_admin"))
    if _requires_mfa(attrs) or _requires_mfa(
        _json_attrs(kanidm_cli("-o", "json", "group", "get", "idm_all_persons", "--name", "idm_admin"))
    ):
        print(f"  {label}: sign-in requires a passkey or password + TOTP.")
        return
    members = sorted({_entry_name(str(item)) for key in ("member", "dynmember") for item in attrs.get(key) or []})
    lacking = [member for member in members if person_has_mfa(member) is False]
    if lacking:
        print(
            f"{MFA_PENDING_PREFIX} {label}: {', '.join(lacking)} "
            "(add a passkey or TOTP in the account settings; until then a password is enough).",
            file=sys.stderr,
        )
        return
    enabled = kanidm_cli("group", "account-policy", "enable", group, "--name", "idm_admin")
    raised = kanidm_cli(
        "group", "account-policy", "credential-type-minimum", group, "mfa", "--name", "idm_admin"
    )
    if cli_ok(enabled, "already") and cli_ok(raised):
        print(f"  {label}: now requires a passkey or password + TOTP for {group!r}.")
    else:
        print(
            f"Warning: could not require MFA for {group!r}: {cli_output(raised).strip()[:300]}",
            file=sys.stderr,
        )


STALE_OAUTH2_CLIENT_IDS = ("stalwart", ADMIN_UI_CLIENT_ID)


def remove_stale_oauth2_clients(active_ids: set[str]) -> None:
    """Drop leftover clients from earlier wiring (confidential `stalwart` vs public `stalwart-webui`)."""
    clients_dir = INTEGRATION_DIR / "oidc-clients.d"
    for stale in STALE_OAUTH2_CLIENT_IDS:
        if stale in active_ids:
            continue
        sidecar = clients_dir / f"{stale}.yaml"
        if sidecar.is_file():
            sidecar.unlink()
            print(f"  Removed stale OIDC sidecar {sidecar.name}")
        existing = kanidm_cli("system", "oauth2", "get", stale, "--name", "idm_admin")
        if not cli_exists(existing):
            continue
        deleted = kanidm_cli("system", "oauth2", "delete", stale, "--name", "idm_admin")
        if not cli_ok(deleted, "nomatchingentries", "no matching", "item not found"):
            raise RuntimeError(
                f"Could not delete stale OAuth2 client {stale!r}: "
                f"{cli_output(deleted).strip()[:500]}"
            )
        print(f"  Removed stale OAuth2 client {stale}")


def oauth2_claim_maps_for(client_id: str, client: dict) -> list[dict]:
    raw = client.get("claim_maps")
    if isinstance(raw, list) and raw:
        return [item for item in raw if isinstance(item, dict)]
    if client_id == "opencloud" or client_id.startswith("opencloud-"):
        return DEFAULT_OPENCLOUD_CLAIM_MAPS
    return []


def apply_oauth2_claim_maps(client_id: str, client: dict) -> None:
    """Map Kanidm groups to application role strings (not UUID/SPN groups claims)."""
    for claim_map in oauth2_claim_maps_for(client_id, client):
        claim = str(claim_map.get("claim") or "").strip()
        if not claim:
            continue
        join = str(claim_map.get("join") or "array").strip() or "array"
        joined = kanidm_cli(
            "system", "oauth2", "update-claim-map-join", client_id, claim, join,
            "--name", "idm_admin",
        )
        if not cli_ok(joined, "already"):
            raise RuntimeError(
                f"Could not set claim-map join for {client_id!r} {claim!r}: "
                f"{cli_output(joined).strip()[:500]}"
            )
        for mapping in claim_map.get("mappings") or []:
            if not isinstance(mapping, dict):
                continue
            group = str(mapping.get("group") or "").strip()
            values = [
                str(item).strip()
                for item in (mapping.get("values") or [])
                if str(item).strip()
            ]
            if not group or not values:
                continue
            mapped = kanidm_cli(
                "system", "oauth2", "update-claim-map",
                client_id, claim, group, *values, "--name", "idm_admin",
            )
            if not cli_ok(mapped, "already"):
                raise RuntimeError(
                    f"Could not map {group!r} onto {client_id!r} claim {claim!r}: "
                    f"{cli_output(mapped).strip()[:500]}"
                )


def write_consumer_secret(client_id: str, secret: str, domain: str) -> None:
    """Publish confidential-client secrets so sibling kits can finish OIDC wiring."""
    write_sidecar(INTEGRATION_DIR / "oidc-secrets.d" / f"{client_id}.yaml", {"client_secret": secret})
    if client_id == "matrix" or client_id.startswith("matrix-"):
        sibling = PROJECT_ROOT.parent / "matrix-easy-deploy" / ".matrix-easy-deploy" / "integration" / "oidc-provider.yaml"
        if sibling.parent.is_dir() or sibling.is_file():
            existing = load_yaml(sibling) if sibling.is_file() else {}
            existing.setdefault("provider", "kanidm")
            existing.setdefault("name", "Kanidm")
            existing.setdefault("issuer", kanidm_issuer_url(domain, client_id))
            existing.setdefault("client_id", client_id)
            existing["client_secret"] = secret
            write_sidecar(sibling, existing)
    if client_id == "stalwart" or client_id.startswith("stalwart-"):
        sibling = (
            PROJECT_ROOT.parent
            / "stalwart-easy-deploy"
            / ".stalwart-easy-deploy"
            / "integration"
            / "identity-provider.yaml"
        )
        if sibling.is_file():
            existing = load_yaml(sibling)
            existing.setdefault("oidc", {})
            if isinstance(existing["oidc"], dict):
                existing["oidc"]["client_secret"] = secret
            write_sidecar(sibling, existing)


def kanidm_server_image(config: dict) -> str:
    kanidm = config["kanidm"]
    return f"{kanidm.get('image', 'docker.io/kanidm/server')}:{kanidm.get('tag', DEFAULT_KANIDM_TAG)}"


def kanidm_container_health() -> str:
    result = subprocess.run(
        ["docker", "inspect", "kanidm", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{end}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return (result.stdout or "").strip()


def kanidm_healthcheck_ok() -> bool:
    result = subprocess.run(
        ["docker", "exec", "kanidm", "/sbin/kanidmd", "healthcheck"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


REINDEX_MARKER_NAME = ".easydeploy-reindexed"


def database_reindex_needed(logs: str, *, marker_exists: bool, kanidm_tag: str) -> bool:
    """Kanidm 1.11.0 and 1.11.1 can pass healthchecks with a missing credential index.

    The first sign-in then fails with Error Code: Backend. Reindex once per data
    directory. Later applies skip it, including when the old warning is still in
    the container log.
    """
    if marker_exists:
        return False
    if "YOU MUST REINDEX YOUR DATABASE" in logs:
        return True
    return kanidm_tag.startswith("1.11.")


def reindex_database_offline(config: dict) -> None:
    """Offline reindex — fixes some 1.11.x fresh-install index issues."""
    data_dir = str(config["kanidm"]["data_dir"])
    image = kanidm_server_image(config)
    print("Stopping Kanidm for offline database reindex…")
    subprocess.run(["docker", "stop", "kanidm"], check=False)
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{data_dir}:/data",
            image,
            "kanidmd",
            "database",
            "reindex",
            "-c",
            "/data/server.toml",
        ],
        check=True,
    )


def mark_database_reindexed(config: dict) -> None:
    marker = Path(config["kanidm"]["data_dir"]) / REINDEX_MARKER_NAME
    marker.write_text("reindexed\n", encoding="utf-8")


def kanidm_container_logs() -> str:
    result = subprocess.run(
        ["docker", "logs", "kanidm"],
        capture_output=True,
        text=True,
        check=False,
    )
    return f"{result.stdout or ''}\n{result.stderr or ''}"


def wait_for_kanidm_ready(timeout_sec: int = 300) -> None:
    """Wait until the server responds to health checks (Docker or kanidmd healthcheck)."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        health = kanidm_container_health()
        if health == "healthy" or kanidm_healthcheck_ok():
            return
        if health == "unhealthy":
            break
        time.sleep(5)
    raise RuntimeError(
        "Kanidm did not become healthy in time. "
        "Check: docker logs kanidm"
    )


def reindex_and_restart(config: dict) -> None:
    reindex_database_offline(config)
    mark_database_reindexed(config)
    run_compose("up", "-d", "--remove-orphans")
    wait_for_kanidm_ready()


def start_kanidm_stack() -> None:
    run_compose("up", "-d", "--remove-orphans")
    config = load_config()
    try:
        wait_for_kanidm_ready()
    except RuntimeError:
        print("Kanidm healthcheck failed; trying offline database reindex (common on 1.11.x fresh installs)…")
        reindex_and_restart(config)
        return
    tag = str(config["kanidm"].get("tag") or DEFAULT_KANIDM_TAG)
    marker = Path(config["kanidm"]["data_dir"]) / REINDEX_MARKER_NAME
    if database_reindex_needed(
        kanidm_container_logs(),
        marker_exists=marker.is_file(),
        kanidm_tag=tag,
    ):
        print("Kanidm database indexes are incomplete. Reindexing before sign-in…")
        reindex_and_restart(config)


def write_stalwart_identity_secrets(secrets: dict) -> None:
    sibling = (
        PROJECT_ROOT.parent
        / "stalwart-easy-deploy"
        / ".stalwart-easy-deploy"
        / "integration"
        / "identity-provider.yaml"
    )
    if not sibling.is_file():
        return
    existing = load_yaml(sibling)
    token = str(secrets.get("LDAP_TOKEN") or "").strip()
    if token:
        existing.setdefault("ldap", {})
        if isinstance(existing["ldap"], dict):
            existing["ldap"]["bind_secret"] = token
    write_sidecar(sibling, existing)


def reconcile_runtime(skip_pull: bool = False, tls_regenerated: bool = False) -> None:
    config = load_config()
    secrets = load_yaml(SECRETS_PATH)
    mode = proxy_mode(config)
    ensure_docker_network("kanidm-net")
    if mode == "integrate":
        net = integrate_network_name(config)
        if net != DEFAULT_INTEGRATE_NETWORK:
            print(
                f"Warning: custom integrate network {net!r} is not yet supported in compose/integrate.yml; "
                f"using {DEFAULT_INTEGRATE_NETWORK}",
                file=sys.stderr,
            )
        ensure_docker_network(DEFAULT_INTEGRATE_NETWORK)
        stop_standalone_caddy()
    if not skip_pull:
        print("Pulling Kanidm stack images…")
        run_compose("pull")
    print("Starting Kanidm stack…")
    start_kanidm_stack()
    if tls_regenerated:
        print("Restarting kanidm to load the regenerated TLS certificate…")
        subprocess.run(["docker", "restart", "kanidm"], check=True)
        wait_for_kanidm_ready()
    bootstrap_identity(config, secrets)
    if admin_ui_enabled(config):
        # The OIDC client secret and API token only exist after bootstrap; re-render
        # compose.env and recreate admin-ui so the container runs with real values.
        write_compose_env(config, secrets)
        missing = admin_ui_secret_gaps(secrets)
        if missing:
            raise RuntimeError(
                "Admin UI is enabled but these secrets are missing after bootstrap: "
                + ", ".join(missing)
                + ". The OIDC client secret is fetched from the kanidm_admin_ui "
                "client while registering it — check the apply output above for OIDC "
                "client errors, then re-run bash apply.sh."
            )
        if tls_regenerated:
            # admin-ui caches the CA file at startup; recreate it after a cert change.
            run_compose("up", "-d", "--remove-orphans", "--force-recreate", "admin-ui")
        else:
            run_compose("up", "-d", "--remove-orphans")


def admin_ui_secret_gaps(secrets: dict) -> list[str]:
    """Admin UI env values that are still missing after bootstrap."""
    required = {
        "ADMIN_UI_API_TOKEN": secrets.get("ADMIN_UI_API_TOKEN"),
        "ADMIN_UI_COOKIE_SECRET": secrets.get("ADMIN_UI_COOKIE_SECRET"),
        "ADMIN_UI_OIDC_SECRET": secrets.get(f"OIDC_SECRET_{ADMIN_UI_CLIENT_ID.upper()}"),
    }
    return [name for name, value in required.items() if not str(value or "").strip()]


def print_summary(config: dict, secrets: dict) -> None:
    kanidm = config["kanidm"]
    domain = kanidm["domain"]
    print()
    print("=== Deployment summary ===")
    print(f"Kanidm portal:   https://{domain}")
    print(f"OIDC issuer:     {kanidm_origin(domain)}/oauth2/openid/<client_id>")
    print(f"LDAP:            ldaps://kanidm:3636  base {ldap_base_dn(domain)}")
    print(f"Data directory:  {kanidm['data_dir']}")
    print(f"Secrets file:    {SECRETS_PATH}")
    print(f"idm_admin pass:  {secrets.get('IDM_ADMIN_PASSWORD')}  (people/groups/OIDC)")
    print(f"admin pass:      {secrets.get('ADMIN_PASSWORD')}  (domain branding)")
    admin = (config.get("users") or [{}])[0]
    username = admin.get("username", "operator")
    print(f"Person account:  {username} (portal + apps)")
    enrollment_path = STATE_DIR / "enrollment-links.yaml"
    if enrollment_path.is_file():
        links = load_yaml(enrollment_path)
        if links.get(username):
            print(f"Enrollment link: {links[username]}")
    print("  idm_admin is for break-glass admin only; use the person account above for daily login.")
    clients = oidc_clients(config)
    if clients:
        print(f"OIDC clients:    {', '.join(str(item.get('client_id')) for item in clients if isinstance(item, dict))}")
    if admin_ui_enabled(config):
        print(f"Admin UI:        {admin_ui_external_url(config)}  (login: members of {str(admin_ui_config(config).get('admin_group') or ADMIN_UI_DEFAULT_ADMIN_GROUP)})")
    if proxy_mode(config) == "integrate":
        print(f"Proxy mode:      integrate (Caddy fragment: {INTEGRATION_CADDY_FRAGMENT})")
        print("                 Run easydeploy-engine apply.sh to refresh the shared Caddy.")
    else:
        print("Proxy mode:      standalone (local kanidm_caddy on :443)")
    print()
    print("Kanidm is the source of truth for users, groups, and authentication.")
    print("Create further people with: bash kanidm-cli.sh person create … --name idm_admin")
    print()


def validate_backup_config(config_path: Path = DEPLOY_PATH) -> None:
    """Surface shared backup: block validation errors (easydeploy-lib backup_config)."""
    if not config_path.exists():
        return
    load_backup_settings(config_path)


def reconcile_backup_schedule() -> str:
    """Keep the automatic backup systemd timer in sync with deploy.yaml."""
    plan = load_plan(PROJECT_ROOT)
    return reconcile_backup_timer(PROJECT_ROOT, DEPLOY_PATH, plan["timer_name"])


def apply_configuration(*, skip_runtime: bool = False, skip_pull: bool = False) -> None:
    config = load_config()
    validate_config(config)
    validate_backup_config()
    secrets = load_or_create_secrets(config)
    tls_regenerated = render_runtime_artifacts(config, secrets)
    if not skip_runtime:
        reconcile_runtime(skip_pull=skip_pull, tls_regenerated=tls_regenerated)
    elif tls_regenerated:
        print(
            "Warning: TLS material was regenerated; run a full apply (or bash start.sh) "
            "so kanidm and the admin-ui load the new certificate.",
            file=sys.stderr,
        )
    schedule = reconcile_backup_schedule()
    if not skip_runtime:
        from scripts.update import record_current_lock

        record_current_lock()
    if not edlog.is_quiet():
        print_summary(config, secrets)
        print(f"Backup schedule: {schedule}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply kanidm-easy-deploy configuration")
    parser.add_argument("--skip-runtime", action="store_true")
    parser.add_argument("--skip-pull", action="store_true")
    args = parser.parse_args()
    try:
        apply_configuration(skip_runtime=args.skip_runtime, skip_pull=args.skip_pull)
    except (FileNotFoundError, ValueError, RuntimeError, PermissionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
