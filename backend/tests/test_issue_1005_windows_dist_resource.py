"""#1005 regression pin: the Windows platform config drops bundle resources.

Tauri merges platform configs (tauri.windows.conf.json) over the base
tauri.conf.json by REPLACING arrays wholesale - not appending. #988 added
"../dist/**/*" to the base bundle.resources so the LAN thin client's
frontend ships in the installer, but the Windows override (created for
#817) still listed only the backend resources: the Windows installer
shipped no frontend at all, and every LAN page request answered
"LAN hosting is on but no frontend build (dist/) is available" (rc.65).
No CI job builds the Windows bundle, so the only guard is this contract:
the Windows resource list must be a superset of the base list, and the
LAN frontend entry must exist in both.
"""

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CONF = REPO_ROOT / "src-tauri" / "tauri.conf.json"
WINDOWS_CONF = REPO_ROOT / "src-tauri" / "tauri.windows.conf.json"


def _resources(path: Path) -> list[str]:
    conf = json.loads(path.read_text(encoding="utf-8"))
    return conf["bundle"]["resources"]


def test_windows_resource_list_is_a_superset_of_base():
    """Any resource shipped by the base config must also ship on Windows.

    Tauri's platform merge replaces the resources array, so a base-only
    entry silently vanishes from the Windows installer (#1005). If this
    fails after adding a resource, add the same entry to
    tauri.windows.conf.json - or consciously document the exclusion here.
    """
    base = _resources(BASE_CONF)
    windows = _resources(WINDOWS_CONF)
    missing = [entry for entry in base if entry not in windows]
    assert not missing, (
        f"tauri.windows.conf.json bundle.resources is missing entries that "
        f"tauri.conf.json ships: {missing}. Platform configs REPLACE the "
        f"resources array on Windows (they do not append), so these drop "
        f"out of the Windows installer."
    )


def test_windows_bundles_the_lan_frontend_dist():
    """#988: the LAN thin client serves dist/ from the install layout.

    Pin the entry itself, not just the superset relation - the LAN page
    503s without it on every platform (backend/agent/lan_host.py
    resolve_dist_dir looks for dist/index.html beside the sidecar).
    """
    for conf in (BASE_CONF, WINDOWS_CONF):
        entries = _resources(conf)
        assert "../dist/**/*" in entries, (
            f"{conf.name} bundle.resources lost the frontend build "
            f"('../dist/**/*'); the LAN thin client would 503 every page "
            f"request in packaged installs ({conf})."
        )
