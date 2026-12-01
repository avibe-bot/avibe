import os

import pytest

from core.agent_core.tools import windows_files
from core.agent_core.tools.edit import EditTool
from core.agent_core.tools.read import ImageUnreadable, ReadTool, read_image
from core.agent_core.tools.write import WriteTool
from tests.agent_core.tools.conftest import result_text


@pytest.mark.parametrize(('db_name', 'read_line', 'edit_line'), [
    ('vibe.sqlite',
     "Cannot read picture: it is part of Avibe's live database, which file tools do not open; read it with `vibe data query`.",
     "Could not edit file: picture. It is part of Avibe's live database, which file tools do not open."),
    ('mobile/mobile.sqlite3',
     "Cannot read picture: it is part of Avibe's private device and Health store, which file tools do not open; use Avibe's device and Health commands.",
     "Could not edit file: picture. It is part of Avibe's private device and Health store, which file tools do not open."),
])
@pytest.mark.parametrize('suffix', ['', '-journal', '-wal', '-shm'])
@pytest.mark.asyncio
async def test_database_file_tools_and_reference_refusals(tmp_path, monkeypatch, make_ctx, db_name, suffix, read_line, edit_line):
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    db = home / 'state' / (db_name + suffix)
    db.parent.mkdir(parents=True)
    db.write_bytes(b'not an image')
    alias = tmp_path / 'picture'
    os.link(db, alias)
    # No tool may open the alias and *then* reject it: the close is the hazard.
    original = os.open

    def checked(path, *args, **kwargs):
        if os.path.exists(path):
            assert not os.path.samefile(path, db), 'raw open of protected identity'
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', checked)
    # Native data-access probes on Windows don't go through os.open.
    def unexpected_native_open(path):
        pytest.fail(f'protected file reached native data-access probe: {path}')

    monkeypatch.setattr(windows_files, 'open_for_reading', unexpected_native_open)
    monkeypatch.setattr(windows_files, 'may_write', unexpected_native_open)
    for tool, args, expected in [
        (ReadTool(), {'path': 'picture'}, read_line),
        (WriteTool(), {'path': 'picture', 'content': 'replacement'}, edit_line),
        (EditTool(), {'path': 'picture', 'edits': [{'oldText': 'not', 'newText': 'is'}]}, edit_line),
    ]:
        result = await tool.execute(args, make_ctx())
        assert result.is_error and result_text(result) == expected
    assert alias.samefile(db) and db.read_bytes() == b'not an image'
    with pytest.raises(ImageUnreadable) as refused:
        read_image('picture', str(tmp_path))
    assert refused.value.reason == read_line
