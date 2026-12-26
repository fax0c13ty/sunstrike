"""Recognize a small additive subset of trusted Alembic scripts, not a sandbox."""

import ast
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Revision:
    revision: str
    down_revision: str | None
    operations: list[str]
    blocked: list[str]


_TYPES = {
    "sa.BigInteger", "sa.Boolean", "sa.CHAR", "sa.Date", "sa.DateTime",
    "sa.Float", "sa.Integer", "sa.JSON", "sa.LargeBinary", "sa.Numeric",
    "sa.SmallInteger", "sa.String", "sa.Text", "sa.Time", "sa.TIMESTAMP",
    "sa.Unicode", "sa.UnicodeText", "sa.Uuid", "sa.UUID", "sa.VARCHAR",
}
_METADATA = {"revision", "down_revision", "branch_labels", "depends_on"}


def _string(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip():
        return node.value
    return None


def _name(node: ast.expr) -> str | None:
    # Autogenerate wraps names produced by a naming convention in op.f(...).
    if isinstance(node, ast.Call) and ast.unparse(node.func) == "op.f":
        return _string(node.args[0]) if len(node.args) == 1 and not node.keywords else None
    return _string(node)


def _plain_type(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):
        # Only simple length/precision arguments and common type options. In
        # particular, Boolean(create_constraint=True) can emit a CHECK.
        options = {"length", "precision", "scale", "asdecimal", "timezone", "as_uuid"}
        if not all(isinstance(arg, ast.Constant) and type(arg.value) is int for arg in node.args):
            return False
        if node.args and ast.unparse(node.func) == "sa.Boolean":
            return False
        if not all(kw.arg in options and isinstance(kw.value, ast.Constant) for kw in node.keywords):
            return False
        node = node.func
    return ast.unparse(node) in _TYPES


def _column(node: ast.expr, *, new_table: bool) -> str | None:
    if not isinstance(node, ast.Call) or ast.unparse(node.func) != "sa.Column":
        return None
    if len(node.args) != 2 or not _plain_type(node.args[1]):
        return None
    if new_table:
        allowed = {"nullable", "primary_key", "autoincrement", "comment"}
        if not all(kw.arg in allowed and isinstance(kw.value, ast.Constant)
                   for kw in node.keywords):
            return None
    else:
        # Require explicit nullability and no defaults, indexes or constraints.
        if len(node.keywords) != 1:
            return None
        kw = node.keywords[0]
        if (kw.arg != "nullable" or not isinstance(kw.value, ast.Constant)
                or kw.value.value is not True):
            return None
    return _string(node.args[0])


def _new_table_constraint(node: ast.expr) -> bool:
    return (isinstance(node, ast.Call)
            and ast.unparse(node.func) in ("sa.PrimaryKeyConstraint", "sa.UniqueConstraint")
            and all(_string(arg) for arg in node.args)
            and all(kw.arg == "name" and _name(kw.value) for kw in node.keywords))


def _operation(call: ast.Call) -> tuple[str, str | None]:
    """Describe the operation and return a reason if it needs review."""
    method = ast.unparse(call.func)
    args = call.args
    if method == "op.create_table" and len(args) >= 2 and (table := _string(args[0])):
        if (not call.keywords and _column(args[1], new_table=True)
                and all(_column(arg, new_table=True) or _new_table_constraint(arg) for arg in args[2:])):
            return f"create table {table}", None
        return f"create table {table}", "unsupported column, constraint or table option"
    if method == "op.add_column" and len(args) == 2 and (table := _string(args[0])):
        if not call.keywords and (column := _column(args[1], new_table=False)):
            return f"add column {table}.{column}", None
        return f"add column to {table}", "expected a nullable column without defaults or constraints"
    if method == "op.create_index" and len(args) == 3:
        index, table, columns = _name(args[0]), _string(args[1]), args[2]
        if (index and table and isinstance(columns, (ast.List, ast.Tuple))
                and columns.elts and all(_string(col) for col in columns.elts)):
            description = f"create index {index} on {table}"
            if all(kw.arg == "unique" and isinstance(kw.value, ast.Constant)
                   and kw.value.value is False for kw in call.keywords):
                return description, None
            return description, "expected a non-unique index without additional options"
    return method, "unsupported or dynamic upgrade operation"


def _import(node: ast.Import | ast.ImportFrom) -> bool:
    if isinstance(node, ast.Import):
        return all(alias.name == "sqlalchemy" and alias.asname == "sa" for alias in node.names)
    allowed = {
        "__future__": {"annotations"},
        "alembic": {"op"},
        "typing": {"Optional", "Sequence", "Union"},
        "collections.abc": {"Sequence"},
    }
    names = allowed.get(node.module or "", set())
    return not node.level and all(alias.asname is None and alias.name in names for alias in node.names)


def _annotation(node: ast.expr | None) -> bool:
    return node is None or all(isinstance(part, (
        ast.Name, ast.Load, ast.Subscript, ast.Tuple, ast.Constant, ast.BinOp, ast.BitOr,
    )) for part in ast.walk(node))


def _noop(node: ast.stmt) -> bool:
    return isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def inspect_revision(path: Path) -> Revision:
    """Read metadata and classify upgrade statements without importing the script."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except SyntaxError as exc:
        raise ValueError(f"{path}:{exc.lineno}: {exc.msg}") from exc

    metadata: dict[str, str | None] = {}
    functions: dict[str, ast.FunctionDef] = {}
    operations: list[str] = []
    blocked: list[str] = []
    for node in tree.body:
        if _noop(node) or (isinstance(node, (ast.Import, ast.ImportFrom)) and _import(node)):
            continue
        if isinstance(node, ast.FunctionDef) and node.name in {"upgrade", "downgrade"}:
            if node.name in functions:
                raise ValueError(f"{path}: duplicate {node.name} definition")
            functions[node.name] = node
            args = node.args
            if (node.decorator_list or args.posonlyargs or args.args or args.kwonlyargs
                    or args.vararg or args.kwarg or not _annotation(node.returns)
                    or getattr(node, "type_params", None)):
                blocked.append(f"line {node.lineno}: unsupported {node.name} definition")
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id in _METADATA:
                key = targets[0].id
                if key in metadata:
                    raise ValueError(f"{path}: duplicate {key}")
                if isinstance(node, ast.AnnAssign) and not _annotation(node.annotation):
                    blocked.append(f"line {node.lineno}: unsupported annotation for {key}")
                value = node.value
                if isinstance(value, ast.Constant) and value.value is None and key != "revision":
                    metadata[key] = None
                elif key in {"revision", "down_revision"} and value and (name := _string(value)):
                    metadata[key] = name
                else:
                    raise ValueError(f"{path}: invalid {key}; expected a linear revision")
                continue
        blocked.append(f"line {node.lineno}: unsupported module statement ({type(node).__name__})")

    revision = metadata.get("revision")
    if not revision or "down_revision" not in metadata or "upgrade" not in functions:
        raise ValueError(f"{path}: expected revision, down_revision and upgrade()")
    if metadata["down_revision"] == revision:
        raise ValueError(f"{path}: revision cannot refer to itself")

    for stmt in functions["upgrade"].body:
        if _noop(stmt):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            description, reason = _operation(stmt.value)
        else:
            description, reason = type(stmt).__name__, "unsupported upgrade statement"
        operations.append(description)
        if reason:
            blocked.append(f"line {stmt.lineno}: {description}: {reason}")
    return Revision(revision, metadata["down_revision"], operations, blocked)
