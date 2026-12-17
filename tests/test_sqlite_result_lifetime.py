"""A connection context returns it to the pool; it does not close unfinished results."""

import ast
from pathlib import Path


class _ShortReads(ast.NodeVisitor):
    """Check direct iteration and local aliases, not arbitrary data flow."""

    def __init__(self):
        self.results = set()
        self.lines = []

    def visit_FunctionDef(self, node):
        outer, self.results = self.results, set()
        self.generic_visit(node)
        self.results = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _open(self, expr):
        if isinstance(expr, ast.Name):
            return expr.id in self.results
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and expr.func.id == 'iter' and expr.args:
                return self._open(expr.args[0])
            if isinstance(expr.func, ast.Attribute):
                if expr.func.attr in {'mappings', 'scalars', 'tuples', 'unique', 'yield_per'}:
                    return self._open(expr.func.value)
                # sqlite3's execute(str, ...) is not a SQLAlchemy result. The latter
                # requires a statement (including text(...)) or exec_driver_sql.
                return expr.func.attr == 'exec_driver_sql' or (
                    expr.func.attr == 'execute' and expr.args
                    and not isinstance(expr.args[0], (ast.Constant, ast.JoinedStr))
                )
        return False

    def visit_Assign(self, node):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                if self._open(node.value):
                    self.results.add(target.id)
                else:
                    self.results.discard(target.id)
        self.generic_visit(node)

    visit_AnnAssign = visit_Assign

    def visit_With(self, node):
        # Both `with result:` and `with conn.execute(...) as result:` own cleanup.
        for item in node.items:
            for expr in (item.context_expr, item.optional_vars):
                if isinstance(expr, ast.Name):
                    self.results.discard(expr.id)
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in {'any', 'all', 'next'} and node.args:
            arg = node.args[0]
            if self._open(arg) or (isinstance(arg, ast.GeneratorExp) and any(self._open(g.iter) for g in arg.generators)):
                self.lines.append(node.lineno)
        self.generic_visit(node)

    def visit_For(self, node):
        if self._open(node.iter) and any(_exits_loop(stmt) for stmt in node.body):
            self.lines.append(node.lineno)
        self.generic_visit(node)


def _exits_loop(node, nested=False):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return False
    if isinstance(node, ast.Return) or (not nested and isinstance(node, ast.Break)):
        return True
    nested = nested or isinstance(node, (ast.For, ast.AsyncFor, ast.While))
    return any(_exits_loop(child, nested) for child in ast.iter_child_nodes(node))


def test_no_short_circuit_over_open_sqlite_results():
    root = Path(__file__).resolve().parents[1]
    failures = []
    for package in ('storage', 'core'):
        for path in sorted((root / package).rglob('*.py')):
            source = path.read_text(encoding='utf-8')
            if 'execute' not in source and 'exec_driver_sql' not in source:
                continue
            check = _ShortReads()
            check.visit(ast.parse(source, filename=str(path)))
            failures.extend(f'{path.relative_to(root)}:{line}' for line in check.lines)
    assert not failures, 'Use with conn.execute(...) as result or exhaust with .all():\n' + '\n'.join(failures)
