// Package plan stores pending, reviewable file mutations on the remote host.
//
// A reviewed change is not written until the user accepts it. The helper keeps
// the exact proposed operation in a 0600 file under its state directory; the
// hub stores only the plan id, plan hash and a bounded diff preview. Applying a
// plan re-reads it, verifies the hash and re-checks the target against the
// pre-image hash before touching the workspace.
package plan

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"time"
)

const (
	// Version is the on-disk plan format.
	Version = 1
	// DefaultTTL bounds how long an undecided plan remains applicable.
	DefaultTTL = 30 * time.Minute
	// DefaultMaxEntries and DefaultMaxBytes bound the state directory.
	DefaultMaxEntries = 32
	DefaultMaxBytes   = 128 << 20
	dirPerm           = 0o700
	filePerm          = 0o600
)

var (
	// ErrNotFound means the plan id has no file.
	ErrNotFound = errors.New("plan not found")
	// ErrExpired means the plan's TTL has passed.
	ErrExpired = errors.New("plan expired")
	// ErrCorrupt means the file exists but is not a valid plan.
	ErrCorrupt = errors.New("plan corrupt")
)

var idRe = regexp.MustCompile(`^[a-f0-9]{32}$`)

// Plan is one proposed mutation. Content fields belong to exactly one tool.
type Plan struct {
	Version      int       `json:"version"`
	PlanID       string    `json:"plan_id"`
	CreatedAt    time.Time `json:"created_at"`
	ExpiresAt    time.Time `json:"expires_at"`
	ConnectionID string    `json:"connection_id"`
	Tool         string    `json:"tool"`
	Path         string    `json:"path"`
	Operation    string    `json:"operation"`
	Mode         string    `json:"mode,omitempty"`
	CreateDirs   bool      `json:"create_dirs,omitempty"`
	Content      string    `json:"content,omitempty"`
	OldString    string    `json:"old_string,omitempty"`
	NewString    string    `json:"new_string,omitempty"`
	ReplaceAll   bool      `json:"replace_all,omitempty"`
	BeforeSHA256 string    `json:"before_sha256,omitempty"`
	AfterSHA256  string    `json:"after_sha256,omitempty"`
}

// SHA256 is the canonical hash of the plan as stored. Applying a plan binds
// the approval token to this value, so the exact proposed content is reviewed
// and applied.
func (p Plan) SHA256() string {
	raw, err := json.Marshal(p)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// Store is one connection/user plan directory.
type Store struct {
	Dir        string
	TTL        time.Duration
	MaxEntries int
	MaxBytes   int64
	Now        func() time.Time
}

// New returns a store. Zero values select the defaults.
func New(dir string, ttl time.Duration, maxEntries int, maxBytes int64) *Store {
	if ttl <= 0 {
		ttl = DefaultTTL
	}
	if maxEntries <= 0 {
		maxEntries = DefaultMaxEntries
	}
	if maxBytes <= 0 {
		maxBytes = DefaultMaxBytes
	}
	return &Store{
		Dir:        dir,
		TTL:        ttl,
		MaxEntries: maxEntries,
		MaxBytes:   maxBytes,
		Now:        func() time.Time { return time.Now().UTC() },
	}
}

func (s *Store) now() time.Time {
	if s != nil && s.Now != nil {
		return s.Now().UTC()
	}
	return time.Now().UTC()
}

func (s *Store) path(id string) string {
	return filepath.Join(s.Dir, id+".json")
}

// Save assigns an id and timestamps when missing, writes the plan atomically
// and prunes old entries. It returns the stored plan.
func (s *Store) Save(p Plan) (Plan, error) {
	if s == nil || s.Dir == "" {
		return Plan{}, errors.New("plan store is not configured")
	}
	if p.PlanID == "" {
		p.PlanID = newID()
	}
	if !idRe.MatchString(p.PlanID) {
		return Plan{}, fmt.Errorf("invalid plan id")
	}
	now := s.now()
	p.Version = Version
	if p.CreatedAt.IsZero() {
		p.CreatedAt = now
	}
	if p.ExpiresAt.IsZero() {
		p.ExpiresAt = now.Add(s.TTL)
	}
	if p.Tool == "" || p.Path == "" || p.Operation == "" || p.ConnectionID == "" {
		return Plan{}, fmt.Errorf("incomplete plan")
	}
	if err := os.MkdirAll(s.Dir, dirPerm); err != nil {
		return Plan{}, err
	}
	if err := os.Chmod(s.Dir, dirPerm); err != nil {
		return Plan{}, err
	}
	raw, err := json.Marshal(p)
	if err != nil {
		return Plan{}, err
	}
	tmp, err := os.CreateTemp(s.Dir, ".plan-*.tmp")
	if err != nil {
		return Plan{}, err
	}
	tmpName := tmp.Name()
	defer func() { _ = os.Remove(tmpName) }()
	if err := tmp.Chmod(filePerm); err != nil {
		tmp.Close()
		return Plan{}, err
	}
	if _, err := tmp.Write(raw); err != nil {
		tmp.Close()
		return Plan{}, err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return Plan{}, err
	}
	if err := tmp.Close(); err != nil {
		return Plan{}, err
	}
	if err := os.Rename(tmpName, s.path(p.PlanID)); err != nil {
		return Plan{}, err
	}
	_ = s.Prune()
	return p, nil
}

// Load returns a plan, refusing an unknown id or an expired entry.
func (s *Store) Load(id string) (Plan, error) {
	if s == nil || !idRe.MatchString(id) {
		return Plan{}, ErrNotFound
	}
	raw, err := os.ReadFile(s.path(id))
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return Plan{}, ErrNotFound
		}
		return Plan{}, err
	}
	var p Plan
	if err := json.Unmarshal(raw, &p); err != nil {
		return Plan{}, ErrCorrupt
	}
	if p.Version != Version || p.PlanID != id || p.Tool == "" || p.Path == "" {
		return Plan{}, ErrCorrupt
	}
	if !p.ExpiresAt.After(s.now()) {
		_ = s.Delete(id)
		return Plan{}, ErrExpired
	}
	return p, nil
}

// Delete removes a plan. A missing file is not an error.
func (s *Store) Delete(id string) error {
	if s == nil || !idRe.MatchString(id) {
		return nil
	}
	err := os.Remove(s.path(id))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

// Prune removes expired entries and then the oldest entries until both the
// count and byte budgets hold. Pruning is best effort: a damaged entry is
// removed, an I/O error leaves the rest for the next call.
func (s *Store) Prune() error {
	if s == nil || s.Dir == "" {
		return nil
	}
	entries, err := os.ReadDir(s.Dir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	type candidate struct {
		name    string
		modTime time.Time
		size    int64
	}
	now := s.now()
	var keep []candidate
	for _, entry := range entries {
		name := entry.Name()
		if entry.IsDir() || filepath.Ext(name) != ".json" {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			continue
		}
		path := filepath.Join(s.Dir, name)
		raw, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		var p Plan
		if err := json.Unmarshal(raw, &p); err != nil || p.Version != Version {
			_ = os.Remove(path)
			continue
		}
		if !p.ExpiresAt.After(now) {
			_ = os.Remove(path)
			continue
		}
		keep = append(keep, candidate{name: name, modTime: info.ModTime(), size: info.Size()})
	}
	sort.Slice(keep, func(i, j int) bool { return keep[i].modTime.Before(keep[j].modTime) })
	var total int64
	for _, c := range keep {
		total += c.size
	}
	for len(keep) > 0 && (len(keep) > s.MaxEntries || total > s.MaxBytes) {
		oldest := keep[0]
		_ = os.Remove(filepath.Join(s.Dir, oldest.name))
		total -= oldest.size
		keep = keep[1:]
	}
	return nil
}

func newID() string {
	var buf [16]byte
	if _, err := rand.Read(buf[:]); err != nil {
		// crypto/rand failure is unrecoverable for a security-sensitive id.
		panic("crypto/rand failed: " + err.Error())
	}
	return hex.EncodeToString(buf[:])
}
