"""Scratch: list bare `datetime` fields on Pydantic models (Issue #793 sweep)."""
import ast, pathlib

roots = [pathlib.Path("backend/src/api"), pathlib.Path("backend/src/models")]
total = 0
for root in roots:
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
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
                if "datetime" in ann and "UtcDatetime" not in ann:
                    print(
                        f"{path}:{stmt.lineno}:{node.name}."
                        f"{ast.unparse(stmt.target)} :: {ann}"
                    )
                    total += 1
print("TOTAL", total)
