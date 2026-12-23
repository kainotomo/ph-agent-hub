"""Scratch: assert UTC-Z on memory, admin call logs, session-runs finished (Issue #793)."""
import pathlib

# --- memory API -----------------------------------------------------------
p = pathlib.Path("backend/tests/test_memory_api.py")
src = p.read_text()
old = '''        keys = [e["key"] for e in items]
        assert "k1" in keys
        assert "k2" in keys
'''
new = '''        keys = [e["key"] for e in items]
        assert "k1" in keys
        assert "k2" in keys
        # Issue #793 — response timestamps carry the UTC zone.
        assert items[0]["created_at"].endswith("Z")
'''
assert src.count(old) == 1
p.write_text(src.replace(old, new, 1))
print("patched test_memory_api.py")

# --- admin A2A call logs --------------------------------------------------
p = pathlib.Path("backend/tests/test_admin_a2a_call_logs.py")
src = p.read_text()
old = '''        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 5
        assert len(body["items"]) == 2
'''
new = '''        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 5
        assert len(body["items"]) == 2
        # Issue #793 — admin response timestamps carry the UTC zone.
        assert body["items"][0]["created_at"].endswith("Z")
'''
assert src.count(old) == 1
p.write_text(src.replace(old, new, 1))
print("patched test_admin_a2a_call_logs.py")

# --- session run snapshot: finished entries carry started_at --------------
p = pathlib.Path("backend/tests/test_session_runs.py")
src = p.read_text()
old = '''            assert finished[0]["state"] == "finished"
            assert finished[0]["outcome"] == "completed"
'''
new = '''            assert finished[0]["state"] == "finished"
            assert finished[0]["outcome"] == "completed"
            # Issue #793 — the client needs the run's start time to dedupe.
            assert "started_at" in finished[0]
'''
assert src.count(old) == 1
p.write_text(src.replace(old, new, 1))
print("patched test_session_runs.py")
