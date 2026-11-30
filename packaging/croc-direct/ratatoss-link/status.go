package main

import (
	"net/netip"
	"slices"
	"strconv"
	"time"

	"tailscale.com/ipn/ipnstate"
	"tailscale.com/types/key"
	"tailscale.com/wgengine/magicsock"
)

// PeerPath reports how WireGuard currently reaches one peer. It carries the
// address family only: peer IP addresses stay out of the Node's logs.
type PeerPath struct {
	Key           string `json:"key"`
	Path          string `json:"path"`             // direct, derp or idle
	Family        string `json:"family,omitempty"` // ipv4 or ipv6 when direct
	RxBytes       int64  `json:"rx_bytes"`
	TxBytes       int64  `json:"tx_bytes"`
	LastHandshake string `json:"last_handshake,omitempty"`
}

type DialStatus struct {
	Peer     string            `json:"peer"`
	RegionID int               `json:"region_id"`
	Forwards map[string]string `json:"forwards"` // tunnel port -> loopback address
	Path     *PeerPath         `json:"path,omitempty"`
}

type Status struct {
	Version        string            `json:"version"`
	ListenPublic   string            `json:"listen_public"`
	DialPublic     string            `json:"dial_public"`
	RegionID       int               `json:"region_id"`
	DERPRegions    []int             `json:"derp_regions"`
	Allowed        []string          `json:"allowed"`
	Services       map[string]string `json:"services"`
	ListenerPeers  []PeerPath        `json:"listener_peers"`
	Dials          []DialStatus      `json:"dials"`
	DERPDataBytes  int64             `json:"derp_data_bytes"`
	BlockedPackets int64             `json:"blocked_packets"`
}

// classify reads a peer's magicsock state. CurAddr is set only while a direct
// UDP path carries the traffic; otherwise packets go through the DERP Relay.
func classify(peer *ipnstate.PeerStatus) PeerPath {
	result := PeerPath{Key: peer.PublicKey.String(), Path: "idle", RxBytes: peer.RxBytes, TxBytes: peer.TxBytes}
	if !peer.LastHandshake.IsZero() {
		result.LastHandshake = peer.LastHandshake.UTC().Format(time.RFC3339)
	}
	if peer.CurAddr != "" {
		result.Path = "direct"
		if addr, err := netip.ParseAddrPort(peer.CurAddr); err == nil {
			if addr.Addr().Unmap().Is4() {
				result.Family = "ipv4"
			} else {
				result.Family = "ipv6"
			}
		}
	} else if peer.Relay != "" && !peer.LastHandshake.IsZero() {
		result.Path = "derp"
	}
	return result
}

func peerPaths(status *ipnstate.Status, only map[key.NodePublic]bool) []PeerPath {
	paths := []PeerPath{}
	if status == nil {
		return paths
	}
	for k, peer := range status.Peer {
		if only != nil && !only[k] {
			continue
		}
		paths = append(paths, classify(peer))
	}
	slices.SortFunc(paths, func(a, b PeerPath) int {
		if a.Key < b.Key {
			return -1
		}
		if a.Key > b.Key {
			return 1
		}
		return 0
	})
	return paths
}

func (l *Link) Status() Status {
	l.mu.Lock()
	allowed := make(map[key.NodePublic]bool, len(l.allowed))
	allowedText := make([]string, 0, len(l.allowed))
	for k := range l.allowed {
		allowed[k] = true
		allowedText = append(allowedText, k.String())
	}
	services := make(map[string]string, len(l.services))
	for port, target := range l.services {
		services[strconv.Itoa(int(port))] = target.String()
	}
	sessions := make([]*dialSession, 0, len(l.dials))
	for _, session := range l.dials {
		sessions = append(sessions, session)
	}
	l.mu.Unlock()
	slices.Sort(allowedText)

	counters := magicsock.RatatossCounters()
	result := Status{
		Version: Version, ListenPublic: l.listenPublic.String(), DialPublic: l.dialPublic.String(),
		RegionID: int(l.regionID), DERPRegions: l.server.RatatossDERPRegionIDs(),
		Allowed: allowedText, Services: services,
		ListenerPeers: peerPaths(l.server.RatatossStatus(), allowed), Dials: []DialStatus{},
		DERPDataBytes: counters.DERPDataBytes, BlockedPackets: counters.BlockedPackets,
	}
	for _, session := range sessions {
		result.Dials = append(result.Dials, session.status())
	}
	slices.SortFunc(result.Dials, func(a, b DialStatus) int {
		if a.Peer != b.Peer {
			if a.Peer < b.Peer {
				return -1
			}
			return 1
		}
		return a.RegionID - b.RegionID
	})
	return result
}

func (s *dialSession) status() DialStatus {
	s.mu.Lock()
	forwards := make(map[string]string, len(s.ports))
	for port, listener := range s.ports {
		forwards[strconv.Itoa(int(port))] = listener.Addr().String()
	}
	client := s.client
	s.mu.Unlock()
	result := DialStatus{Peer: s.key.peer.String(), RegionID: int(s.key.region), Forwards: forwards}
	if paths := peerPaths(client.RatatossStatus(), map[key.NodePublic]bool{s.key.peer: true}); len(paths) == 1 {
		result.Path = &paths[0]
	}
	return result
}
