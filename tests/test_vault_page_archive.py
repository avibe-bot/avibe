"""The Mac app carries the Vault sandbox release this Avibe pins, byte for byte."""

from __future__ import annotations

import json

from scripts import vault_page_archive as archive


def _pins() -> dict[str, dict]:
    pins = [json.loads(path.read_text(encoding="utf-8")) for path in archive.PAGES.glob("*.json")]
    return {pin["buildHash"]: pin for pin in [json.loads(archive.PIN.read_text(encoding="utf-8")), *pins]}


def test_every_archive_holds_exactly_the_files_its_pin_names():
    pins = _pins()
    assert {path.name.removesuffix(".tar.gz") for path in archive.PAGES.glob("*.tar.gz")} == set(pins)
    for build, pin in pins.items():
        files = archive.unpack((archive.PAGES / f"{build}.tar.gz").read_bytes())
        assert {name: archive.sum_of(body) for name, body in files.items()} == archive.wanted(pin)


def test_the_app_names_the_pinned_release_first_and_every_archive_once():
    """A new pin needs a new archive, or the Vault of a Mac on this Avibe would not open."""
    source = (archive.ROOT / "desktop/src-tauri/src/vault_page.rs").read_text(encoding="utf-8")
    pin = json.loads(archive.PIN.read_text(encoding="utf-8"))["buildHash"]
    named = [part.split(".tar.gz")[0] for part in source.split('include_bytes!("../vault-pages/')[1:]]
    assert named[0] == pin, "pack the release with scripts/vault_page_archive.py and name it in vault_page.rs"
    assert sorted(named) == sorted(_pins())


def test_the_same_files_pack_to_the_same_bytes(tmp_path, monkeypatch, capsys):
    pin = json.loads(archive.PIN.read_text(encoding="utf-8"))
    packed = (archive.PAGES / f"{pin['buildHash']}.tar.gz").read_bytes()
    dist = tmp_path / "dist"
    for name, body in archive.unpack(packed).items():
        path = dist / "v" / pin["buildHash"] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    monkeypatch.setattr(archive, "ROOT", tmp_path)
    monkeypatch.setattr(archive, "PAGES", tmp_path)
    assert archive.main(dist) == 0
    # Compressors differ between systems; what is inside must not.
    assert archive.unpack((tmp_path / f"{pin['buildHash']}.tar.gz").read_bytes()) == archive.unpack(packed)

    (dist / "v" / pin["buildHash"] / "index.html").write_bytes(b"<!doctype html>")
    assert archive.main(dist) == 1
    assert "not the pinned file: index.html" in capsys.readouterr().err
