"""Lint SQLAlchemy short reads: a connection context doesn't close unfinished results."""

import ast
import sys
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
        if isinstance(expr, ast.GeneratorExp):
            return any(self._open(g.iter) for g in expr.generators)
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and expr.func.id == 'iter' and expr.args:
                return self._open(expr.args[0])
            if isinstance(expr.func, ast.Attribute):
                # Connection.scalars(statement) starts a query; Result.scalars(index) filters one.
                if expr.func.attr in {'execute', 'scalars'}:
                    if any(k.arg == 'statement' for k in expr.keywords):
                        return True
                    if expr.args and not isinstance(expr.args[0], (ast.Constant, ast.JoinedStr)):
                        return True
                if expr.func.attr in {'mappings', 'scalars', 'tuples', 'unique', 'yield_per'}:
                    return self._open(expr.func.value)
                # sqlite3's execute(str, ...) is not a SQLAlchemy result. The latter
                # requires a statement (including text(...)) or exec_driver_sql.
                return expr.func.attr == 'exec_driver_sql'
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

    def visit_Try(self, node):
        # An unconditional close in finally also covers early returns and exceptions.
        for stmt in node.finalbody:
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
                continue
            method = stmt.value.func
            if isinstance(method, ast.Attribute) and method.attr == 'close' and isinstance(method.value, ast.Name):
                self.results.discard(method.value.id)
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in {'any', 'all', 'next'} and node.args:
            if self._open(node.args[0]):
                self.lines.append(node.lineno)
        self.generic_visit(node)

    def visit_Compare(self, node):
        for op, rhs in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)) and self._open(rhs):
                self.lines.append(node.lineno)
                break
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


def main(files: list[str]) -> int:
    failed = False
    for filename in files:
        source = Path(filename).read_text(encoding='utf-8')
        if 'execute' not in source and 'exec_driver_sql' not in source and 'scalars' not in source:
            continue
        check = _ShortReads()
        check.visit(ast.parse(source, filename=filename))
        for line in check.lines:
            print(f'{filename}:{line}: short read can pin a SQLite snapshot; use with conn.execute(...) as result or .all()')
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
