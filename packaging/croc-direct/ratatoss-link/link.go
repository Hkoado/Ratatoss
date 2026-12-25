package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/schollz/croc/v11/internal/tailcat"
	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
	"tailscale.com/types/logger"
)

const (
	serverStartTimeout  = 30 * time.Second
	tunnelDialTimeout   = 30 * time.Second
	reachedDialTimeout  = 10 * time.Second
	loopbackDialTimeout = 10 * time.Second
	proxyHalfCloseIdle  = 2 * time.Minute
)

// portRefused is the text of gVisor's ErrConnectionRefused.
const portRefused = "connection was refused"

// Link owns the Tailcat listener and the dial sessions of one Node.
type Link struct {
	ctx    context.Context
	cancel context.CancelFunc
	cache  tailcat.DERPMapCache
	logf   logger.Logf

	listenPublic key.NodePublic
	dialPublic   key.NodePublic
	dialKey      key.NodePrivate
	regionID     tailcfg.DERPRegionID
	server       *tailcat.Server

	mu            sync.Mutex
	allowed       map[key.NodePublic]netip.Addr
	allowedByAddr map[netip.Addr]key.NodePublic
	services      map[uint16]netip.AddrPort
	inbound       map[key.NodePublic]map[net.Conn]struct{}
	dials         map[sessionKey]*dialSession
	closed        bool
}

type sessionKey struct {
	peer   key.NodePublic
	region tailcfg.DERPRegionID
}

// dialSession is one Tailcat client toward a peer's listener plus the loopback
// listeners that forward into it, one per tunnel port.
type dialSession struct {
	link   *Link
	key    sessionKey
	mu     sync.Mutex
	client *dialClient
	// reached is true once the current client opened a tunnel connection.
	reached bool
	ports   map[uint16]net.Listener
	conns   map[net.Conn]struct{}
	closed  bool
}

// dialClient cancels and joins in-flight dials before destroying the network
// stack. A dial that lost a race with close must not lazily start a new stack.
type dialClient struct {
	*tailcat.Client
	ctx    context.Context
	cancel context.CancelFunc
	mu     sync.RWMutex
}

func (c *dialClient) dial(port uint16, timeout time.Duration) (net.Conn, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if err := c.ctx.Err(); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(c.ctx, timeout)
	defer cancel()
	return c.DialTCPPort(ctx, port)
}

func (c *dialClient) close() {
	c.cancel()
	c.mu.Lock()
	defer c.mu.Unlock()
	c.RatatossClose()
}

func startLink(parent context.Context, config Config, cache tailcat.DERPMapCache, logf logger.Logf) (*Link, error) {
	ctx, cancel := context.WithCancel(parent)
	l := &Link{
		ctx: ctx, cancel: cancel, cache: cache, logf: logf,
		listenPublic: config.ListenKey.Public(), dialPublic: config.DialKey.Public(),
		dialKey: config.DialKey, regionID: config.RegionID,
		allowed: map[key.NodePublic]netip.Addr{}, allowedByAddr: map[netip.Addr]key.NodePublic{},
		services: map[uint16]netip.AddrPort{}, inbound: map[key.NodePublic]map[net.Conn]struct{}{},
		dials: map[sessionKey]*dialSession{},
	}
	// An empty allowlist admits every client, so a discarded sentinel key keeps
	// the listener closed until the Node allows a paired key (as Croc's SSH host does).
	l.server = &tailcat.Server{
		Key:            config.ListenKey,
		RegionID:       config.RegionID,
		DERPMapCache:   cache,
		AllowedClients: []key.NodePublic{key.NewNode().Public()},
		OnTCP:          l.onTCP,
		Logf:           logf,
	}
	startCtx, stop := context.WithTimeout(ctx, serverStartTimeout)
	defer stop()
	if err := l.server.StartContext(startCtx); err != nil {
		l.server.RatatossClose()
		cancel()
		return nil, fmt.Errorf("start Tailcat listener in DERP region %d: %w", config.RegionID, err)
	}
	if err := l.checkPinnedRegion(); err != nil {
		l.server.RatatossClose()
		cancel()
		return nil, err
	}
	return l, nil
}

// checkPinnedRegion confirms the listener's DERP map holds only the pinned
// region and its token embeds exactly one region for the listen key, so peers
// always find it at the stored rendezvous. The token drops region IDs when
// encoded, so the ID is checked on the DERP map.
func (l *Link) checkPinnedRegion() error {
	regions := l.server.RatatossDERPRegionIDs()
	if !slices.Equal(regions, []int{int(l.regionID)}) {
		return fmt.Errorf("listener DERP map has regions %v, want only %d", regions, l.regionID)
	}
	info, err := tailcat.ParseConnBlob(l.server.ConnBlob())
	if err != nil {
		return fmt.Errorf("parse listener token: %w", err)
	}
	if info.ServerPublic.NodePublic != l.listenPublic || len(info.Region) != 1 {
		return errors.New("listener token does not match the listen key and one pinned region")
	}
	return nil
}

// SetAllowed replaces the dial keys admitted by the listener. A removed key
// loses its open forwarded connections at once, and onTCP refuses any later
// connection from it even while its WireGuard peer lingers in Tailcat.
func (l *Link) SetAllowed(keys []key.NodePublic) error {
	next := make(map[key.NodePublic]bool, len(keys))
	for _, k := range keys {
		if k == l.listenPublic || k == l.dialPublic {
			return errors.New("cannot allow this Node's own keys")
		}
		next[k] = true
	}
	var cut []net.Conn
	l.mu.Lock()
	if l.closed {
		l.mu.Unlock()
		return errors.New("link is closed")
	}
	for k, addr := range l.allowed {
		if next[k] {
			continue
		}
		l.server.RemoveAllowedClient(k)
		delete(l.allowed, k)
		delete(l.allowedByAddr, addr)
		for conn := range l.inbound[k] {
			cut = append(cut, conn)
		}
		delete(l.inbound, k)
	}
	for k := range next {
		if _, ok := l.allowed[k]; ok {
			continue
		}
		addr := tailcat.AddrForNodeKey(k)
		l.allowed[k] = addr
		l.allowedByAddr[addr] = k
		l.server.AddAllowedClient(k)
	}
	l.mu.Unlock()
	for _, conn := range cut {
		_ = conn.Close()
	}
	return nil
}

// SetServices replaces the tunnel ports the listener forwards to loopback.
func (l *Link) SetServices(services map[uint16]netip.AddrPort) {
	l.mu.Lock()
	l.services = services
	l.mu.Unlock()
}

func (l *Link) onTCP(port uint16) func(net.Conn) {
	l.mu.Lock()
	_, ok := l.services[port]
	l.mu.Unlock()
	if !ok {
		return nil // Tailcat answers with RST
	}
	return func(conn net.Conn) { l.serveInbound(conn, port) }
}

func (l *Link) serveInbound(conn net.Conn, port uint16) {
	remote, err := netip.ParseAddrPort(conn.RemoteAddr().String())
	l.mu.Lock()
	peer, allowed := l.allowedByAddr[remote.Addr()]
	target, served := l.services[port]
	if err != nil || !allowed || !served || l.closed {
		l.mu.Unlock()
		_ = conn.Close()
		return
	}
	if l.inbound[peer] == nil {
		l.inbound[peer] = map[net.Conn]struct{}{}
	}
	l.inbound[peer][conn] = struct{}{}
	l.mu.Unlock()
	defer func() {
		l.mu.Lock()
		delete(l.inbound[peer], conn)
		l.mu.Unlock()
		_ = conn.Close()
	}()
	upstream, err := net.DialTimeout("tcp", target.String(), loopbackDialTimeout)
	if err != nil {
		return
	}
	proxy(conn, upstream, proxyHalfCloseIdle)
}

// Dial returns a loopback address that forwards each accepted connection to
// port on the peer's listener, reusing one Tailcat client per peer and region.
func (l *Link) Dial(peer key.NodePublic, region tailcfg.DERPRegionID, port uint16) (string, error) {
	if peer == l.listenPublic {
		return "", errors.New("cannot dial this Node's own listener")
	}
	l.mu.Lock()
	if l.closed {
		l.mu.Unlock()
		return "", errors.New("link is closed")
	}
	k := sessionKey{peer: peer, region: region}
	session := l.dials[k]
	if session == nil {
		session = &dialSession{link: l, key: k, ports: map[uint16]net.Listener{}, conns: map[net.Conn]struct{}{}}
		session.client = l.newClient(k)
		l.dials[k] = session
	}
	l.mu.Unlock()
	return session.forward(port)
}

// CloseDials closes every session toward peer, in any region.
func (l *Link) CloseDials(peer key.NodePublic) {
	var sessions []*dialSession
	l.mu.Lock()
	for k, session := range l.dials {
		if k.peer == peer {
			sessions = append(sessions, session)
			delete(l.dials, k)
		}
	}
	l.mu.Unlock()
	for _, session := range sessions {
		session.close()
	}
}

func (l *Link) newClient(k sessionKey) *dialClient {
	info := tailcat.ConnInfo{ServerPublic: tailcat.NodePublic{NodePublic: k.peer}, RegionID: k.region}
	ctx, cancel := context.WithCancel(l.ctx)
	return &dialClient{
		Client: &tailcat.Client{Server: info.ConnBlob(), Key: l.dialKey, Logf: l.logf, DERPMapCache: l.cache},
		ctx:    ctx,
		cancel: cancel,
	}
}

func (l *Link) Close() {
	l.mu.Lock()
	if l.closed {
		l.mu.Unlock()
		return
	}
	l.closed = true
	sessions := make([]*dialSession, 0, len(l.dials))
	for _, session := range l.dials {
		sessions = append(sessions, session)
	}
	l.dials = map[sessionKey]*dialSession{}
	var inbound []net.Conn
	for _, conns := range l.inbound {
		for conn := range conns {
			inbound = append(inbound, conn)
		}
	}
	l.mu.Unlock()
	l.cancel()
	for _, session := range sessions {
		session.close()
	}
	for _, conn := range inbound {
		_ = conn.Close()
	}
	l.server.RatatossClose()
}

func (s *dialSession) forward(port uint16) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return "", errors.New("dial session is closed")
	}
	if listener, ok := s.ports[port]; ok {
		return listener.Addr().String(), nil
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return "", fmt.Errorf("open loopback forward: %w", err)
	}
	s.ports[port] = listener
	go s.accept(listener, port)
	return listener.Addr().String(), nil
}

func (s *dialSession) accept(listener net.Listener, port uint16) {
	for {
		local, err := listener.Accept()
		if err != nil {
			return
		}
		go s.handle(local, port)
	}
}

func (s *dialSession) handle(local net.Conn, port uint16) {
	if !s.track(local) {
		_ = local.Close()
		return
	}
	defer s.untrack(local)
	remote, err := s.dialTunnel(port, tunnelDialTimeout)
	if err != nil {
		_ = local.Close()
		return
	}
	if !s.track(remote) {
		_ = remote.Close()
		_ = local.Close()
		return
	}
	defer s.untrack(remote)
	proxy(local, remote, proxyHalfCloseIdle)
}

// dialTunnel dials through the current client and, once, through a fresh one.
// A Tailcat client registers with the listener only on first use, so after the
// peer restarts the old client can no longer reach it. A client that already
// reached the peer gets a shorter first try, since its tunnel needs no setup.
func (s *dialSession) dialTunnel(port uint16, timeout time.Duration) (net.Conn, error) {
	for attempt := 0; ; attempt++ {
		s.mu.Lock()
		client, closed, reached := s.client, s.closed, s.reached
		s.mu.Unlock()
		if closed {
			return nil, errors.New("dial session is closed")
		}
		attemptTimeout := timeout
		if attempt == 0 && reached {
			attemptTimeout = min(timeout, reachedDialTimeout)
		}
		conn, err := client.dial(port, attemptTimeout)
		if err == nil {
			s.mu.Lock()
			if s.client == client {
				s.reached = true
			}
			s.mu.Unlock()
			return conn, nil
		}
		// The peer answered, so the tunnel works and only this port is not served.
		// Tailcat keeps just the text of the error.
		if attempt == 1 || s.link.ctx.Err() != nil || strings.Contains(err.Error(), portRefused) {
			return nil, err
		}
		s.mu.Lock()
		if s.client == client && !s.closed && s.link.ctx.Err() == nil {
			client.close()
			s.client = s.link.newClient(s.key)
			s.reached = false
		}
		s.mu.Unlock()
	}
}

func (s *dialSession) track(conn net.Conn) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return false
	}
	s.conns[conn] = struct{}{}
	return true
}

func (s *dialSession) untrack(conn net.Conn) {
	s.mu.Lock()
	delete(s.conns, conn)
	s.mu.Unlock()
	_ = conn.Close()
}

func (s *dialSession) close() {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	listeners := make([]net.Listener, 0, len(s.ports))
	for _, listener := range s.ports {
		listeners = append(listeners, listener)
	}
	conns := make([]net.Conn, 0, len(s.conns))
	for conn := range s.conns {
		conns = append(conns, conn)
	}
	client := s.client
	s.mu.Unlock()
	for _, listener := range listeners {
		_ = listener.Close()
	}
	for _, conn := range conns {
		_ = conn.Close()
	}
	client.close()
}

type closeWriter interface{ CloseWrite() error }

// drainConn renews its deadlines on every read and write once the opposite
// direction has finished, so a slow transfer goes on and a silent one ends.
type drainConn struct {
	net.Conn
	draining *atomic.Bool
	idle     time.Duration
}

func (c drainConn) Read(p []byte) (int, error) {
	if c.draining.Load() {
		_ = c.SetReadDeadline(time.Now().Add(c.idle))
	}
	return c.Conn.Read(p)
}

func (c drainConn) Write(p []byte) (int, error) {
	if c.draining.Load() {
		_ = c.SetWriteDeadline(time.Now().Add(c.idle))
	}
	return c.Conn.Write(p)
}

// proxy passes a clean half-close through and lets the other side finish its
// response. An error, or no progress for halfCloseIdle, tears down both.
func proxy(a, b net.Conn, halfCloseIdle time.Duration) {
	var wg sync.WaitGroup
	var draining atomic.Bool
	copyHalf := func(dst, src net.Conn) {
		defer wg.Done()
		_, err := io.Copy(drainConn{dst, &draining, halfCloseIdle}, drainConn{src, &draining, halfCloseIdle})
		if err == nil {
			if writer, ok := dst.(closeWriter); ok && writer.CloseWrite() == nil {
				draining.Store(true)
				// Bound the read or write the other direction is already blocked in.
				deadline := time.Now().Add(halfCloseIdle)
				if dst.SetReadDeadline(deadline) == nil && src.SetWriteDeadline(deadline) == nil {
					return
				}
			}
		}
		_ = a.Close()
		_ = b.Close()
	}
	wg.Add(2)
	go copyHalf(a, b)
	go copyHalf(b, a)
	wg.Wait()
	_ = a.Close()
	_ = b.Close()
}
