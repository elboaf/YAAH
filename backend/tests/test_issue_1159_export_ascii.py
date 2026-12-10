"""Issue #1159: the Markdown export 500s for non-ASCII conversation titles.

The filename filter used `str.isalnum()`, which is True for CJK, Cyrillic
and accented letters, so the safe title kept non-ASCII characters and the
latin-1 header encoder raised UnicodeEncodeError before the response left
the server. The header must now be built from ASCII only; the transcript
body stays full Unicode.
"""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from backend.main import app

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _conversation(client, title):
    """Create a titled conversation with one message; return its id."""
    cid = client.post("/api/conversations", json={"title": title}).json()["id"]
    client.post(
        f"/api/conversations/{cid}/messages",
        json={"role": "user", "content": "hello"},
    )
    return cid


@pytest.mark.parametrize(
    "title",
    [
        "\u0418\u0441\u0441\u043b\u0435\u0434\u043e\u0432\u0430\u043d\u0438\u0435 \u0441\u043b\u043e\u0442-\u043a\u044d\u0448\u0430",  # Cyrillic
        "\u65e5\u672c\u8a9e\u306e\u30bf\u30a4\u30c8\u30eb",  # CJK
        "Bug fix: \u4fee\u590d\u767b\u5f55\u95ee\u9898",  # mixed ASCII + CJK
        "caf\u00e9 r\u00e9sum\u00e9",  # accented Latin
        "\U0001f389 emoji title",  # emoji + ASCII
    ],
)
def test_export_non_ascii_title_does_not_500(client, title):
    cid = _conversation(client, title)
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown")


def test_export_non_ascii_title_header_is_ascii(client):
    cid = _conversation(client, "\u65e5\u672c\u8a9e\u306e\u30bf\u30a4\u30c8\u30eb")
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200
    # The header value must survive a strict ascii encode untouched.
    cd = r.headers["content-disposition"]
    cd.encode("ascii")
    assert "\u65e5\u672c\u8a9e" not in cd


def test_export_mixed_title_keeps_ascii_part(client):
    cid = _conversation(client, "Bug fix: \u4fee\u590d\u767b\u5f55\u95ee\u9898")
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200
    cd = r.headers["content-disposition"]
    assert "Bug fix" in cd
    assert cd.endswith('.md"')


def test_export_all_non_ascii_title_falls_back(client):
    cid = _conversation(client, "\u65e5\u672c\u8a9e")
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200
    assert 'filename="conversation.md"' in r.headers["content-disposition"]


def test_export_body_keeps_full_unicode_title(client):
    """The transcript header line keeps the real title; only the filename
    is filtered to ASCII."""
    cid = _conversation(client, "\u0418\u0441\u0441\u043b\u0435\u0434\u043e\u0432\u0430\u043d\u0438\u0435 \u0441\u043b\u043e\u0442-\u043a\u044d\u0448\u0430")
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200
    assert "# \u0418\u0441\u0441\u043b\u0435\u0434\u043e\u0432\u0430\u043d\u0438\u0435 \u0441\u043b\u043e\u0442-\u043a\u044d\u0448\u0430" in r.text


def test_export_ascii_title_unchanged(client):
    cid = _conversation(client, "My Chat 1")
    r = client.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200
    assert 'filename="My Chat 1.md"' in r.headers["content-disposition"]
