"""lay_over.py WHEEL FOLDER: the files of FOLDER take the place of the same files in the wheel, its RECORD follows."""
import base64
import hashlib
import sys
import zipfile
from pathlib import Path

wheel, over = Path(sys.argv[1]), Path(sys.argv[2])
mine = {path.relative_to(over).as_posix(): path.read_bytes() for path in over.rglob("*.py")}
with zipfile.ZipFile(wheel) as old:
    have = {each.filename: old.read(each) for each in old.infolist() if not each.is_dir()}
missing = set(mine) - set(have)
assert mine and not missing, f"not in the wheel: {missing}"
print("laid over:", sorted(name for name in mine if have[name] != mine[name]))
have.update(mine)
record = next(name for name in have if name.endswith(".dist-info/RECORD"))
rows = []
for line in have[record].decode().splitlines():
    name = line.rsplit(",", 2)[0]
    if name in mine:
        digest = base64.urlsafe_b64encode(hashlib.sha256(mine[name]).digest()).rstrip(b"=").decode()
        line = f"{name},sha256={digest},{len(mine[name])}"
    rows.append(line)
have[record] = ("\n".join(rows) + "\n").encode()
with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as new:
    for name, data in have.items():
        new.writestr(name, data)
