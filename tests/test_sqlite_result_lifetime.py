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


def test_scalar_short_reads_and_membership(tmp_path, capsys):
    sample = tmp_path / 'scalars.py'
    sample.write_text('''\
def probe(db, stmt):
    all(mid.startswith('topic') for mid in db.scalars(stmt))
    any(db.scalars(stmt))
    rows = db.scalars(stmt)
    next(iter(rows), None)
    'x' not in rows
    'x' in (mid for mid in db.scalars(stmt))
    'x' in db.scalars(stmt).all()
    with db.scalars(stmt) as managed:
        next(managed)
''', encoding='utf-8')
    assert main([str(sample)]) == 1
    assert [line.rsplit(':', 2)[1] for line in capsys.readouterr().out.splitlines()] == ['2', '3', '5', '6', '7']
    sample.write_text('x in db.execute(stmt).mappings()\nx not in db.execute(stmt).all()\n', encoding='utf-8')
    assert main([str(sample)]) == 1
    assert [line.rsplit(':', 2)[1] for line in capsys.readouterr().out.splitlines()] == ['1']
