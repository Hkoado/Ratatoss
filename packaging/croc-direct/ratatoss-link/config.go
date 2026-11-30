package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"strconv"
	"strings"

	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
)

// Config is the single JSON line the Node writes to the sidecar's stdin. It
// carries private keys, so it never goes on the command line or into logs.
type Config struct {
	ListenKey key.NodePrivate
	DialKey   key.NodePrivate
	RegionID  tailcfg.DERPRegionID
	APIToken  string
}

type wireConfig struct {
	ListenKey string `json:"listen_key"`
	DialKey   string `json:"dial_key"`
	RegionID  int    `json:"region_id"`
	APIToken  string `json:"api_token"`
}

var (
	privateKeyPattern = regexp.MustCompile(`^privkey:[0-9a-f]{64}$`)
	publicKeyPattern  = regexp.MustCompile(`^nodekey:[0-9a-f]{64}$`)
	apiTokenPattern   = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

func parseConfig(line []byte) (Config, error) {
	decoder := json.NewDecoder(bytes.NewReader(line))
	decoder.DisallowUnknownFields()
	var wire wireConfig
	if err := decoder.Decode(&wire); err != nil {
		return Config{}, errors.New("config is not the expected JSON object")
	}
	if decoder.More() {
		return Config{}, errors.New("config has trailing data")
	}
	listen, err := parsePrivateKey(wire.ListenKey)
	if err != nil {
		return Config{}, fmt.Errorf("listen_key: %w", err)
	}
	dial, err := parsePrivateKey(wire.DialKey)
	if err != nil {
		return Config{}, fmt.Errorf("dial_key: %w", err)
	}
	if listen.Public() == dial.Public() {
		return Config{}, errors.New("listen_key and dial_key must differ")
	}
	if wire.RegionID <= 0 {
		return Config{}, errors.New("region_id must be a positive DERP region")
	}
	if !apiTokenPattern.MatchString(wire.APIToken) {
		return Config{}, errors.New("api_token must be 64 lowercase hex digits")
	}
	return Config{ListenKey: listen, DialKey: dial, RegionID: tailcfg.DERPRegionID(wire.RegionID),
		APIToken: wire.APIToken}, nil
}

// parsePrivateKey accepts only the canonical text form identity.py writes.
func parsePrivateKey(text string) (key.NodePrivate, error) {
	var private key.NodePrivate
	if !privateKeyPattern.MatchString(text) {
		return private, errors.New("must be privkey: followed by 64 lowercase hex digits")
	}
	if err := private.UnmarshalText([]byte(text)); err != nil {
		return private, errors.New("is not a node private key")
	}
	if private.IsZero() {
		return private, errors.New("is zero")
	}
	return private, nil
}

func parsePublicKey(text string) (key.NodePublic, error) {
	var public key.NodePublic
	if !publicKeyPattern.MatchString(text) {
		return public, errors.New("must be nodekey: followed by 64 lowercase hex digits")
	}
	if err := public.UnmarshalText([]byte(text)); err != nil || public.IsZero() {
		return public, errors.New("is not a node public key")
	}
	return public, nil
}

// parseServices maps tunnel ports to loopback targets. Targets must be
// loopback so a peer can never use the sidecar to reach another host.
func parseServices(raw map[string]string) (map[uint16]netip.AddrPort, error) {
	services := make(map[uint16]netip.AddrPort, len(raw))
	for portText, targetText := range raw {
		port, err := strconv.ParseUint(portText, 10, 16)
		if err != nil || port == 0 || strings.TrimLeft(portText, "0") != portText {
			return nil, fmt.Errorf("tunnel port %q is not 1-65535", portText)
		}
		target, err := netip.ParseAddrPort(targetText)
		if err != nil || !target.Addr().IsLoopback() || target.Port() == 0 {
			return nil, fmt.Errorf("target for tunnel port %d must be a loopback address with a port", port)
		}
		services[uint16(port)] = target
	}
	return services, nil
}
