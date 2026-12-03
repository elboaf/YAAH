"""show_image: the mirror of view_image in the opposite direction.

view_image puts an image INTO the model's context so the model can see it;
show_image puts an image OUT to the user so it renders inline in the chat.
Same sources, same resolution + 5 MB cap, but the result carries
display:"inline" so the frontend renders the artwork in the message flow.

All tests are offline: local bytes + a stubbed URL downloader.
"""
import base64

import pytest

from backend.agent import imagedata, webtools

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQAB"
    "h6FO1AAAAABJRU5ErkJggg==")


@pytest.fixture()
def images_root(tmp_path, monkeypatch):
    monkeypatch.setattr(imagedata, "IMAGES_ROOT", tmp_path / "images")
    return tmp_path / "images"


async def test_local_absolute_path_png(images_root, tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(PNG)
    out = await webtools.show_image(path=str(p))
    assert "error" not in out
    assert out["display"] == "inline"
    assert (images_root / out["image"]).read_bytes() == PNG


async def test_url_kw_parameter(images_root, tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(PNG)
    # The URL keyword is accepted by the same schema, same path.
    out = await webtools.show_image(url=str(p))
    assert "error" not in out
    assert out["display"] == "inline"


async def test_home_relative_tilde_path(images_root, tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    p = tmp_path / "vm-screen.png"
    p.write_bytes(PNG)
    out = await webtools.show_image("~/vm-screen.png")
    assert "error" not in out
    assert out["display"] == "inline"
    assert out["note"].startswith("Image loaded from the local file")


async def test_workspace_relative_path(images_root, tmp_path, monkeypatch):
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "render.png").write_bytes(PNG)
    from backend.agent import tools as tools_mod

    monkeypatch.setattr(tools_mod, "workspace_root", lambda w=None: ws)
    out = await webtools.show_image("render.png", workspace=str(ws))
    assert "error" not in out
    assert out["display"] == "inline"
    assert (images_root / out["image"]).read_bytes() == PNG


async def test_default_workspace_relative_path(images_root, tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "ai-images").mkdir()
    (tmp_path / "ai-images" / "gen.png").write_bytes(PNG)
    for empty in ("", "."):
        out = await webtools.show_image("ai-images/gen.png", workspace=empty)
        assert "error" not in out, (empty, out)
        assert out["display"] == "inline"
        assert (images_root / out["image"]).read_bytes() == PNG


async def test_store_handle_resolves_regardless_of_workspace(images_root, tmp_path):
    sub = images_root / "generate_image"
    sub.mkdir(parents=True)
    (sub / "abc.png").write_bytes(PNG)
    for ws in ("", ".", str(tmp_path / "proj")):
        out = await webtools.show_image("generate_image/abc.png", workspace=ws)
        assert "error" not in out, (ws, out)
        assert out["display"] == "inline"
        assert (images_root / out["image"]).read_bytes() == PNG


async def test_file_url_form(images_root, tmp_path):
    p = tmp_path / "capture.png"
    p.write_bytes(PNG)
    out = await webtools.show_image(p.as_uri())
    assert "error" not in out
    assert out["display"] == "inline"
    assert (images_root / out["image"]).read_bytes() == PNG


async def test_missing_local_file_is_a_clean_error(images_root, tmp_path):
    out = await webtools.show_image(str(tmp_path / "nope.png"))
    assert "error" in out
    assert "not found" in out["error"]


async def test_empty_arguments_get_self_correcting_error(images_root):
    """The z.ai empty-args glitch (2026-12-03): a gateway instance dropped
    the argument deltas, so the call landed as show_image() with NO path
    and NO url. The old fallthrough answered "local image file not found:
    " - naming a file that was never passed, which sent the model hunting
    for paths and (worse) left a broken call shape in history for later
    turns to imitate. The error must say what actually happened and that
    repeating the SAME call is the fix."""
    for kwargs in ({}, {"path": ""}, {"path": "   "}, {"url": None}):
        out = await webtools.show_image(**kwargs)
        assert "error" in out, kwargs
        # Names the real failure (empty arguments), not a phantom file.
        assert "NO arguments" in out["error"], (kwargs, out["error"])
        # Tells the model the fix: repeat the same call unchanged.
        assert "REPEAT the same" in out["error"], (kwargs, out["error"])
        # Shows the correct call shape to imitate (this error text sits in
        # history as the template for the retry).
        assert 'show_image(path=' in out["error"], (kwargs, out["error"])
        # Never claims a file was "not found" - no file was ever named.
        assert "not found" not in out["error"], (kwargs, out["error"])


async def test_view_image_empty_argument_gets_self_correcting_error(images_root):
    """Same glitch on view_image: view_image() with no url must name the
    empty arguments and the retry, never a phantom missing file."""
    for url in ("", "   ", None):
        out = await webtools.view_image(url)
        assert "error" in out, url
        assert "NO arguments" in out["error"], (url, out["error"])
        assert "REPEAT the same" in out["error"], (url, out["error"])
        assert 'view_image(url=' in out["error"], (url, out["error"])
        assert "not found" not in out["error"], (url, out["error"])


def test_show_image_schema_has_no_anyof():
    """Issue #986 follow-up: the anyOf keyword inside show_image's
    parameters made small local models emit EMPTY arguments deterministically
    (6/6 empty-{}/6 on Cyber-Tiel-Coder-35B, 6/6 real args once removed;
    z.ai::glm handled both shapes fine). view_image - plain required:["url"]
    - always worked on the same model, which is how the model ended up
    'falling back' to it. The executor accepts path OR url regardless, so
    the schema now pins required:["path"] and the anyOf never comes back."""
    import json

    from backend.agent.tools import TOOLS_SCHEMA

    show = [s for s in TOOLS_SCHEMA if s["function"]["name"] == "show_image"]
    assert len(show) == 1
    params = show[0]["function"]["parameters"]
    assert "anyOf" not in params, (
        "anyOf re-introduced into show_image schema - small local models "
        "emit empty-{} arguments for anyOf-shaped schemas (issue #986)"
    )
    assert params["required"] == ["path"]
    # The url alternative spelling stays available (same source, executor
    # treats them identically).
    assert set(params["properties"]) == {"path", "url"}
    # No OTHER tool schema carries anyOf either - this repo's schemas stay
    # in the plain-JSON-Schema subset small models handle.
    for s in TOOLS_SCHEMA:
        assert "anyOf" not in s["function"].get("parameters", {}), s["function"]["name"]
    # And the schema serializes to pure JSON Schema (no Python-ism leaking).
    json.dumps(show[0])


async def test_local_non_image_bytes_rejected_by_sniff(images_root, tmp_path):
    p = tmp_path / "junk.bin"
    p.write_bytes(b"this is not an image at all")
    out = await webtools.show_image(str(p))
    assert "error" in out
    assert "not an image" in out["error"]


async def test_local_oversize_rejected(images_root, tmp_path):
    p = tmp_path / "big.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 5_000_100)
    out = await webtools.show_image(str(p))
    assert "error" in out
    assert "larger than 5 MB" in out["error"]


async def test_url_branch_still_downloads(images_root, monkeypatch):
    class FakeResp:
        headers = {"Content-Type": "image/png"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return PNG

    monkeypatch.setattr("urllib.request.urlopen",
                        lambda req, timeout: FakeResp())
    out = await webtools.show_image(url="https://example.com/x.png")
    assert "error" not in out
    assert out["display"] == "inline"
    assert out["note"].startswith("Image downloaded from the URL above")


async def test_result_is_inline_not_for_model_context(images_root, tmp_path):
    """The whole point of the tool: the result carries display:inline so the
    frontend renders it to the user, and (per loop._replay_rows) it is NOT
    re-fed into the model context on every turn - unlike view_image, whose
    result is an observation the model sees."""
    p = tmp_path / "shot.png"
    p.write_bytes(PNG)
    out = await webtools.show_image(path=str(p))
    assert out["display"] == "inline"
    assert "image" in out  # a stored rel the frontend renders inline
    assert out["url"] == str(p)  # provenance of the source
