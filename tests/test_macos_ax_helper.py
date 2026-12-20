"""Unit tests for the stdlib macOS Accessibility (AX) + CGEvent click helper."""
from __future__ import annotations

from scripts import macos_ax_helper as ax


def _sample_nodes() -> list[ax.AXNode]:
    return [
        ax.AXNode(
            role="AXButton",
            subrole="AXCloseButton",
            depth=1,
            in_web_area=False,
            dom_id="",
            identifier="",
            labels=("Close",),
            frame=(11, 43, 16, 16),
            actions=("AXPress",),
        ),
        ax.AXNode(
            role="AXPopUpButton",
            subrole="",
            depth=7,
            in_web_area=True,
            dom_id="",
            identifier="",
            labels=("v3.2.15rc6",),
            frame=(136, 667, 97, 28),
            actions=("AXPress", "AXShowMenu"),
        ),
        ax.AXNode(
            role="AXButton",
            subrole="",
            depth=5,
            in_web_area=True,
            dom_id="retry",
            identifier="",
            labels=("Try again",),
            frame=(420, 380, 110, 34),
            actions=("AXPress",),
        ),
        ax.AXNode(
            role="AXButton",
            subrole="",
            depth=6,
            in_web_area=True,
            dom_id="",
            identifier="",
            labels=("Custom no-press button",),
            frame=(200, 300, 80, 30),
            actions=("AXShowMenu",),
        ),
    ]


def test_match_nodes_filters_semantically_by_role_webarea_dom_id_and_label():
    nodes = _sample_nodes()

    retry = ax.match_nodes(
        nodes,
        roles=frozenset({"AXButton"}),
        in_web_area=True,
        dom_ids=frozenset({"retry"}),
        label_substrings=("try again", "重试"),
    )
    assert len(retry) == 1
    assert retry[0].dom_id == "retry"
    assert retry[0].sanitized()["dom_id"] == "retry"

    badge = ax.match_nodes(
        nodes,
        roles=frozenset({"AXButton", "AXPopUpButton"}),
        in_web_area=True,
        label_substrings=("3.2.15rc6",),
    )
    assert len(badge) == 1
    assert badge[0].role == "AXPopUpButton"
    assert badge[0].center == (184.5, 681.0)

    # Native Close button outside AXWebArea is excluded when in_web_area=True.
    close_in_web = ax.match_nodes(nodes, in_web_area=True, label_substrings=("close",))
    assert close_in_web == []


def test_dispatch_click_strategy_prefers_ax_press_and_falls_back_to_cgevent_at_ax_center():
    nodes = _sample_nodes()
    badge = nodes[1]
    cg_calls: list[tuple[float, float]] = []

    # Case 1: AXPress succeeds and effect verifies -> CGEvent is NOT called.
    res_press = ax.dispatch_click_strategy(
        node=badge,
        perform_ax_press=lambda: 0,
        perform_cgevent_click=lambda x, y: cg_calls.append((x, y)),
        verify_effect=lambda: True,
    )
    assert res_press["clicked"] is True
    assert res_press["method"] == "ax_press"
    assert res_press["effect_verified"] is True
    assert cg_calls == []

    # Case 2: AXPress returns error -> falls back to CGEvent at live AX frame center.
    res_fallback = ax.dispatch_click_strategy(
        node=badge,
        perform_ax_press=lambda: -25204,
        perform_cgevent_click=lambda x, y: cg_calls.append((x, y)),
        verify_effect=lambda: True,
    )
    assert res_fallback["clicked"] is True
    assert res_fallback["method"] == "cgevent_ax_center"
    assert res_fallback["cgevent_point"] == [184, 681]
    assert cg_calls == [(184.5, 681.0)]

    # Case 3: Node lacks AXPress -> goes directly to CGEvent at live AX frame center.
    cg_calls.clear()
    no_press_node = nodes[3]
    res_cg = ax.dispatch_click_strategy(
        node=no_press_node,
        perform_ax_press=lambda: 0,
        perform_cgevent_click=lambda x, y: cg_calls.append((x, y)),
        verify_effect=lambda: True,
    )
    assert res_cg["ax_press_attempted"] is False
    assert res_cg["method"] == "cgevent_ax_center"
    assert cg_calls == [(240.0, 315.0)]

    # Case 4: AXPress fails AND node has no usable frame -> clicked MUST be False, method="none".
    no_frame = ax.AXNode("AXButton", "", 5, True, "retry", "", ("Try again",), None, ("AXPress",))
    res_fail = ax.dispatch_click_strategy(
        node=no_frame,
        perform_ax_press=lambda: -25204,
        perform_cgevent_click=lambda x, y: cg_calls.append((x, y)),
    )
    assert res_fail["clicked"] is False
    assert res_fail["method"] == "none"

    # Case 5: AXPress returns 0 but verify_effect returns False and no frame -> clicked MUST be False.
    res_unverified = ax.dispatch_click_strategy(
        node=no_frame,
        perform_ax_press=lambda: 0,
        perform_cgevent_click=lambda x, y: cg_calls.append((x, y)),
        verify_effect=lambda: False,
    )
    assert res_unverified["clicked"] is False
    assert res_unverified["effect_verified"] is False
