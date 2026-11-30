package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// fileDERPMapCache keeps the Tailcat DERP map on disk so a restarted sidecar
// still finds its pinned region when the map server is unreachable. Tailcat
// revalidates entries older than an hour and falls back to any stored entry.
type fileDERPMapCache struct {
	path string
	mu   sync.Mutex
}

type cacheEntry struct {
	Data     []byte    `json:"data"`
	ETag     string    `json:"etag"`
	StoredAt time.Time `json:"stored_at"`
}

func (c *fileDERPMapCache) load() map[string]cacheEntry {
	entries := map[string]cacheEntry{}
	raw, err := os.ReadFile(c.path)
	if err != nil || json.Unmarshal(raw, &entries) != nil {
		return map[string]cacheEntry{}
	}
	return entries
}

func (c *fileDERPMapCache) Get(url string) ([]byte, string, time.Time, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.load()[url]
	if !ok || len(entry.Data) == 0 {
		return nil, "", time.Time{}, false
	}
	return entry.Data, entry.ETag, entry.StoredAt, true
}

func (c *fileDERPMapCache) Put(url string, data []byte, etag string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	entries := c.load()
	entries[url] = cacheEntry{Data: data, ETag: etag, StoredAt: time.Now().UTC()}
	encoded, err := json.Marshal(entries)
	if err != nil {
		return err
	}
	temporary, err := os.CreateTemp(filepath.Dir(c.path), ".derpmap-*.part")
	if err != nil {
		return err
	}
	defer os.Remove(temporary.Name())
	if _, err := temporary.Write(encoded); err != nil {
		temporary.Close()
		return err
	}
	if err := temporary.Close(); err != nil {
		return err
	}
	return os.Rename(temporary.Name(), c.path)
}
