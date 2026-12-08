#!/bin/bash
# Check the same DEBUG-only markers in both App configurations. Never print
# strings, file names or grep diagnostics, including on failure.
set -eu

# Keep the established Release guard and extend it with both the probe's
# name (including its mangled Swift symbols) and its static os_log format.
hooks=(AvibeDirectBindDelayMs AvibeDirectPathMode AvibeCookieProbes 'Cookie probe:'
       AvibeRehearsalStageProbe RehearsalStageProbe '19RehearsalStageProbe' 'Review stage: seq=')

inspect() {
    local mode=$1 app=$2 dump=$3 binary hook code matched=0
    [ -f "$app/Avibe" ] || return 2
    if [ "$mode" = debug ]; then
        # Xcode links the Debug App code in a separate dylib.
        [ -f "$app/Avibe.debug.dylib" ] || return 2
        : > "$dump" || return 2
        for binary in "$app/Avibe" "$app/Avibe.debug.dylib"; do
            /usr/bin/strings -a "$binary" >> "$dump" || return 2
        done
    else
        /usr/bin/strings -a "$app/Avibe" > "$dump" || return 2
    fi
    for hook in "${hooks[@]}"; do
        # Do not use -q or -l: an early match must not hide a read error.
        code=0
        LC_ALL=C /usr/bin/grep -a -F -- "$hook" "$dump" >/dev/null || code=$?
        case "$mode:$code" in
            debug:0|release:1) ;;
            debug:1|release:0) matched=1 ;;
            *) return 2 ;;
        esac
        code=0
        LC_ALL=C /usr/bin/grep -r -a -F -- "$hook" "$app" >/dev/null || code=$?
        case "$mode:$code" in
            debug:0|release:1) ;;
            debug:1|release:0) matched=1 ;;
            *) return 2 ;;
        esac
    done
    return "$matched"
}

[ "$#" = 3 ] || exit 2
case "$1" in debug|release) ;; *) exit 2 ;; esac
inspect "$1" "$2" "$3" 2>/dev/null
