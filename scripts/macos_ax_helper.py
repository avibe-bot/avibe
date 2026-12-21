"""Reusable stdlib macOS Accessibility (AX) + CGEvent click helper for hosted rehearsals.

Uses Python stdlib `ctypes` directly against `CoreFoundation`, `ApplicationServices`,
`CoreGraphics`, and `AppKit` (no third-party packages, no screenshots saved or uploaded).
Locates WebView elements semantically by AX role + `AXDOMIdentifier` / accessible labels
(never hardcoded layout coordinates), attempts `AXPress` first, and falls back to a
`CGEvent` left-click at the live AX-discovered frame center.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import platform
import time
from typing import Any, Callable

kCFStringEncodingUTF8 = 0x08000100
kAXValueTypeCGPoint = 1
kAXValueTypeCGSize = 2
kCGEventLeftMouseDown = 1
kCGEventLeftMouseUp = 2
kCGEventMouseMoved = 5
kCGHIDEventTap = 0


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


@dataclass(frozen=True)
class AXNode:
    role: str
    subrole: str
    depth: int
    in_web_area: bool
    dom_id: str
    identifier: str
    labels: tuple[str, ...]
    frame: tuple[int, int, int, int] | None  # (x, y, width, height)
    actions: tuple[str, ...]

    @property
    def label_blob(self) -> str:
        return " ".join(self.labels).lower()

    @property
    def center(self) -> tuple[float, float] | None:
        if self.frame is None:
            return None
        x, y, w, h = self.frame
        if w <= 0 or h <= 0:
            return None
        return (x + w / 2.0, y + h / 2.0)

    def sanitized(self) -> dict[str, Any]:
        """Closed-field representation safe for CI logs and uploaded artifacts (no raw text)."""
        return {
            "role": self.role,
            "subrole": self.subrole,
            "depth": self.depth,
            "in_web_area": self.in_web_area,
            "dom_id": self.dom_id if self.dom_id in {"retry", "help"} else "",
            "frame": list(self.frame) if self.frame is not None else None,
            "has_press": "AXPress" in self.actions,
        }


def match_nodes(
    nodes: list[AXNode],
    *,
    roles: frozenset[str] | None = None,
    in_web_area: bool | None = None,
    dom_ids: frozenset[str] | None = None,
    label_substrings: tuple[str, ...] = (),
    require_frame: bool = False,
) -> list[AXNode]:
    """Semantically filter AX nodes by role, WebArea membership, DOM id, or accessible label."""
    needles = tuple(s.lower() for s in label_substrings if s)
    matched: list[AXNode] = []
    for node in nodes:
        if roles is not None and node.role not in roles:
            continue
        if in_web_area is not None and node.in_web_area is not in_web_area:
            continue
        if require_frame and node.center is None:
            continue
        id_hit = bool(dom_ids and (node.dom_id in dom_ids or node.identifier in dom_ids))
        label_hit = bool(needles and any(needle in node.label_blob for needle in needles))
        if dom_ids and needles:
            if not (id_hit or label_hit):
                continue
        elif dom_ids:
            if not id_hit:
                continue
        elif needles:
            if not label_hit:
                continue
        matched.append(node)
    return matched


def dispatch_click_strategy(
    *,
    node: AXNode,
    perform_ax_press: Callable[[], int],
    perform_cgevent_click: Callable[[float, float], None],
    verify_effect: Callable[[], bool] | None = None,
    allow_cgevent_fallback: bool = True,
) -> dict[str, Any]:
    """Try `AXPress` first; fall back to `CGEvent` at the live AX frame center if needed."""
    ax_press_attempted = False
    ax_press_err: int | None = None
    cgevent_attempted = False
    cgevent_point: list[int] | None = None
    method = "none"
    effect_verified = False

    if "AXPress" in node.actions:
        ax_press_attempted = True
        ax_press_err = int(perform_ax_press())
        if ax_press_err == 0:
            method = "ax_press"
            effect_verified = True if verify_effect is None else bool(verify_effect())
            if effect_verified:
                return {
                    "clicked": True,
                    "method": method,
                    "ax_press_attempted": ax_press_attempted,
                    "ax_press_err": ax_press_err,
                    "cgevent_attempted": False,
                    "cgevent_point": None,
                    "effect_verified": True,
                    "target": node.sanitized(),
                }

    if allow_cgevent_fallback and node.center is not None:
        cx, cy = node.center
        cgevent_attempted = True
        cgevent_point = [round(cx), round(cy)]
        perform_cgevent_click(cx, cy)
        method = "cgevent_ax_center"
        effect_verified = True if verify_effect is None else bool(verify_effect())

    succeeded = method != "none" and effect_verified
    return {
        "clicked": succeeded,
        "method": method,
        "ax_press_attempted": ax_press_attempted,
        "ax_press_err": ax_press_err,
        "cgevent_attempted": cgevent_attempted,
        "cgevent_point": cgevent_point,
        "effect_verified": effect_verified,
        "target": node.sanitized(),
    }


class _MacAXRuntime:
    def __init__(self) -> None:
        if platform.system() != "Darwin":
            raise RuntimeError("macOS Accessibility API is only available on Darwin")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = ctypes.c_bool
        self.cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        self.cf.CFGetTypeID.restype = ctypes.c_ulong
        self.cf.CFStringGetTypeID.argtypes = []
        self.cf.CFStringGetTypeID.restype = ctypes.c_ulong
        self.cf.CFArrayGetTypeID.argtypes = []
        self.cf.CFArrayGetTypeID.restype = ctypes.c_ulong
        self.cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        self.cf.CFArrayGetCount.restype = ctypes.c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        self.cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        self.cf.CFRetain.argtypes = [ctypes.c_void_p]
        self.cf.CFRetain.restype = ctypes.c_void_p
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFRelease.restype = None

        self.ax.AXIsProcessTrusted.argtypes = []
        self.ax.AXIsProcessTrusted.restype = ctypes.c_ubyte
        self.ax.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
        self.ax.AXUIElementCreateApplication.restype = ctypes.c_void_p
        self.ax.AXUIElementGetTypeID.argtypes = []
        self.ax.AXUIElementGetTypeID.restype = ctypes.c_ulong
        self.ax.AXValueGetTypeID.argtypes = []
        self.ax.AXValueGetTypeID.restype = ctypes.c_ulong
        self.ax.AXValueGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p]
        self.ax.AXValueGetValue.restype = ctypes.c_bool
        self.ax.AXUIElementCopyAttributeValue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self.ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        self.ax.AXUIElementCopyActionNames.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.ax.AXUIElementCopyActionNames.restype = ctypes.c_int32
        self.ax.AXUIElementPerformAction.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.ax.AXUIElementPerformAction.restype = ctypes.c_int32

        self.cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
        self.cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        self.cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        self.cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        self.cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        self.cg.CGEventPost.restype = None

        self.str_tid = self.cf.CFStringGetTypeID()
        self.arr_tid = self.cf.CFArrayGetTypeID()
        self.el_tid = self.ax.AXUIElementGetTypeID()
        self.val_tid = self.ax.AXValueGetTypeID()

    def _cfstr(self, s: str) -> int:
        return int(self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), kCFStringEncodingUTF8))

    def _from_cfstr(self, ref: int) -> str | None:
        if not ref or self.cf.CFGetTypeID(ref) != self.str_tid:
            return None
        buf = ctypes.create_string_buffer(2048)
        if self.cf.CFStringGetCString(ref, buf, len(buf), kCFStringEncodingUTF8):
            return buf.value.decode("utf-8", errors="replace")
        return None

    def copy_attr(self, el: int, name: str) -> tuple[int, int]:
        attr = self._cfstr(name)
        out = ctypes.c_void_p(0)
        try:
            err = int(self.ax.AXUIElementCopyAttributeValue(el, attr, ctypes.byref(out)))
            return err, int(out.value or 0)
        finally:
            self.cf.CFRelease(attr)

    def copy_str_attr(self, el: int, name: str) -> str:
        err, ref = self.copy_attr(el, name)
        if err != 0 or not ref:
            return ""
        try:
            return self._from_cfstr(ref) or ""
        finally:
            self.cf.CFRelease(ref)

    def copy_frame(self, el: int) -> tuple[int, int, int, int] | None:
        err_p, ref_p = self.copy_attr(el, "AXPosition")
        err_s, ref_s = self.copy_attr(el, "AXSize")
        pt = CGPoint()
        sz = CGSize()
        ok = False
        try:
            if (
                err_p == 0
                and ref_p
                and err_s == 0
                and ref_s
                and self.cf.CFGetTypeID(ref_p) == self.val_tid
                and self.cf.CFGetTypeID(ref_s) == self.val_tid
                and self.ax.AXValueGetValue(ref_p, kAXValueTypeCGPoint, ctypes.byref(pt))
                and self.ax.AXValueGetValue(ref_s, kAXValueTypeCGSize, ctypes.byref(sz))
            ):
                ok = True
        finally:
            if ref_p:
                self.cf.CFRelease(ref_p)
            if ref_s:
                self.cf.CFRelease(ref_s)
        return (round(pt.x), round(pt.y), round(sz.width), round(sz.height)) if ok else None

    def copy_actions(self, el: int) -> tuple[str, ...]:
        out = ctypes.c_void_p(0)
        err = int(self.ax.AXUIElementCopyActionNames(el, ctypes.byref(out)))
        if err != 0 or not out.value:
            return ()
        ref = int(out.value)
        names: list[str] = []
        try:
            if self.cf.CFGetTypeID(ref) == self.arr_tid:
                for i in range(self.cf.CFArrayGetCount(ref)):
                    s = self._from_cfstr(int(self.cf.CFArrayGetValueAtIndex(ref, i)))
                    if s:
                        names.append(s)
        finally:
            self.cf.CFRelease(ref)
        return tuple(names)

    def perform_action(self, el: int, action: str) -> int:
        cf_act = self._cfstr(action)
        try:
            return int(self.ax.AXUIElementPerformAction(el, cf_act))
        finally:
            self.cf.CFRelease(cf_act)

    def cgevent_click(self, x: float, y: float) -> None:
        pt = CGPoint(x, y)
        for ev_type, delay in (
            (kCGEventMouseMoved, 0.05),
            (kCGEventLeftMouseDown, 0.08),
            (kCGEventLeftMouseUp, 0.05),
        ):
            ev = self.cg.CGEventCreateMouseEvent(None, ev_type, pt, 0)
            if ev:
                try:
                    self.cg.CGEventPost(kCGHIDEventTap, ev)
                finally:
                    self.cf.CFRelease(ev)
            time.sleep(delay)

    def cgevent_escape(self) -> None:
        for down in (True, False):
            ev = self.cg.CGEventCreateKeyboardEvent(None, 53, down)
            if ev:
                try:
                    self.cg.CGEventPost(kCGHIDEventTap, ev)
                finally:
                    self.cf.CFRelease(ev)
            time.sleep(0.05)

    def walk_with_refs(
        self,
        app_el: int,
        *,
        max_depth: int = 24,
        max_nodes: int = 1200,
    ) -> list[tuple[AXNode, int]]:
        """Walk AX windows/children returning `(AXNode, retained_el_ref)` pairs."""
        results: list[tuple[AXNode, int]] = []

        def visit(el: int, depth: int, in_web_area: bool) -> None:
            if len(results) >= max_nodes or depth > max_depth:
                return
            role = self.copy_str_attr(el, "AXRole") or "unknown"
            subrole = self.copy_str_attr(el, "AXSubrole")
            dom_id = self.copy_str_attr(el, "AXDOMIdentifier")
            identifier = self.copy_str_attr(el, "AXIdentifier")
            now_in_web = in_web_area or (role == "AXWebArea")
            labels = [
                v
                for k in ("AXTitle", "AXDescription", "AXHelp", "AXValue")
                if (v := self.copy_str_attr(el, k))
            ]
            # WebKit often places button text on an immediate AXStaticText child.
            if role in {"AXButton", "AXPopUpButton"} and not labels:
                err_c, ch_ref = self.copy_attr(el, "AXChildren")
                if err_c == 0 and ch_ref:
                    try:
                        if self.cf.CFGetTypeID(ch_ref) == self.arr_tid:
                            for idx in range(min(6, self.cf.CFArrayGetCount(ch_ref))):
                                ch = int(self.cf.CFArrayGetValueAtIndex(ch_ref, idx))
                                if ch and self.cf.CFGetTypeID(ch) == self.el_tid:
                                    for k in ("AXValue", "AXTitle", "AXDescription"):
                                        if val := self.copy_str_attr(ch, k):
                                            labels.append(val)
                    finally:
                        self.cf.CFRelease(ch_ref)
            frame = self.copy_frame(el)
            actions = self.copy_actions(el)
            node = AXNode(
                role=role,
                subrole=subrole,
                depth=depth,
                in_web_area=now_in_web,
                dom_id=dom_id,
                identifier=identifier,
                labels=tuple(labels),
                frame=frame,
                actions=actions,
            )
            self.cf.CFRetain(el)
            results.append((node, el))

            err, children_ref = self.copy_attr(el, "AXChildren")
            if err == 0 and children_ref:
                try:
                    if self.cf.CFGetTypeID(children_ref) == self.arr_tid:
                        for idx in range(self.cf.CFArrayGetCount(children_ref)):
                            if len(results) >= max_nodes:
                                break
                            child = int(self.cf.CFArrayGetValueAtIndex(children_ref, idx))
                            if child and self.cf.CFGetTypeID(child) == self.el_tid:
                                visit(child, depth + 1, now_in_web)
                finally:
                    self.cf.CFRelease(children_ref)

        err_w, wins_ref = self.copy_attr(app_el, "AXWindows")
        if err_w == 0 and wins_ref:
            try:
                if self.cf.CFGetTypeID(wins_ref) == self.arr_tid:
                    for idx in range(self.cf.CFArrayGetCount(wins_ref)):
                        win = int(self.cf.CFArrayGetValueAtIndex(wins_ref, idx))
                        if win and self.cf.CFGetTypeID(win) == self.el_tid:
                            visit(win, 0, False)
            finally:
                self.cf.CFRelease(wins_ref)
        return results


_RUNTIME: _MacAXRuntime | None = None


def _rt() -> _MacAXRuntime:
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = _MacAXRuntime()
    return _RUNTIME


def is_ax_trusted() -> bool:
    if platform.system() != "Darwin":
        return False
    return bool(_rt().ax.AXIsProcessTrusted())


def activate_app(pid: int) -> bool:
    if platform.system() != "Darwin" or type(pid) is not int or pid <= 0:
        return False
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    msg_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32)(
        ("objc_msgSend", objc)
    )
    msg_act = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(
        ("objc_msgSend", objc)
    )
    cls = objc.objc_getClass(b"NSRunningApplication")
    sel_run = objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
    sel_act = objc.sel_registerName(b"activateWithOptions:")
    app_obj = msg_pid(cls, sel_run, pid)
    if not app_obj:
        return False
    # NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps = 3
    return bool(msg_act(app_obj, sel_act, 3))


def walk_app_ax_tree(pid: int, *, max_depth: int = 24, max_nodes: int = 1200) -> list[AXNode]:
    rt = _rt()
    app_el = int(rt.ax.AXUIElementCreateApplication(pid))
    if not app_el:
        return []
    pairs = rt.walk_with_refs(app_el, max_depth=max_depth, max_nodes=max_nodes)
    try:
        return [node for node, _ref in pairs]
    finally:
        for _node, ref in pairs:
            rt.cf.CFRelease(ref)
        rt.cf.CFRelease(app_el)


def send_escape() -> None:
    _rt().cgevent_escape()


def click_matching_element(
    pid: int,
    *,
    roles: frozenset[str] | None = None,
    in_web_area: bool | None = True,
    dom_ids: frozenset[str] | None = None,
    label_substrings: tuple[str, ...] = (),
    require_frame: bool = False,
    verify_after: Callable[[list[AXNode]], bool] | None = None,
    on_walk: Callable[[list[AXNode]], None] | None = None,
    settle_seconds: float = 1.5,
    allow_cgevent_fallback: bool = True,
) -> dict[str, Any]:
    """Activate `pid`, find a matching AX node semantically, and click via AXPress -> CGEvent fallback."""
    if not is_ax_trusted():
        return {"found": False, "clicked": False, "reason": "ax_not_trusted"}
    activate_app(pid)
    time.sleep(0.5)
    rt = _rt()
    app_el = int(rt.ax.AXUIElementCreateApplication(pid))
    if not app_el:
        return {"found": False, "clicked": False, "reason": "ax_app_unavailable"}
    pairs = rt.walk_with_refs(app_el)
    try:
        nodes = [node for node, _ref in pairs]
        if on_walk is not None:
            on_walk(nodes)
        matched = match_nodes(
            nodes,
            roles=roles,
            in_web_area=in_web_area,
            dom_ids=dom_ids,
            label_substrings=label_substrings,
            require_frame=require_frame,
        )
        # WKWebView initializes its WebContent accessibility tree lazily on the
        # first AXChildren query (returning only native chrome nodes initially).
        # If the first pass saw no AXWebArea or no match, re-walk once after 1.5s.
        if not matched and (in_web_area is True or not any(n.role == "AXWebArea" for n in nodes)):
            for _node, ref in pairs:
                rt.cf.CFRelease(ref)
            pairs = []
            time.sleep(1.5)
            pairs = rt.walk_with_refs(app_el)
            nodes = [node for node, _ref in pairs]
            if on_walk is not None:
                on_walk(nodes)
            matched = match_nodes(
                nodes,
                roles=roles,
                in_web_area=in_web_area,
                dom_ids=dom_ids,
                label_substrings=label_substrings,
                require_frame=require_frame,
            )
        if not matched:
            return {"found": False, "clicked": False, "reason": "ax_target_not_found", "nodes_visited": len(nodes)}
        chosen_node = matched[0]
        chosen_ref = next(ref for node, ref in pairs if node is chosen_node)

        def _verify() -> bool:
            if verify_after is None:
                return True
            time.sleep(settle_seconds)
            verified_nodes = walk_app_ax_tree(pid)
            if on_walk is not None:
                on_walk(verified_nodes)
            return bool(verify_after(verified_nodes))

        outcome = dispatch_click_strategy(
            node=chosen_node,
            perform_ax_press=lambda: rt.perform_action(chosen_ref, "AXPress"),
            perform_cgevent_click=rt.cgevent_click,
            verify_effect=_verify,
            allow_cgevent_fallback=allow_cgevent_fallback,
        )
        return {"found": True, "nodes_visited": len(nodes), **outcome}
    finally:
        for _node, ref in pairs:
            rt.cf.CFRelease(ref)
        rt.cf.CFRelease(app_el)
