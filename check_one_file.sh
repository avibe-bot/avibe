# One test file in a process of its own, as in CI. Name and result at once: a job cut off at its limit must have said what is red.
f=out/$(echo "$1" | tr / _).txt; b=$(date +%s)
if .venv/bin/python -m pytest -q --tb=short "$1" > "$f" 2>&1; then echo "OK $1 $(($(date +%s)-b))s $(tail -1 "$f")"
else echo "$1" >> failed; echo "RED $1 $(($(date +%s)-b))s $(tail -1 "$f")"; grep -E "^(FAILED|ERROR|E  )" "$f" | head -40 | cut -c1-300 | sed "s#^#   $(basename "$1") #"; fi
