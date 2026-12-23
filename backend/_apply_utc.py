"""Issue #793 — mechanical sweep: str/dict datetime sites + DB bind normalisation."""
import pathlib

def patch(path, pairs):
    p = pathlib.Path(path)
    src = p.read_text()
    for old, new in pairs:
        n = src.count(old)
        assert n == 1, f"{path}: expected 1 occurrence, found {n}: {old[:80]!r}"
        src = src.replace(old, new)
    p.write_text(src)
    print("patched", path)


# 1. rag_service.list_documents -> iso_utc
patch("backend/src/services/rag_service.py", [
    ("from ..core.config import settings\n",
     "from ..core.config import settings\nfrom ..core.schemas import iso_utc\n"),
    ('            "created_at": row.created_at.isoformat() if row.created_at else None,\n',
     '            "created_at": iso_utc(row.created_at),\n'),
])

# 2. credentials response -> iso_utc
patch("backend/src/api/credentials.py", [
    ("from ..core.exceptions import NotFoundError, ValidationError\n",
     "from ..core.exceptions import NotFoundError, ValidationError\nfrom ..core.schemas import iso_utc\n"),
    ("        created_at=cred.created_at.isoformat() if cred.created_at else \"\",\n"
     "        updated_at=cred.updated_at.isoformat() if cred.updated_at else \"\",\n",
     "        created_at=iso_utc(cred.created_at) or \"\",\n"
     "        updated_at=iso_utc(cred.updated_at) or \"\",\n"),
])

# 3. admin license expires_at -> iso_utc
patch("backend/src/api/admin.py", [
    ("        expires_at=info.expires_at.isoformat() if info else None,\n",
     "        expires_at=iso_utc(info.expires_at) if info else None,\n"),
    ("from ..core.schemas import UtcDatetime\n",
     "from ..core.schemas import UtcDatetime, iso_utc, to_naive_utc\n"),
])
