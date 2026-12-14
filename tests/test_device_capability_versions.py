import pytest

from core.device_capability_versions import (
    CapabilityManifestError,
    negotiate,
    offered_versions,
)


def test_released_iphone_manifest_keeps_its_v1_capability_versions():
    manifest = {
        "contract": 1,
        "app_version": "3.2.0",
        "os_version": "18.1",
        "timezone": "Asia/Shanghai",
        "capabilities": {
            "alarm": "authorized",
            "reminder": "denied",
            "health": "available",
        },
    }

    assert offered_versions("iphone_app", manifest) == {
        "alarm": (1,),
        "reminder": (1,),
        "health": (1,),
    }
    assert {
        name: (result.state, result.version, result.update_side)
        for name, result in negotiate(
            "iphone_app",
            manifest,
            {"alarm": (1,), "reminder": (1,), "health": (1,)},
        ).items()
    } == {
        "alarm": ("ready", 1, None),
        "reminder": ("ready", 1, None),
        "health": ("ready", 1, None),
    }


def test_version_skew_rejects_only_the_requested_capability_and_names_the_update_side():
    manifest = {
        "contract": 2,
        "capabilities": {
            "tab": {"versions": [1]},
            "download": {"versions": [2, 3]},
            "screenshot": {"versions": [3]},
        },
    }

    result = negotiate(
        "browser_extension",
        manifest,
        {
            "tab": (2,),
            "download": (1, 2),
            "screenshot": (1,),
            "upload": (1,),
        },
    )

    assert (result["tab"].state, result["tab"].update_side) == ("update_required", "device")
    assert (result["download"].state, result["download"].version) == ("ready", 2)
    assert (result["screenshot"].state, result["screenshot"].update_side) == (
        "update_required",
        "instance",
    )
    assert result["upload"].state == "unavailable"


@pytest.mark.parametrize(
    "manifest",
    [
        {"contract": 1, "capabilities": {"tab": "available"}},
        {"contract": 2, "capabilities": {"tab": {"versions": []}}},
        {"contract": 2, "capabilities": {"tab": {"versions": [0]}}},
        {"contract": 2, "capabilities": {"tab": {"versions": [1], "extra": True}}},
    ],
)
def test_new_kinds_fail_closed_on_malformed_or_legacy_capability_shapes(manifest):
    with pytest.raises(CapabilityManifestError):
        offered_versions("browser_extension", manifest)
