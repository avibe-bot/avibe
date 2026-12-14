# This is a template. tests/fixtures/voice_codec.py copies it, as ``sitecustomize.py``, into a
# test-owned directory and writes a ``voice-codec-test.json`` beside it. Nothing imports it directly.
import hashlib
import importlib.machinery
import json
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent


class _VoiceCodecTestManifest:
    """Give a spawned device process the manifest and exact codec its test installed.

    The real device process builds its own manager. This test-only import hook gives that manager
    the fixture manifest and permits only the fixture's team, path, and digest to stand in for a
    production signature. Every other library and team still goes through the real requirement.
    """

    def __init__(self, installed, manifest, digest, team_id):
        self.installed = pathlib.Path(installed).resolve()
        self.manifest = manifest
        self.digest = digest
        self.team_id = team_id

    def find_spec(self, name, path=None, target=None):
        if name != "core.voice_codec_runtime":
            return None
        sys.meta_path.remove(self)  # One import, then out of the way.
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        real_exec_module = spec.loader.exec_module
        installed = self.installed
        manifest = self.manifest
        expected_digest = self.digest
        expected_team = self.team_id

        def exec_module(module):
            real_exec_module(module)
            real_check = module.satisfies_team

            def satisfies_team(binary, team):
                candidate = pathlib.Path(binary)
                try:
                    exact_fixture = (
                        team == expected_team
                        and candidate.resolve() == installed
                        and hashlib.sha256(candidate.read_bytes()).hexdigest() == expected_digest
                    )
                except OSError:
                    exact_fixture = False
                return exact_fixture or real_check(binary, team)

            module.satisfies_team = satisfies_team
            module.set_manager_for_tests(module.VoiceCodecRuntimeManager(manifest_path=manifest))

        spec.loader.exec_module = exec_module
        return spec


try:
    _test = json.loads((_HERE / "voice-codec-test.json").read_text(encoding="utf-8"))
except (OSError, ValueError):
    pass  # Not a device test's process: nothing to give it.
else:
    sys.meta_path.insert(0, _VoiceCodecTestManifest(
        _test["installed"], _test["manifest"], _test["sha256"], _test["team_id"]
    ))
