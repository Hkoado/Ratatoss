// Ratatoss ratatoss-link additions to Croc's vendored Tailcat package. The
// build copies this file to internal/tailcat only after the pinned Croc
// binaries are built, so it never changes their digests.

package tailcat

import (
	"slices"

	"tailscale.com/ipn/ipnstate"
)

// ratatossClose complements locoBackend.Close, which shuts down the engine
// and monitor but leaves the registered netstack and its workers running.
func (lb *locoBackend) ratatossClose() {
	_ = lb.Close()
	_ = lb.ns.Close()
	_ = lb.sys.Dialer.Get().Close()
	lb.sys.Bus.Get().Close()
}

// RatatossClose releases the listener's Tailcat backend, including its netstack.
func (s *Server) RatatossClose() {
	if s.lb != nil {
		s.lb.ratatossClose()
	}
}

// RatatossClose releases the client's backend after the caller has stopped dials.
func (c *Client) RatatossClose() {
	c.startMu.Lock()
	defer c.startMu.Unlock()
	if c.lb != nil {
		c.lb.ratatossClose()
	}
}

// ratatossStatus is locoBackend.Status with per-peer entries: upstream leaves
// StatusBuilder.WantPeers unset, so its Status lists no peers.
func ratatossStatus(lb *locoBackend) *ipnstate.Status {
	sb := ipnstate.StatusBuilder{WantPeers: true}
	lb.sys.MagicSock.Get().UpdateStatus(&sb)
	lb.sys.Engine.Get().UpdateStatus(&sb)
	return sb.Status()
}

// RatatossStatus returns the listener's WireGuard and magicsock status with
// one entry per peer, or nil before Start.
func (s *Server) RatatossStatus() *ipnstate.Status {
	if s.lb == nil {
		return nil
	}
	return ratatossStatus(s.lb)
}

// RatatossStatus returns the client's status with its peer entry, or nil
// before first use.
func (c *Client) RatatossStatus() *ipnstate.Status {
	c.startMu.Lock()
	defer c.startMu.Unlock()
	if c.lb == nil {
		return nil
	}
	return ratatossStatus(c.lb)
}

// RatatossDERPRegionIDs lists the regions in the listener's DERP map, sorted.
// The map is fixed at Start.
func (s *Server) RatatossDERPRegionIDs() []int {
	if s.lb == nil || s.lb.dm == nil {
		return nil
	}
	ids := make([]int, 0, len(s.lb.dm.Regions))
	for id := range s.lb.dm.Regions {
		ids = append(ids, int(id))
	}
	slices.Sort(ids)
	return ids
}
