param(
    [Parameter(Mandatory)][int] $TargetPid,
    [Parameter(Mandatory)][ValidateSet('inspect', 'click-version-chip', 'click-button', 'click-migration-action')][string] $Action,
    [string] $VersionHint = '',
    [string] $LabelRegex = '',
    [ValidateSet('', 'accept', 'decline', 'retry')][string] $MigrationAction = '',
    [Parameter(Mandatory)][string] $OutputPath
)
# Built-in Windows PowerShell 5.1 .NET UIAutomationClient helper (zero third-party deps).
# Locates WebView2 DOM controls semantically via ControlType + Name and activates them
# through InvokePattern / ExpandCollapsePattern (proven on hosted windows-latest without CDP).
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$win32Code = @'
using System;
using System.Runtime.InteropServices;

public static class AvibeWinUiaNative {
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll", SetLastError = true)] private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct INPUT { public uint type; public INPUTUNION u; }

    [StructLayout(LayoutKind.Explicit)]
    private struct INPUTUNION {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MOUSEINPUT {
        public int dx; public int dy; public uint mouseData; public uint dwFlags; public uint time; public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct KEYBDINPUT {
        public ushort wVk; public ushort wScan; public uint dwFlags; public uint time; public IntPtr dwExtraInfo;
    }

    private const uint INPUT_KEYBOARD = 1;
    private const uint KEYEVENTF_KEYUP = 0x0002;
    private const ushort VK_ESCAPE = 0x1B;

    public static IntPtr FindMainWindow(int pid) {
        IntPtr found = IntPtr.Zero;
        int bestArea = -1;
        EnumWindows((hWnd, lParam) => {
            uint owner = 0;
            GetWindowThreadProcessId(hWnd, out owner);
            if ((int)owner != pid || !IsWindowVisible(hWnd)) return true;
            RECT r;
            if (!GetWindowRect(hWnd, out r)) return true;
            int area = Math.Max(0, r.Right - r.Left) * Math.Max(0, r.Bottom - r.Top);
            if (area > bestArea) {
                bestArea = area;
                found = hWnd;
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    public static uint PressEscape() {
        var inputs = new INPUT[2];
        inputs[0].type = INPUT_KEYBOARD;
        inputs[0].u.ki.wVk = VK_ESCAPE;
        inputs[1].type = INPUT_KEYBOARD;
        inputs[1].u.ki.wVk = VK_ESCAPE;
        inputs[1].u.ki.dwFlags = KEYEVENTF_KEYUP;
        return SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    }
}
'@
Add-Type -TypeDefinition $win32Code -Language CSharp

function Invoke-ElementSemantically($Element) {
    $patObj = $null
    if ($Element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$patObj)) {
        $patObj.Invoke()
        return 'InvokePattern'
    }
    if ($Element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$patObj)) {
        $patObj.Expand()
        return 'ExpandCollapsePattern'
    }
    if ($Element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$patObj)) {
        $patObj.Toggle()
        return 'TogglePattern'
    }
    return 'none'
}

function Walk-Tree([IntPtr]$Hwnd, [string]$VerHint, [string]$BtnRegex) {
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($Hwnd)
    $all = $root.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.Condition]::TrueCondition
    )
    $docCount = 0
    $buttonCount = 0
    $popoverCount = 0
    $badges = @()
    $matchedButtons = @()
    $escapedHint = if ($VerHint) { [regex]::Escape($VerHint) } else { '' }

    for ($i = 0; $i -lt $all.Count; $i++) {
        $el = $all.Item($i)
        try {
            $cur = $el.Current
            $ct = if ($cur.ControlType) { $cur.ControlType.ProgrammaticName } else { 'unknown' }
            if ($ct -eq 'ControlType.Document') { $docCount += 1 }
            if ($ct -eq 'ControlType.Button') { $buttonCount += 1 }
            $name = if ($null -ne $cur.Name) { [string]$cur.Name } else { '' }
            $locType = if ($null -ne $cur.LocalizedControlType) { [string]$cur.LocalizedControlType } else { '' }

            if ($ct -in @('ControlType.Button', 'ControlType.MenuItem', 'ControlType.Custom')) {
                if (($escapedHint -and $name -match $escapedHint) -or ($name -match '(?i)^v?\d+\.\d+\.\d+')) {
                    $badges += $el
                }
                if ($BtnRegex -and $name -match $BtnRegex) {
                    $matchedButtons += $el
                }
            }
            if ($locType -ieq 'dialog' -or $locType -ieq 'switch' -or $ct -eq 'ControlType.CheckBox' -or
                $name -match '(?i)(Version\s*&\s*Update|Build\s*&\s*Version|Check for updates|Pre-release|Auto-update|Up to date)') {
                $popoverCount += 1
            }
        } catch { }
    }
    return [ordered]@{
        nodes_visited = $all.Count
        document_count = $docCount
        button_count = $buttonCount
        popover_count = $popoverCount
        badges = $badges
        matched_buttons = $matchedButtons
    }
}

$result = [ordered]@{
    action = $Action
    ok = $false
    hwnd_found = $false
    webview2_document_visible = $false
    nodes_visited = 0
    button_count = 0
    pattern_used = 'none'
    popover_opened = $false
    closed_after_escape = $false
    error = $null
}

try {
    $hwnd = [IntPtr]::Zero
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        $hwnd = [AvibeWinUiaNative]::FindMainWindow($TargetPid)
        if ($hwnd -ne [IntPtr]::Zero) { break }
        Start-Sleep -Milliseconds 500
    }
    if ($hwnd -eq [IntPtr]::Zero) { throw 'main_window_not_found' }
    $result.hwnd_found = $true
    $null = [AvibeWinUiaNative]::ShowWindow($hwnd, 9)
    $null = [AvibeWinUiaNative]::SetForegroundWindow($hwnd)

    $effectiveBtnRegex = $LabelRegex
    if ($Action -eq 'click-migration-action' -and -not $effectiveBtnRegex) {
        $effectiveBtnRegex = switch ($MigrationAction) {
            'accept'  { '(?i)(Switch to Desktop|Switch to Avibe Desktop|Move to Avibe Desktop|Let Avibe Desktop|Accept|Switch now|\u4ea4\u7531\u684c\u9762\u5e94\u7528|\u5207\u6362)' }
            'decline' { '(?i)(Keep using|Not now|Decline|Keep CLI|Stay in window mode|\u6682\u4e0d|\u4ee5\u540e\u518d\u8bf4|\u4fdd\u7559)' }
            'retry'   { '(?i)(Retry|Try again|\u91cd\u8bd5)' }
            default   { throw 'migration_action_required' }
        }
    }

    $tree = $null
    $pollDeadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $pollDeadline) {
        $tree = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
        $ready = ($tree.document_count -gt 0) -and (
            ($Action -eq 'inspect') -or
            ($Action -eq 'click-version-chip' -and $tree.badges.Count -gt 0) -or
            (($Action -in @('click-button', 'click-migration-action')) -and $tree.matched_buttons.Count -gt 0)
        )
        if ($ready) { break }
        Start-Sleep -Milliseconds 1000
    }

    $result.webview2_document_visible = ($tree.document_count -gt 0)
    $result.nodes_visited = $tree.nodes_visited
    $result.button_count = $tree.button_count

    if ($Action -eq 'inspect') {
        $result.ok = $result.webview2_document_visible
    } elseif ($Action -eq 'click-version-chip') {
        if ($tree.badges.Count -eq 0) { throw 'version_chip_not_found' }
        $before = $tree.popover_count
        $result.pattern_used = Invoke-ElementSemantically $tree.badges[0]
        if ($result.pattern_used -eq 'none') { throw 'version_chip_no_supported_pattern' }
        Start-Sleep -Milliseconds 1500
        $after = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
        $result.popover_opened = ($after.popover_count -gt $before)
        if ($result.popover_opened) {
            $null = [AvibeWinUiaNative]::SetForegroundWindow($hwnd)
            $null = [AvibeWinUiaNative]::PressEscape()
            Start-Sleep -Milliseconds 1000
            $closed = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
            $result.closed_after_escape = ($closed.popover_count -le $before)
        }
        $result.ok = $result.popover_opened
    } elseif ($Action -in @('click-button', 'click-migration-action')) {
        if ($tree.matched_buttons.Count -eq 0) { throw 'target_button_not_found' }
        $result.pattern_used = Invoke-ElementSemantically $tree.matched_buttons[0]
        $result.ok = ($result.pattern_used -ne 'none')
    }
} catch {
    $result.error = $_.Exception.GetType().Name + ': ' + $_.Exception.Message
}

$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $OutputPath -Encoding utf8
if (-not $result.ok) { exit 1 }
