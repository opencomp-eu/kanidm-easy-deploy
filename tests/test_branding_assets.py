"""Tests for replacing Kanidm's bundled Ferris images with the organisation logo."""

from __future__ import annotations

import brotli
import pytest
import yaml

from scripts import apply as apply_module
from scripts import branding_assets
from scripts.apply import DEFAULT_LOGO_PATH, PROJECT_ROOT, UI_ICONS_DIR

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d4944415478da63f8cfc0f01f0005000201a3e6c1c0000000"
    "0049454e44ae426082"
)


def _png_size(data: bytes) -> tuple[int, int]:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _base_config(**branding) -> dict:
    config = {"kanidm": {"domain": "idm.test.example"}}
    if branding:
        config["branding"] = branding
    return config


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(apply_module, "BRANDING_DIR", tmp_path / "branding")
    monkeypatch.setattr(apply_module, "KANIDM_IMAGES_DIR", tmp_path / "branding" / "kanidm-img")
    monkeypatch.setattr(apply_module, "BRANDING_COMPOSE_PATH", tmp_path / "compose.branding.yml")
    monkeypatch.setattr(apply_module, "_portal_logo_cache", {})
    return tmp_path


def test_svg_logo_fills_every_ferris_slot(tmp_path):
    out = tmp_path / "img"
    names = branding_assets.render_kanidm_images(DEFAULT_LOGO_PATH, out, UI_ICONS_DIR)

    logo = DEFAULT_LOGO_PATH.read_bytes()
    for slot in branding_assets.LOGO_SVG_SLOTS:
        assert (out / slot).read_bytes() == logo
        # Browsers accepting br get the .br sibling, so it must match too.
        assert brotli.decompress((out / f"{slot}.br").read_bytes()) == logo
    for slot in branding_assets.UI_ICON_SLOTS:
        assert (out / slot).read_bytes() == (UI_ICONS_DIR / slot).read_bytes()
        assert f"{slot}.br" in names
    for slot, size in branding_assets.LOGO_PNG_SLOTS.items():
        assert _png_size((out / slot).read_bytes()) == (size, size)
    assert sorted(names) == sorted(p.name for p in out.iterdir())


def test_raster_logo_is_wrapped_for_svg_slots(tmp_path):
    logo = tmp_path / "acme.png"
    logo.write_bytes(PNG_1PX)
    out = tmp_path / "img"
    branding_assets.render_kanidm_images(logo, out, UI_ICONS_DIR)

    svg = (out / "logo-square.svg").read_text()
    assert svg.startswith("<svg")
    assert "data:image/png;base64," in svg
    assert _png_size((out / "favicon.png").read_bytes()) == (64, 64)


def test_png_render_failure_keeps_svg_slots(tmp_path, monkeypatch, capsys):
    def boom(_svg, _size):
        raise RuntimeError("no rasterizer")

    monkeypatch.setattr(branding_assets, "_render_png", boom)
    out = tmp_path / "img"
    names = branding_assets.render_kanidm_images(DEFAULT_LOGO_PATH, out, UI_ICONS_DIR)

    assert "logo.svg" in names
    assert not any(name in names for name in branding_assets.LOGO_PNG_SLOTS)
    assert not (out / "favicon.png").exists()
    assert "could not render PNG icons" in capsys.readouterr().err


def test_rewrite_keeps_inode_for_bind_mounts(tmp_path):
    out = tmp_path / "img"
    branding_assets.render_kanidm_images(DEFAULT_LOGO_PATH, out, UI_ICONS_DIR)
    inode = (out / "logo.svg").stat().st_ino

    other = tmp_path / "other.svg"
    other.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>')
    branding_assets.render_kanidm_images(other, out, UI_ICONS_DIR)

    assert (out / "logo.svg").stat().st_ino == inode
    assert (out / "logo.svg").read_bytes() == other.read_bytes()


def test_compose_override_mounts_each_image(tmp_path):
    out = tmp_path / "dir with space"
    data = yaml.safe_load(branding_assets.compose_override(out, ["logo.svg", "favicon.png"]))
    volumes = data["services"]["kanidm"]["volumes"]
    assert volumes == [
        f"{(out / 'favicon.png').resolve()}:/hpkg/img/favicon.png:ro",
        f"{(out / 'logo.svg').resolve()}:/hpkg/img/logo.svg:ro",
    ]


def test_render_overrides_uses_default_logo(state):
    apply_module.render_kanidm_image_overrides(_base_config())

    assert (state / "branding" / "kanidm-img" / "logo.svg").read_bytes() == DEFAULT_LOGO_PATH.read_bytes()
    assert apply_module.BRANDING_COMPOSE_PATH.is_file()
    assert apply_module.BRANDING_COMPOSE_PATH in apply_module.compose_file_paths(
        {"kanidm": {"domain": "idm.test.example"}, "admin_ui": {"enabled": False}}
    )


def test_render_overrides_uses_configured_logo(state):
    logo = state / "acme.svg"
    logo.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2 1"/>')
    apply_module.render_kanidm_image_overrides(_base_config(logo=str(logo)))

    assert (state / "branding" / "kanidm-img" / "icon-oauth2.svg").read_bytes() == logo.read_bytes()


@pytest.mark.parametrize(
    "config",
    [
        {"kanidm": {"domain": "idm.test.example"}, "branding": False},
        _base_config(logo=False),
        _base_config(replace_kanidm_images=False),
    ],
)
def test_render_overrides_cleared_when_disabled(state, config):
    apply_module.render_kanidm_image_overrides(_base_config())
    assert apply_module.BRANDING_COMPOSE_PATH.is_file()

    apply_module.render_kanidm_image_overrides(config)

    assert not apply_module.BRANDING_COMPOSE_PATH.exists()
    assert not (state / "branding" / "kanidm-img").exists()
    assert apply_module.BRANDING_COMPOSE_PATH not in apply_module.compose_file_paths(
        {"kanidm": {"domain": "idm.test.example"}, "admin_ui": {"enabled": False}}
    )


def test_oauth2_client_without_icon_falls_back_to_logo(state, monkeypatch):
    monkeypatch.setattr(apply_module, "fetch_landing_favicon", lambda *_a, **_k: None)
    logo = state / "acme.svg"
    logo.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>')
    config = _base_config(logo=str(logo))

    client = {"client_id": "wiki", "landing_url": "https://wiki.test.example/"}
    assert apply_module.resolve_oauth2_client_image(config, client) == logo
    admin = {"client_id": "kanidm_admin_ui", "landing_url": "https://admin.test.example/"}
    assert apply_module.resolve_oauth2_client_image(config, admin) == logo
    # Bundled per-app icons still win over the organisation logo.
    for client_id in ("matrix", "nextcloud", "headscale"):
        client = {"client_id": client_id, "landing_url": f"https://{client_id}.test.example/"}
        assert apply_module.resolve_oauth2_client_image(config, client).name == f"{client_id}.svg"


def test_ui_icons_are_not_ferris():
    for slot in branding_assets.UI_ICON_SLOTS:
        svg = (PROJECT_ROOT / "assets" / "branding" / "ui-icons" / slot).read_text()
        assert svg.startswith("<svg") and len(svg) < 2048
