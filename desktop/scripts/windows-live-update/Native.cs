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
