import pathlib
p = pathlib.Path("backend/src/api/chat.py")
src = p.read_text()
pairs = [
 ("from ..core.schemas import UtcDatetime\n",
  "from ..core.schemas import UtcDatetime, iso_utc, to_naive_utc\n"),
 ('        "created_at": session.created_at.isoformat(),\n'
  '        "updated_at": session.updated_at.isoformat(),\n',
  '        "created_at": iso_utc(session.created_at),\n'
  '        "updated_at": iso_utc(session.updated_at),\n'),
 # temp-message cursor (Redis path)
 ("            cursor_ts_str, cursor_id = _parse_cursor(before)\n"
  "            cursor_ts = _parse_datetime(cursor_ts_str)\n"
  "            filtered = [\n",
  "            cursor_ts_str, cursor_id = _parse_cursor(before)\n"
  "            cursor_ts = to_naive_utc(_parse_datetime(cursor_ts_str))\n"
  "            filtered = [\n"),
 # DB cursor bind
 ("            cursor_ts_str, cursor_id = _parse_cursor(before)\n"
  "            cursor_ts = _parse_datetime(cursor_ts_str)\n"
  "            query = query.where(\n",
  "            cursor_ts_str, cursor_id = _parse_cursor(before)\n"
  "            # A MariaDB DATETIME column carries no zone: bind naive UTC.\n"
  "            cursor_ts = to_naive_utc(_parse_datetime(cursor_ts_str))\n"
  "            query = query.where(\n"),
 # _fmt_dt
 ('    if isinstance(dt_val, datetime):\n'
  '        return dt_val.isoformat()\n',
  '    if isinstance(dt_val, datetime):\n'
  '        return iso_utc(dt_val)\n'),
]
for old, new in pairs:
    n = src.count(old)
    assert n == 1, (n, old[:70])
    src = src.replace(old, new)
p.write_text(src)
print("ok chat.py")
