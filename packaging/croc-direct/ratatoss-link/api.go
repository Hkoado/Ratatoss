package main

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"sync"
	"time"

	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
)

const maxRequestBytes = 1 << 20

// API is the loopback HTTP surface the Node drives. Every request needs the
// per-launch bearer token from the stdin config.
type API struct {
	link     *Link
	token    []byte
	listener net.Listener
	server   *http.Server
	shutdown chan struct{}
	once     sync.Once
}

func startAPI(link *Link, token string) (*API, error) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, fmt.Errorf("open loopback API: %w", err)
	}
	api := &API{link: link, token: []byte("Bearer " + token), listener: listener, shutdown: make(chan struct{})}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /v1/status", api.status)
	mux.HandleFunc("PUT /v1/allowed", api.putAllowed)
	mux.HandleFunc("PUT /v1/services", api.putServices)
	mux.HandleFunc("POST /v1/dials", api.postDial)
	mux.HandleFunc("DELETE /v1/dials", api.deleteDials)
	mux.HandleFunc("POST /v1/shutdown", api.postShutdown)
	api.server = &http.Server{Handler: api.authorize(mux), ReadHeaderTimeout: 10 * time.Second}
	go func() { _ = api.server.Serve(listener) }()
	return api, nil
}

func (a *API) Addr() string { return a.listener.Addr().String() }

func (a *API) Close() {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = a.server.Shutdown(ctx)
}

func (a *API) authorize(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), a.token) != 1 {
			writeError(w, http.StatusUnauthorized, "missing or wrong API token")
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, maxRequestBytes)
		next.ServeHTTP(w, r)
	})
}

func (a *API) status(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, a.link.Status())
}

func (a *API) putAllowed(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Keys []string `json:"keys"`
	}
	if !decode(w, r, &body) {
		return
	}
	if body.Keys == nil {
		writeError(w, http.StatusBadRequest, "keys is required")
		return
	}
	keys := make([]key.NodePublic, 0, len(body.Keys))
	for _, text := range body.Keys {
		k, err := parsePublicKey(text)
		if err != nil {
			writeError(w, http.StatusBadRequest, "key "+err.Error())
			return
		}
		keys = append(keys, k)
	}
	if err := a.link.SetAllowed(keys); err != nil {
		writeError(w, http.StatusBadRequest, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]int{"allowed": len(keys)})
}

func (a *API) putServices(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Ports map[string]string `json:"ports"`
	}
	if !decode(w, r, &body) {
		return
	}
	if body.Ports == nil {
		writeError(w, http.StatusBadRequest, "ports is required")
		return
	}
	services, err := parseServices(body.Ports)
	if err != nil {
		writeError(w, http.StatusBadRequest, err.Error())
		return
	}
	a.link.SetServices(services)
	writeJSON(w, http.StatusOK, map[string]int{"services": len(services)})
}

func (a *API) postDial(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Peer     string `json:"peer"`
		RegionID int    `json:"region_id"`
		Port     int    `json:"port"`
	}
	if !decode(w, r, &body) {
		return
	}
	peer, err := parsePublicKey(body.Peer)
	if err != nil {
		writeError(w, http.StatusBadRequest, "peer "+err.Error())
		return
	}
	if body.RegionID <= 0 || body.Port <= 0 || body.Port > 65535 {
		writeError(w, http.StatusBadRequest, "region_id and port must be positive, port at most 65535")
		return
	}
	local, err := a.link.Dial(peer, tailcfg.DERPRegionID(body.RegionID), uint16(body.Port))
	if err != nil {
		writeError(w, http.StatusConflict, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"local": local})
}

func (a *API) deleteDials(w http.ResponseWriter, r *http.Request) {
	peer, err := parsePublicKey(r.URL.Query().Get("peer"))
	if err != nil {
		writeError(w, http.StatusBadRequest, "peer "+err.Error())
		return
	}
	a.link.CloseDials(peer)
	w.WriteHeader(http.StatusNoContent)
}

func (a *API) postShutdown(w http.ResponseWriter, _ *http.Request) {
	w.WriteHeader(http.StatusAccepted)
	a.once.Do(func() { close(a.shutdown) })
}

func decode(w http.ResponseWriter, r *http.Request, target any) bool {
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil || decoder.More() {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeError(w, http.StatusRequestEntityTooLarge, "request body too large")
		} else {
			writeError(w, http.StatusBadRequest, "body is not the expected JSON object")
		}
		return false
	}
	return true
}

func writeJSON(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(value)
}

func writeError(w http.ResponseWriter, code int, message string) {
	writeJSON(w, code, map[string]string{"error": message})
}
