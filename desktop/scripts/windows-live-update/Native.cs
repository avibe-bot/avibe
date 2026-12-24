// Same-user, PID-scoped native menu/dialog observation adapted from #3785.
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class LiveUpdateWindow {
    private delegate bool WindowCallback(IntPtr window, IntPtr arg);
    [DllImport("user32.dll")] private static extern IntPtr GetMenu(IntPtr window);
    [DllImport("user32.dll")] private static extern int GetMenuItemCount(IntPtr menu);
    [DllImport("user32.dll")] private static extern IntPtr GetSubMenu(IntPtr menu, int i);
    [DllImport("user32.dll")] private static extern uint GetMenuItemID(IntPtr menu, int i);
    [DllImport("user32.dll")] private static extern uint GetMenuState(IntPtr menu, uint i, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetMenuString(IntPtr menu, uint i, StringBuilder text, int size, uint flags);
    [DllImport("user32.dll")] private static extern bool PostMessage(IntPtr window, uint message, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr window, out WindowRect rect);
    [DllImport("user32.dll")] private static extern IntPtr MonitorFromRect(ref WindowRect rect, uint flags);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongW")] private static extern int GetWindowLong(IntPtr window, int index);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowText(IntPtr window, StringBuilder text, int size);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(IntPtr window, uint attribute, out WindowRect value, int size);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(IntPtr window, uint attribute, out uint value, int size);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll")] private static extern bool EnumWindows(WindowCallback callback, IntPtr arg);
    [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr window, WindowCallback callback, IntPtr arg);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder text, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr SendMessageTimeout(IntPtr window, uint msg, IntPtr w, StringBuilder text, uint flags, uint ms, out UIntPtr result);

    private static string ClassOf(IntPtr window) {
        var text = new StringBuilder(128);
        GetClassName(window, text, text.Capacity);
        return text.ToString();
    }
    private static string Label(IntPtr window) {
        var text = new StringBuilder(512);
        UIntPtr result;
        SendMessageTimeout(window, 0xD, new IntPtr(text.Capacity), text, 2, 250, out result);
        return text.ToString().Replace("&", "");
    }
    public static bool HasVisibleWindow(IntPtr window, int pid) {
        if (window == IntPtr.Zero || !IsWindowVisible(window)) return false;
        uint owner;
        GetWindowThreadProcessId(window, out owner);
        return owner == pid;
    }
    private static string MenuLabel(IntPtr menu, int position) {
        var text = new StringBuilder(128);
        GetMenuString(menu, (uint)position, text, text.Capacity, 0x400);
        return text.ToString().Replace("&", "").Split('\t')[0];
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct WindowRect { public int Left, Top, Right, Bottom; }

    public sealed class WindowEvidence {
        public string window_class { get; internal set; }
        public string title_class { get; internal set; }
        public bool desktop_main { get; internal set; }
        public bool visible { get; internal set; }
        public bool minimized { get; internal set; }
        public bool? cloaked { get; internal set; }
        // Screen rectangle in left, top, right, bottom order.
        public int[] bounds { get; internal set; }
        public bool? on_screen { get; internal set; }
    }

    private static bool IsMainShellWindow(IntPtr window) {
        // The Workbench is resizable and has the Desktop File > Quit Avibe
        // menu. Do not accept an auxiliary popup/dialog or use a title as ID.
        const int GWL_STYLE = -16, WS_THICKFRAME = 0x00040000;
        if ((GetWindowLong(window, GWL_STYLE) & WS_THICKFRAME) == 0) return false;
        IntPtr menu = GetMenu(window);
        for (int i = 0; i < GetMenuItemCount(menu); i++) {
            if (MenuLabel(menu, i) != "File") continue;
            IntPtr file = GetSubMenu(menu, i);
            for (int j = 0; j < GetMenuItemCount(file); j++) {
                if (MenuLabel(file, j) == "Quit Avibe") return true;
            }
        }
        return false;
    }

    public static WindowEvidence[] TopLevelWindows(int pid) {
        const uint DWMWA_EXTENDED_FRAME_BOUNDS = 9, DWMWA_CLOAKED = 14, MONITOR_DEFAULTTONULL = 0;
        var result = new List<WindowEvidence>();
        bool completed = EnumWindows((window, ignored) => {
            uint owner;
            GetWindowThreadProcessId(window, out owner);
            if (owner != pid) return true;

            var title = new StringBuilder(512);
            GetWindowText(window, title, title.Capacity);
            string cls = ClassOf(window);
            uint cloak;
            var row = new WindowEvidence {
                // Only fixed OS/app class names and title categories leave the worker.
                window_class = cls == "Window Class" || cls == "#32770" ? cls : "other",
                title_class = title.Length == 0 ? "empty" : title.ToString() == "Avibe" ? "avibe" : "other",
                desktop_main = IsMainShellWindow(window),
                visible = IsWindowVisible(window),
                minimized = IsIconic(window),
                cloaked = DwmGetWindowAttribute(window, DWMWA_CLOAKED, out cloak, sizeof(uint)) == 0 ? (bool?)(cloak != 0) : null,
            };
            WindowRect frame;
            bool hasFrame = DwmGetWindowAttribute(window, DWMWA_EXTENDED_FRAME_BOUNDS, out frame, Marshal.SizeOf<WindowRect>()) == 0;
            if (hasFrame || GetWindowRect(window, out frame)) {
                row.bounds = new[] { frame.Left, frame.Top, frame.Right, frame.Bottom };
                // Use DWM's actual frame for the on-screen check, not a fallback
                // rectangle that may include invisible resize borders.
                if (hasFrame && !row.minimized) {
                    row.on_screen = frame.Right > frame.Left && frame.Bottom > frame.Top &&
                        MonitorFromRect(ref frame, MONITOR_DEFAULTTONULL) != IntPtr.Zero;
                }
            }
            // The HWND may have disappeared while collecting its state.
            GetWindowThreadProcessId(window, out owner);
            if (owner == pid) result.Add(row);
            return true;
        }, IntPtr.Zero);
        if (!completed) throw new InvalidOperationException("native_window_enumeration_failed");
        return result.ToArray();
    }

    private static bool SelectFileCommand(IntPtr window, int pid, string[] labels, bool requireUnchecked) {
        if (!HasVisibleWindow(window, pid)) return false;
        IntPtr menu = GetMenu(window);
        var files = new List<IntPtr>();
        for (int i = 0; i < GetMenuItemCount(menu); i++) {
            if (MenuLabel(menu, i) == "File") files.Add(GetSubMenu(menu, i));
        }
        if (files.Count != 1 || files[0] == IntPtr.Zero) return false;
        IntPtr file = files[0];
        var positions = new List<int>();
        for (int i = 0; i < GetMenuItemCount(file); i++) {
            if (Array.IndexOf(labels, MenuLabel(file, i)) >= 0) positions.Add(i);
        }
        if (positions.Count != 1) return false;
        int position = positions[0];
        uint flags = GetMenuState(file, (uint)position, 0x400);
        uint id = GetMenuItemID(file, position);
        // WM_COMMAND is the normal Win32 menu dispatch. Never select a gray or
        // disabled item, or toggle an already-checked channel off.
        return flags != UInt32.MaxValue && id > 0 && id <= UInt16.MaxValue &&
            (flags & (requireUnchecked ? 11u : 3u)) == 0 &&
            PostMessage(window, 0x111, new IntPtr(id), IntPtr.Zero);
    }
    public static bool IsWorkbenchMenuReady(IntPtr window, int pid) {
        if (!HasVisibleWindow(window, pid)) return false;
        IntPtr menu = GetMenu(window);
        for (int i = 0; i < GetMenuItemCount(menu); i++) {
            if (MenuLabel(menu, i) != "File") continue;
            IntPtr file = GetSubMenu(menu, i);
            if (file == IntPtr.Zero) continue;
            for (int j = 0; j < GetMenuItemCount(file); j++) {
                if (MenuLabel(file, j) != "Settings…") continue;
                uint flags = GetMenuState(file, (uint)j, 0x400);
                return flags != UInt32.MaxValue && (flags & 3u) == 0;
            }
        }
        return false;
    }
    public static bool OpenAccount(IntPtr window, int pid) {
        return SelectFileCommand(window, pid, new[] { "avibe.bot" }, false);
    }
    public static bool OpenUpdates(IntPtr window, int pid, string version) {
        // The same menu item's caption becomes a phase followed by the PE version.
        string suffix = " — " + version;
        return SelectFileCommand(window, pid, new[] { "Check for Desktop Updates…",
            "This app is up to date." + suffix, "Update available" + suffix,
            "Update failed — retry" + suffix, "Checking for updates…" + suffix,
            "Desktop updates disabled" + suffix }, false);
    }
    public static bool OptIntoPrereleases(IntPtr window, int pid) {
        return SelectFileCommand(window, pid, new[] { "Get Pre-release Updates" }, true);
    }
    public static bool Quit(IntPtr window, int pid) {
        return SelectFileCommand(window, pid, new[] { "Quit Avibe" }, false);
    }
    private static List<IntPtr> Controls(int pid) {
        var result = new List<IntPtr>();
        EnumWindows((window, arg) => {
            uint owner;
            GetWindowThreadProcessId(window, out owner);
            if (owner == pid && IsWindowVisible(window) && ClassOf(window) == "#32770")
                EnumChildWindows(window, (child, ignored) => { if (IsWindowVisible(child)) result.Add(child); return true; }, IntPtr.Zero);
            return true;
        }, IntPtr.Zero);
        return result;
    }
    public static bool StopRuntime(int pid) {
        var buttons = Controls(pid).FindAll(w => ClassOf(w) == "Button" && Label(w) == "Quit and stop Runtime");
        return buttons.Count == 1 && PostMessage(buttons[0], 0xF5, IntPtr.Zero, IntPtr.Zero);
    }
    public static string DialogEvidence(int pid) {
        foreach (IntPtr child in Controls(pid)) {
            if (ClassOf(child) != "Static") continue;
            string value = Label(child).ToLowerInvariant();
            if (value.Contains("file in use") || value.Contains("being used by another process") || value.Contains("sharing violation"))
                return "sharing_violation";
            if (value.Contains("error opening file for writing")) return "error_opening_file_for_writing";
        }
        return null;
    }
}
