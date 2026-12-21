param(
    [Parameter(Mandatory)][int] $TargetPid,
    [Parameter(Mandatory)][ValidateSet('inspect', 'click-version-chip', 'click-button', 'click-migration-action', 'check-text', 'open-settings')][string] $Action,
    [string] $VersionHint = '',
    [string] $LabelRegex = '',
    [ValidateSet('', 'accept', 'decline', 'retry', 'close')][string] $MigrationAction = '',
    [string] $ExpectedTextsFile = '',
    [string] $ForbiddenTextsFile = '',
    [switch] $WaitForExpected,
    [switch] $WaitForAbsent,
    [switch] $ScrollToFind,
    [int] $HoldSec = 0,
    [int] $MinNodes = 15,
    [int] $TimeoutSec = 30,
    [Parameter(Mandatory)][string] $OutputPath
)
# Built-in Windows PowerShell 5.1 .NET UIAutomationClient helper (zero third-party deps).
# Locates WebView2 DOM controls semantically via ControlType + Name and activates them
# through InvokePattern / ExpandCollapsePattern (proven on hosted windows-latest without CDP).
# Emits strictly closed-field JSON (zero screenshots, zero raw text from any home).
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
    private const ushort VK_NEXT = 0x22;
    private const ushort VK_CONTROL = 0x11;
    private const ushort VK_OEM_COMMA = 0xBC;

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

    public static uint PressPageDown() {
        var inputs = new INPUT[2];
        inputs[0].type = INPUT_KEYBOARD;
        inputs[0].u.ki.wVk = VK_NEXT;
        inputs[1].type = INPUT_KEYBOARD;
        inputs[1].u.ki.wVk = VK_NEXT;
        inputs[1].u.ki.dwFlags = KEYEVENTF_KEYUP;
        return SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    }

    public static uint PressCtrlComma() {
        var inputs = new INPUT[4];
        inputs[0].type = INPUT_KEYBOARD;
        inputs[0].u.ki.wVk = VK_CONTROL;
        inputs[1].type = INPUT_KEYBOARD;
        inputs[1].u.ki.wVk = VK_OEM_COMMA;
        inputs[2].type = INPUT_KEYBOARD;
        inputs[2].u.ki.wVk = VK_OEM_COMMA;
        inputs[2].u.ki.dwFlags = KEYEVENTF_KEYUP;
        inputs[3].type = INPUT_KEYBOARD;
        inputs[3].u.ki.wVk = VK_CONTROL;
        inputs[3].u.ki.dwFlags = KEYEVENTF_KEYUP;
        return SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    }
}
'@
Add-Type -TypeDefinition $win32Code -Language CSharp

function Normalize-UiText([string]$Text) {
    if ([string]::IsNullOrWhiteSpace($Text)) { return '' }
    $collapsed = [regex]::Replace($Text, '\s+', ' ').Trim().ToLowerInvariant()
    return [regex]::Replace($collapsed, '\s+([.,!?;:\u3002\uff0c\uff01\uff1f\uff1b\uff1a])', '$1')
}

function Load-TextList([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return @() }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw 'texts_file_missing' }
    $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    $parsed = $raw | ConvertFrom-Json
    $items = @()
    foreach ($entry in @($parsed)) {
        if ($null -ne $entry -and -not [string]::IsNullOrWhiteSpace([string]$entry)) {
            $items += [string]$entry
        }
    }
    return $items
}

function Test-ContainsText([string[]]$Blobs, [string]$JoinedNorm, [string]$Needle) {
    $normNeedle = Normalize-UiText $Needle
    if ([string]::IsNullOrWhiteSpace($normNeedle)) { return $false }
    foreach ($b in $Blobs) {
        if ($b.Contains($normNeedle)) { return $true }
    }
    return $JoinedNorm.Contains($normNeedle)
}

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

function Test-ElementVisibleOnScreen($IsOffscreen, $Rect) {
    if ($IsOffscreen -eq $true) { return $false }
    if ($null -eq $Rect) { return $false }
    if ($Rect.IsEmpty) { return $false }
    return ($Rect.Width -gt 0 -and $Rect.Height -gt 0)
}

function Evaluate-UiaSnapshot($Snapshot, [string]$ActionName, [string[]]$Expected, [string[]]$Forbidden, [int]$MinVisibleNodes) {
    $expCount = @($Expected).Count
    $forbCount = @($Forbidden).Count
    $expMatched = 0
    foreach ($t in @($Expected)) {
        if (Test-ContainsText @($Snapshot.visible_norm_blobs) ([string]$Snapshot.visible_joined_norm) $t) {
            $expMatched += 1
        }
    }
    # Absence checks inspect ALL readable elements (including off-screen / zero-size)
    # so a hidden or off-screen Ask dialog / Settings row still fails an absence check.
    $forbHits = 0
    foreach ($t in @($Forbidden)) {
        if (Test-ContainsText @($Snapshot.all_norm_blobs) ([string]$Snapshot.all_joined_norm) $t) {
            $forbHits += 1
        }
    }
    $readErrors = [int]$Snapshot.read_error_count
    $hasAbsenceCheck = ($forbCount -gt 0)
    $docVisible = ([int]$Snapshot.document_count -gt 0)
    $visibleNodes = [int]$Snapshot.visible_nodes_visited
    $ok = $false
    $err = $null

    if ($hasAbsenceCheck -and $readErrors -gt 0) {
        $ok = $false
        $err = 'uia_read_errors_during_absence_check'
    } elseif ($ActionName -eq 'inspect') {
        $ok = $docVisible
    } elseif ($ActionName -eq 'check-text') {
        $ok = ($docVisible -and ($visibleNodes -ge $MinVisibleNodes) -and ($expMatched -eq $expCount) -and ($forbHits -eq 0))
    } elseif ($ActionName -eq 'open-settings') {
        $ok = ($docVisible -and ($expMatched -eq $expCount) -and ($forbHits -eq 0))
    }

    return [ordered]@{
        ok = $ok
        error = $err
        expected_matched_count = $expMatched
        forbidden_hit_count = $forbHits
        read_error_count = $readErrors
        visible_nodes_visited = $visibleNodes
        hydrated = ($docVisible -and ($visibleNodes -ge $MinVisibleNodes))
    }
}

function Step-CheckTextHoldState([hashtable]$State, $Eval, [int]$HoldWindowSec, [double]$ElapsedSec) {
    if ([bool]$State.failed) { return $State }
    $hasAbsence = ([int]$State.forbidden_count -gt 0)
    if ($hasAbsence -and [int]$Eval.forbidden_hit_count -gt 0) {
        $State.failed = $true
        $State.error = 'forbidden_text_seen_during_hold'
        $State.forbidden_hits_total = [int]$State.forbidden_hits_total + [int]$Eval.forbidden_hit_count
        return $State
    }
    if ($hasAbsence -and [int]$Eval.read_error_count -gt 0) {
        # Transient UIA ElementNotAvailableException during WebView2 re-render is
        # inconclusive rather than immediately fatal: reset the hold timer so a
        # full consecutive clean HoldWindowSec is still required (no false-pass path).
        $State.read_errors_total = [int]$State.read_errors_total + [int]$Eval.read_error_count
        $State.hydrated_seen = $false
        $State.hydrated_at_sec = 0.0
        $State.polls_since_hydrated = 0
        return $State
    }
    if (-not [bool]$Eval.hydrated) {
        $State.hydrated_seen = $false
        $State.hydrated_at_sec = 0.0
        $State.polls_since_hydrated = 0
        return $State
    }
    if (-not [bool]$State.hydrated_seen) {
        $State.hydrated_seen = $true
        $State.hydrated_at_sec = $ElapsedSec
    }
    $State.polls_since_hydrated = [int]$State.polls_since_hydrated + 1
    if ($HoldWindowSec -le 0 -or (($ElapsedSec - [double]$State.hydrated_at_sec) -ge $HoldWindowSec -and [int]$State.polls_since_hydrated -ge 2)) {
        $State.hold_completed = $true
    }
    return $State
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
    $visibleNodes = 0
    $offscreenSkipped = 0
    $readErrorCount = 0
    $badges = @()
    $matchedButtons = @()
    $offscreenScrollTargets = @()
    $visibleRawNames = New-Object 'System.Collections.Generic.List[string]'
    $visibleNormBlobs = New-Object 'System.Collections.Generic.List[string]'
    $allRawNames = New-Object 'System.Collections.Generic.List[string]'
    $allNormBlobs = New-Object 'System.Collections.Generic.List[string]'
    $escapedHint = if ($VerHint) { [regex]::Escape($VerHint) } else { '' }

    for ($i = 0; $i -lt $all.Count; $i++) {
        $el = $all.Item($i)
        try {
            $cur = $el.Current
            if ($null -eq $cur.ControlType) {
                $readErrorCount += 1
                continue
            }
            $ct = $cur.ControlType.ProgrammaticName
            $name = if ($null -ne $cur.Name) { [string]$cur.Name } else { '' }
            $locType = if ($null -ne $cur.LocalizedControlType) { [string]$cur.LocalizedControlType } else { '' }
            $isVisible = Test-ElementVisibleOnScreen $cur.IsOffscreen $cur.BoundingRectangle

            if (-not [string]::IsNullOrWhiteSpace($name)) {
                $allRawNames.Add($name)
                $normAll = Normalize-UiText $name
                if (-not [string]::IsNullOrWhiteSpace($normAll)) {
                    $allNormBlobs.Add($normAll)
                }
            }

            if (-not $isVisible) {
                $offscreenSkipped += 1
                if (($BtnRegex -and $name -match $BtnRegex) -or (-not [string]::IsNullOrWhiteSpace($name))) {
                    $offscreenScrollTargets += @{ el = $el; name = $name }
                }
                continue
            }

            $visibleNodes += 1
            if ($ct -eq 'ControlType.Document') { $docCount += 1 }
            if ($ct -eq 'ControlType.Button') { $buttonCount += 1 }
            if (-not [string]::IsNullOrWhiteSpace($name)) {
                $visibleRawNames.Add($name)
                $normVis = Normalize-UiText $name
                if (-not [string]::IsNullOrWhiteSpace($normVis)) {
                    $visibleNormBlobs.Add($normVis)
                }
            }

            if ($ct -in @('ControlType.Button', 'ControlType.Hyperlink', 'ControlType.MenuItem', 'ControlType.Custom')) {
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
        } catch {
            $readErrorCount += 1
        }
    }
    return [ordered]@{
        nodes_visited = $all.Count
        visible_nodes_visited = $visibleNodes
        offscreen_skipped_count = $offscreenSkipped
        read_error_count = $readErrorCount
        document_count = $docCount
        button_count = $buttonCount
        popover_count = $popoverCount
        badges = $badges
        matched_buttons = $matchedButtons
        offscreen_scroll_targets = $offscreenScrollTargets
        visible_norm_blobs = $visibleNormBlobs.ToArray()
        visible_joined_norm = Normalize-UiText ([string]::Join(' ', $visibleRawNames.ToArray()))
        all_norm_blobs = $allNormBlobs.ToArray()
        all_joined_norm = Normalize-UiText ([string]::Join(' ', $allRawNames.ToArray()))
    }
}

$expectedTexts = @(Load-TextList $ExpectedTextsFile)
$forbiddenTexts = @(Load-TextList $ForbiddenTextsFile)

$result = [ordered]@{
    action = $Action
    ok = $false
    hwnd_found = $false
    webview2_document_visible = $false
    nodes_visited = 0
    visible_nodes_visited = 0
    offscreen_skipped_count = 0
    read_error_count = 0
    button_count = 0
    pattern_used = 'none'
    popover_opened = $false
    closed_after_escape = $false
    expected_count = $expectedTexts.Count
    expected_matched_count = 0
    forbidden_count = $forbiddenTexts.Count
    forbidden_hit_count = 0
    error = $null
}

try {
    $hwnd = [IntPtr]::Zero
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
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
            'accept'  { '^(Switch to Desktop|\u5207\u6362\u5230\u684c\u9762\u5e94\u7528)$' }
            'decline' { '^(Not now|\u6682\u4e0d)$' }
            'retry'   { '^(Try again|Retry|\u91cd\u8bd5)$' }
            'close'   { '^(Close|\u5173\u95ed)$' }
            default   { throw 'migration_action_required' }
        }
    }

    $tree = $null
    $eval = $null
    $useHold = ($Action -eq 'check-text' -and $HoldSec -gt 0)
    $holdState = @{
        forbidden_count = $forbiddenTexts.Count
        hydrated_seen = $false
        hydrated_at_sec = 0.0
        polls_since_hydrated = 0
        forbidden_hits_total = 0
        read_errors_total = 0
        failed = $false
        hold_completed = $false
        error = $null
    }
    $holdClock = [Diagnostics.Stopwatch]::StartNew()
    $extraHoldSec = if ($useHold) { $HoldSec } else { 0 }
    $pollDeadline = (Get-Date).AddSeconds($TimeoutSec + $extraHoldSec)
    while ((Get-Date) -lt $pollDeadline) {
        $tree = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
        $eval = Evaluate-UiaSnapshot $tree $Action $expectedTexts $forbiddenTexts $MinNodes
        $absenceClean = ($forbiddenTexts.Count -eq 0) -or ($tree.read_error_count -eq 0)
        $ready = $false
        if ($Action -eq 'inspect') {
            $ready = ($tree.document_count -gt 0)
        } elseif ($Action -eq 'click-version-chip') {
            $ready = ($tree.document_count -gt 0) -and (@($tree.badges).Count -gt 0)
        } elseif ($Action -in @('click-button', 'click-migration-action')) {
            $ready = ($tree.document_count -gt 0) -and (@($tree.matched_buttons).Count -gt 0)
        } elseif ($Action -eq 'open-settings') {
            $ready = $eval.hydrated -and ((@($tree.matched_buttons).Count -gt 0) -or ($expectedTexts.Count -gt 0 -and $eval.expected_matched_count -eq $expectedTexts.Count))
        } elseif ($Action -eq 'check-text') {
            if ($useHold) {
                $holdState = Step-CheckTextHoldState $holdState $eval $HoldSec $holdClock.Elapsed.TotalSeconds
                if ($holdState.failed -or $holdState.hold_completed) {
                    $ready = $true
                }
            } elseif ($WaitForExpected) {
                $ready = $eval.hydrated -and $absenceClean -and ($eval.expected_matched_count -eq $expectedTexts.Count) -and ($eval.forbidden_hit_count -eq 0)
            } elseif ($WaitForAbsent) {
                $ready = $eval.hydrated -and $absenceClean -and ($eval.forbidden_hit_count -eq 0)
            } else {
                $ready = $eval.hydrated -and $absenceClean
            }
        }
        if ($ready) { break }
        if ($ScrollToFind -and $tree.document_count -gt 0) {
            $scrolled = $false
            foreach ($cand in @($tree.offscreen_scroll_targets)) {
                $candName = [string]$cand.name
                $want = ($effectiveBtnRegex -and $candName -match $effectiveBtnRegex)
                if (-not $want -and $expectedTexts.Count -gt 0) {
                    $normCand = Normalize-UiText $candName
                    foreach ($expText in $expectedTexts) {
                        $normExp = Normalize-UiText $expText
                        if ($normExp -and $normCand -and $normCand.Contains($normExp)) {
                            $want = $true
                            break
                        }
                    }
                }
                if ($want) {
                    $scrollItem = $null
                    if ($cand.el.TryGetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern, [ref]$scrollItem)) {
                        try {
                            $scrollItem.ScrollIntoView()
                            $scrolled = $true
                            break
                        } catch { }
                    }
                }
            }
            if (-not $scrolled) {
                $null = [AvibeWinUiaNative]::SetForegroundWindow($hwnd)
                Start-Sleep -Milliseconds 150
                $null = [AvibeWinUiaNative]::PressPageDown()
            }
        }
        Start-Sleep -Milliseconds 1000
    }

    if ($null -eq $tree) { throw 'uia_tree_unavailable' }
    $eval = Evaluate-UiaSnapshot $tree $Action $expectedTexts $forbiddenTexts $MinNodes
    $result.webview2_document_visible = ($tree.document_count -gt 0)
    $result.nodes_visited = $tree.nodes_visited
    $result.visible_nodes_visited = $tree.visible_nodes_visited
    $result.offscreen_skipped_count = $tree.offscreen_skipped_count
    $result.read_error_count = $tree.read_error_count
    $result.button_count = $tree.button_count
    $result.expected_matched_count = $eval.expected_matched_count
    $result.forbidden_hit_count = $eval.forbidden_hit_count

    if ($Action -eq 'inspect') {
        $result.ok = $eval.ok
        $result.error = $eval.error
    } elseif ($Action -eq 'check-text') {
        if ($useHold) {
            if ($holdState.failed) {
                $result.ok = $false
                $result.error = $holdState.error
                if ([int]$holdState.forbidden_hits_total -gt [int]$result.forbidden_hit_count) {
                    $result.forbidden_hit_count = [int]$holdState.forbidden_hits_total
                }
                if ([int]$holdState.read_errors_total -gt [int]$result.read_error_count) {
                    $result.read_error_count = [int]$holdState.read_errors_total
                }
            } elseif (-not $holdState.hold_completed) {
                $result.ok = $false
                if ([int]$holdState.read_errors_total -gt [int]$result.read_error_count) {
                    $result.read_error_count = [int]$holdState.read_errors_total
                }
                $result.error = if ([int]$holdState.read_errors_total -gt 0) {
                    'uia_read_errors_during_absence_check'
                } else {
                    'hold_window_not_completed'
                }
            } else {
                $result.ok = $eval.ok
                $result.error = $eval.error
            }
        } else {
            $result.ok = $eval.ok
            $result.error = $eval.error
        }
    } elseif ($Action -eq 'open-settings') {
        if ($expectedTexts.Count -gt 0 -and $eval.expected_matched_count -eq $expectedTexts.Count) {
            $result.pattern_used = 'already_open'
        } else {
            if (@($tree.matched_buttons).Count -gt 0) {
                $result.pattern_used = Invoke-ElementSemantically $tree.matched_buttons[0]
            }
            $navDeadline = (Get-Date).AddSeconds(10)
            $opened = $false
            while ((Get-Date) -lt $navDeadline) {
                Start-Sleep -Milliseconds 700
                $tree = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
                $evalNow = Evaluate-UiaSnapshot $tree 'open-settings' $expectedTexts $forbiddenTexts $MinNodes
                if ($expectedTexts.Count -eq 0 -or $evalNow.expected_matched_count -eq $expectedTexts.Count) {
                    $opened = $true
                    break
                }
            }
            if (-not $opened) {
                $null = [AvibeWinUiaNative]::SetForegroundWindow($hwnd)
                Start-Sleep -Milliseconds 200
                $null = [AvibeWinUiaNative]::PressCtrlComma()
                $result.pattern_used = 'ctrl_comma_fallback'
                $fbDeadline = (Get-Date).AddSeconds(12)
                while ((Get-Date) -lt $fbDeadline) {
                    Start-Sleep -Milliseconds 700
                    $tree = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
                    $evalNow = Evaluate-UiaSnapshot $tree 'open-settings' $expectedTexts $forbiddenTexts $MinNodes
                    if ($expectedTexts.Count -eq 0 -or $evalNow.expected_matched_count -eq $expectedTexts.Count) {
                        break
                    }
                }
            }
        }
        Start-Sleep -Milliseconds 1500
        $tree = Walk-Tree $hwnd $VersionHint $effectiveBtnRegex
        $eval = Evaluate-UiaSnapshot $tree 'open-settings' $expectedTexts $forbiddenTexts $MinNodes
        $result.webview2_document_visible = ($tree.document_count -gt 0)
        $result.nodes_visited = $tree.nodes_visited
        $result.visible_nodes_visited = $tree.visible_nodes_visited
        $result.offscreen_skipped_count = $tree.offscreen_skipped_count
        $result.read_error_count = $tree.read_error_count
        $result.button_count = $tree.button_count
        $result.expected_matched_count = $eval.expected_matched_count
        $result.forbidden_hit_count = $eval.forbidden_hit_count
        $result.ok = $eval.ok
        $result.error = $eval.error
    } elseif ($Action -eq 'click-version-chip') {
        if (@($tree.badges).Count -eq 0) { throw 'version_chip_not_found' }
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
        if (@($tree.matched_buttons).Count -eq 0) { throw 'target_button_not_found' }
        $result.pattern_used = Invoke-ElementSemantically $tree.matched_buttons[0]
        $result.ok = ($result.pattern_used -ne 'none')
    }
} catch {
    $msg = $_.Exception.Message
    $result.error = if ($msg -cmatch '^[a-z][a-z0-9_]{2,79}$') { $msg } else { $_.Exception.GetType().Name }
}

$json = $result | ConvertTo-Json -Depth 8
[System.IO.File]::WriteAllText($OutputPath, ($json + "`n"), (New-Object System.Text.UTF8Encoding($false)))
if (-not $result.ok) { exit 1 }
