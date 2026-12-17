"""Exercise the lint command on synthetic code, not the application's source."""

from scripts.check_sqlite_results import main


def test_short_read_diagnostics(tmp_path, capsys):
    sample = tmp_path / 'example.py'
    sample.write_text('''\
def probe(db, stmt):
    rows = db.execute(stmt).mappings()
    any(x for x in rows)
    all(x for x in db.execute(stmt))
    next(iter(db.execute(stmt)))
    for x in rows:
        if x: break
    for x in db.execute(stmt).scalars():
        if x: return x
''', encoding='utf-8')
    assert main([str(sample)]) == 1
    diagnostics = capsys.readouterr().out.splitlines()
    assert [line.rsplit(':', 2)[1] for line in diagnostics] == ['3', '4', '5', '6', '8']

    sample.write_text('''\
def probe(db, stmt):
    with db.execute(stmt) as rows:
        any(x for x in rows.mappings())
    all(db.execute(stmt).all())
    rows = db.execute(stmt)
    try:
        return next(rows, None)
    finally:
        rows.close()
''', encoding='utf-8')
    assert main([str(sample)]) == 0
