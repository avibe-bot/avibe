"""The OAuth management listing is evidence; model spellings are not."""

import pytest

from vibe.model_hub_runtime.adapter import _discovered_models


def listing():
    return {
        "model_family_status": "complete",
        "models": [{"id": "p/red", "tier_roles": ["flash", "pro"]}, {"id": "p/blue"}, {"id": "p/f-sonar"}],
        "model_families": [
            {
                "id": "f",
                "members": [{"id": "p/red", "level": "low"}, {"id": "p/blue", "level": "novel"}],
                "default_member_id": "p/blue",
            }
        ],
    }


def test_declared_only_future_levels_and_independent_tier_roles():
    rows = _discovered_models(listing(), "p", declared_families=True)
    assert [(m.id, m.family_id, m.family_level, m.family_default, m.tier_roles) for m in rows] == [
        ("red", "f", "low", False, ("flash", "pro")),
        ("blue", "f", "novel", True, ()),
        ("f-sonar", None, None, False, ()),
    ]


@pytest.mark.parametrize(
    "problem",
    ["missing", "duplicate_level", "reused_member", "bad_default", "duplicate_family", "contradiction"],
)
def test_inconsistent_group_preserves_all_literal_rows(problem):
    data = listing()
    family = data["model_families"][0]
    if problem == "missing":
        family["members"][1]["id"] = "p/missing"
    elif problem == "duplicate_level":
        family["members"][1]["level"] = "low"
    elif problem == "reused_member":
        data["model_families"].append({"id": "other", "members": [{"id": "p/red", "level": "high"}]})
    elif problem == "bad_default":
        family["default_member_id"] = "p/f-sonar"
    elif problem == "duplicate_family":
        data["model_families"].append(dict(family))
    else:
        data["models"][0]["family_id"] = "other"
    rows = _discovered_models(data, "p", declared_families=True)
    assert [m.id for m in rows] == [item["id"][2:] for item in data["models"]]
    assert all(m.family_id is None for m in rows)


def test_display_id_can_also_be_an_independently_registered_literal():
    data = listing()
    data["models"].append({"id": "p/f"})
    rows = _discovered_models(data, "p", declared_families=True)
    assert [(r.id, r.family_id) for r in rows] == [("red", "f"), ("blue", "f"), ("f-sonar", None), ("f", None)]


def test_no_family_authority_on_another_provider_or_an_old_listing():
    assert all(m.family_id is None for m in _discovered_models(listing(), "p"))
    data = listing()
    del data["model_families"]
    assert all(m.family_id is None for m in _discovered_models(data, "p", declared_families=True))
