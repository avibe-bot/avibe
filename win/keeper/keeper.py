"""`vibe send NAME [--text-file F]`: keeps the bytes it was given, as the real command reads them (sys.stdin.buffer)."""
import os, sys
from pathlib import Path


def main():
    args = sys.argv[1:]
    data = Path(args[args.index("--text-file") + 1]).read_bytes() if "--text-file" in args else sys.stdin.buffer.read()
    (Path(os.environ["VIBE_KEEPS"]) / f"{args[1]}.bin").write_bytes(data)
    print(f"Sent as {args[1]}, {len(data)} bytes")
