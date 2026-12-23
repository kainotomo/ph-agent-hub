"""Scratch: rewrite bare `datetime` Pydantic fields to `UtcDatetime` (Issue #793)."""
import ast
import pathlib
import sys

IMPORT = "from ..core.schemas import UtcDatetime"
roots = [pathlib.Path("backend/src/api"), pathlib.Path("backend/src/models")]
changed_files = []
total = 0

for root in roots:
    for path in sorted(root.rglob("*.py")):
        src = path.read_text()
        tree = ast.parse(src)
        edits = []  # (lineno, new_line)
        has_field = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(b) for b in node.bases]
            if not any(
                b.split("[")[0].split(".")[-1] in {"BaseModel", "SQLModel"}
                for b in bases
            ):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.AnnAssign):
                    continue
                ann = ast.unparse(stmt.annotation)
                if ann not in {"datetime", "datetime | None", "Optional[datetime]"}:
                    continue
                if "UtcDatetime" in ann:
                    continue
                has_field = True
                new_ann = ann.replace("datetime", "UtcDatetime")
                line = src.splitlines()[stmt.lineno - 1]
                old = ast.unparse(stmt.annotation)
                if old not in line:
                    print(f"SKIP (multiline): {path}:{stmt.lineno}")
                    continue
                edits.append(
                    (stmt.lineno, line.replace(old, new_ann, 1))
                )
        if not has_field:
            continue

        lines = src.splitlines()
        for lineno, new_line in edits:
            lines[lineno - 1] = new_line

        # Insert the import after the last top-level import statement.
        import_lines = [
            n.end_lineno
            for n in tree.body
            if isinstance(n, (ast.Import, ast.ImportFrom))
        ]
        if not import_lines:
            print(f"NO IMPORTS: {path}")
            sys.exit(1)
        if IMPORT not in lines:
            lines.insert(import_lines[-1], IMPORT)

        path.write_text("\n".join(lines) + "\n")
        changed_files.append(str(path))
        total += len(edits)

print(f"files={len(changed_files)} fields={total}")
for f in changed_files:
    print(" ", f)
