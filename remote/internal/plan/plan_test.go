package plan

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testPlan() Plan {
	return Plan{
		ConnectionID: "conn-1",
		Tool:         "write_file",
		Path:         "src/a.txt",
		Operation:    "update",
		Mode:         "0644",
		Content:      "new content\n",
		BeforeSHA256: strings.Repeat("a", 64),
		AfterSHA256:  strings.Repeat("b", 64),
	}
}

func TestSaveLoadAndHash(t *testing.T) {
	store := New(t.TempDir(), time.Minute, 4, 1<<20)
	saved, err := store.Save(testPlan())
	if err != nil {
		t.Fatal(err)
	}
	if saved.PlanID == "" || len(saved.PlanID) != 32 {
		t.Fatalf("plan id = %q", saved.PlanID)
	}
	loaded, err := store.Load(saved.PlanID)
	if err != nil {
		t.Fatal(err)
	}
	if loaded.SHA256() != saved.SHA256() {
		t.Fatal("plan hash changed after reload")
	}
	if loaded.PlanID != saved.PlanID || loaded.Content != saved.Content {
		t.Fatalf("loaded = %+v", loaded)
	}
	if err := store.Delete(saved.PlanID); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Load(saved.PlanID); !errors.Is(err, ErrNotFound) {
		t.Fatalf("load after delete = %v", err)
	}
}

func TestExpiredPlan(t *testing.T) {
	store := New(t.TempDir(), time.Hour, 4, 1<<20)
	store.Now = func() time.Time { return time.Now().UTC().Add(-2 * time.Hour) }
	saved, err := store.Save(testPlan())
	if err != nil {
		t.Fatal(err)
	}
	store.Now = func() time.Time { return time.Now().UTC() }
	if _, err := store.Load(saved.PlanID); !errors.Is(err, ErrExpired) {
		t.Fatalf("load = %v, want ErrExpired", err)
	}
	if _, err := os.Stat(filepath.Join(store.Dir, saved.PlanID+".json")); !os.IsNotExist(err) {
		t.Fatalf("expired plan file still exists: %v", err)
	}
}

func TestLoadRejectsPathTraversalAndCorruption(t *testing.T) {
	store := New(t.TempDir(), time.Minute, 4, 1<<20)
	if _, err := store.Load("../../etc/passwd"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("traversal load = %v", err)
	}
	if err := os.WriteFile(filepath.Join(store.Dir, "0123456789abcdef0123456789abcdef.json"), []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Load("0123456789abcdef0123456789abcdef"); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("corrupt load = %v", err)
	}
}

func TestPruneKeepsNewestWithinBudget(t *testing.T) {
	store := New(t.TempDir(), time.Hour, 2, 1<<20)
	for i := 0; i < 3; i++ {
		if _, err := store.Save(testPlan()); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.Prune(); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(store.Dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 2 {
		t.Fatalf("entries = %d, want 2", len(entries))
	}
}
