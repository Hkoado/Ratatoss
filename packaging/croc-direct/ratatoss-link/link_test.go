package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"runtime"
	"runtime/pprof"
	"strings"
	"testing"
	"time"

	"github.com/schollz/croc/v11/internal/tailcat"
	"tailscale.com/derp/derpserver"
	"tailscale.com/envknob"
	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
	"tailscale.com/types/logger"
)

const testRegion = 1

func loopbackDERP(t *testing.T) (tailcat.DERPMapCache, *derpserver.Server) {
	t.Helper()
	envknob.SetenvForTest(t, "TS_DISABLE_PORTMAPPER", "true")
	envknob.SetenvForTest(t, "TS_DEBUG_NEVER_DIRECT_UDP", "true")
	relay := derpserver.New(key.NewNode(), logger.Discard)
	t.Cleanup(func() { _ = relay.Close() })
	http := httptest.NewUnstartedServer(derpserver.Handler(relay))
	http.Config.ErrorLog = log.New(io.Discard, "", 0)
	http.StartTLS()
	t.Cleanup(http.Close)
	addr := http.Listener.Addr().(*net.TCPAddr)
	data, err := json.Marshal(tailcfg.DERPMap{Regions: map[tailcfg.DERPRegionID]*tailcfg.DERPRegion{
		testRegion: {RegionID: testRegion, RegionCode: "test", Nodes: []*tailcfg.DERPNode{{
			Name: "test", RegionID: testRegion, HostName: addr.IP.String(), IPv4: addr.IP.String(), IPv6: "none",
			DERPPort: addr.Port, STUNPort: -1, InsecureForTests: true,
		}}},
	}})
	if err != nil {
		t.Fatal("encode loopback relay map")
	}
	cache := &fileDERPMapCache{path: filepath.Join(t.TempDir(), "derpmap.json")}
	if err := cache.Put(tailcat.DefaultDERPMapURL, data, ""); err != nil {
		t.Fatal("cache loopback relay map")
	}
	return cache, relay
}

func startTestLink(t *testing.T, config Config, cache tailcat.DERPMapCache) *Link {
	t.Helper()
	link, err := startLink(t.Context(), config, cache, logger.Discard)
	if err != nil {
		t.Fatal("start loopback link")
	}
	t.Cleanup(link.Close)
	return link
}

func TestOfflineDialReleasesNetstacks(t *testing.T) {
	cache, _ := loopbackDERP(t)
	baseline := sampleLinkResources(t, "before start")
	link := startTestLink(t, Config{ListenKey: key.NewNode(), DialKey: key.NewNode(), RegionID: testRegion}, cache)
	peer := key.NewNode().Public() // No listener ever registers this key.
	if _, err := link.Dial(peer, testRegion, 80); err != nil {
		t.Fatal("open forward")
	}
	session := link.dials[sessionKey{peer: peer, region: testRegion}]
	for range 8 {
		conn, err := session.dialTunnel(80, 150*time.Millisecond)
		if conn != nil {
			_ = conn.Close()
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatal("expected an offline dial timeout")
		}
		for range 100 {
			_ = link.Status()
		}
	}
	active := sampleLinkResources(t, "after eight failed dials")
	link.CloseDials(peer)
	listenerOnly := sampleLinkResources(t, "after CloseDials")
	link.Close()
	closed := sampleLinkResources(t, "after Close")
	if active != baseline+2 || listenerOnly != baseline+1 || closed != baseline {
		t.Errorf("live netstacks before start / after dials / after CloseDials / after Close = %d / %d / %d / %d; want %d / %d / %d / %d",
			baseline, active, listenerOnly, closed, baseline, baseline+2, baseline+1, baseline)
	}
}

func sampleLinkResources(t *testing.T, stage string) int {
	t.Helper()
	runtime.GC()
	runtime.GC()
	var stats runtime.MemStats
	runtime.ReadMemStats(&stats)
	var stacks bytes.Buffer
	if err := pprof.Lookup("goroutine").WriteTo(&stacks, 2); err != nil {
		t.Fatal("write goroutine profile")
	}
	// Each live netstack has one host-injection worker, even without traffic.
	netstacks := bytes.Count(stacks.Bytes(), []byte("tailscale.com/wgengine/netstack.(*Impl).injectToHost("))
	t.Logf("%s: %d live netstacks, %d goroutines, %d live heap bytes", stage, netstacks, runtime.NumGoroutine(), stats.HeapAlloc)
	return netstacks
}

func TestForwardReconnectsAfterRestartAndClosesOnRevocation(t *testing.T) {
	cache, relay := loopbackDERP(t)
	local := startTestLink(t, Config{ListenKey: key.NewNode(), DialKey: key.NewNode(), RegionID: testRegion}, cache)
	peerConfig := Config{ListenKey: key.NewNode(), DialKey: key.NewNode(), RegionID: testRegion}
	peerKey := peerConfig.ListenKey.Public()
	const tunnelPort = 80

	service, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal("listen for echo")
	}
	t.Cleanup(func() { _ = service.Close() })
	go func() {
		for {
			conn, err := service.AcceptTCP()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}()
		}
	}()
	waitForRelay := func(connected bool) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		for relay.IsClientConnectedForTest(peerKey) != connected {
			if time.Now().After(deadline) {
				t.Fatalf("loopback relay did not reach connected=%v", connected)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	startPeer := func() *Link {
		peer := startTestLink(t, peerConfig, cache)
		peer.SetServices(map[uint16]netip.AddrPort{tunnelPort: service.Addr().(*net.TCPAddr).AddrPort()})
		if err := peer.SetAllowed([]key.NodePublic{local.dialPublic}); err != nil {
			t.Fatal("allow dialing peer")
		}
		waitForRelay(true)
		return peer
	}
	peer := startPeer()
	forward, err := local.Dial(peerKey, testRegion, tunnelPort)
	if err != nil {
		t.Fatal("open loopback forward")
	}
	exchange := func() net.Conn {
		t.Helper()
		conn, err := net.DialTimeout("tcp", forward, time.Second)
		if err != nil {
			t.Fatal("connect to loopback forward")
		}
		t.Cleanup(func() { _ = conn.Close() })
		_ = conn.SetDeadline(time.Now().Add(reachedDialTimeout + tunnelDialTimeout + time.Second))
		if _, err := conn.Write([]byte("ping")); err != nil {
			t.Fatal("write through forward")
		}
		var reply [4]byte
		if _, err := io.ReadFull(conn, reply[:]); errors.Is(err, os.ErrDeadlineExceeded) {
			t.Fatal("timed out waiting for echo through forward")
		} else if err != nil || string(reply[:]) != "ping" {
			t.Fatal("echo did not return through forward")
		}
		return conn
	}
	assertCut := func(conn net.Conn) {
		t.Helper()
		_ = conn.SetReadDeadline(time.Now().Add(3 * time.Second))
		var data [1]byte
		n, err := conn.Read(data[:])
		if n != 0 || err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
			t.Fatal("forwarded connection stayed open")
		}
		_ = conn.Close()
	}
	first := exchange()
	session := local.dials[sessionKey{peer: peerKey, region: testRegion}]
	session.mu.Lock()
	oldClient := session.client
	session.mu.Unlock()
	peer.Close()
	_ = first.Close()
	waitForRelay(false)
	peer = startPeer()
	held := exchange()
	session.mu.Lock()
	replaced := session.client != oldClient
	session.mu.Unlock()
	if !replaced {
		t.Fatal("restarted peer did not get a fresh client")
	}
	// A port the peer does not serve must not cost the connections on other ports.
	session.mu.Lock()
	freshClient := session.client
	session.mu.Unlock()
	for range 3 {
		if conn, err := session.dialTunnel(tunnelPort+1, 10*time.Second); err == nil {
			_ = conn.Close()
			t.Fatal("unserved port accepted a connection")
		} else if !strings.Contains(err.Error(), portRefused) {
			t.Fatal("unserved port was not refused")
		}
	}
	session.mu.Lock()
	kept := session.client == freshClient
	session.mu.Unlock()
	if !kept {
		t.Fatal("a refused port replaced a working client")
	}
	_ = held.SetDeadline(time.Now().Add(10 * time.Second))
	var echoed [4]byte
	if _, err := held.Write([]byte("ping")); err != nil {
		t.Fatal("open connection was cut by a refused port")
	}
	if _, err := io.ReadFull(held, echoed[:]); err != nil || string(echoed[:]) != "ping" {
		t.Fatal("open connection stopped echoing after a refused port")
	}
	if err := peer.SetAllowed(nil); err != nil {
		t.Fatal("revoke dialing peer")
	}
	assertCut(held)
	// The lingering WireGuard peer can still complete TCP setup. The
	// listener must close the stream before forwarding any application data.
	if conn, err := session.dialTunnel(tunnelPort, 250*time.Millisecond); err == nil {
		t.Cleanup(func() { _ = conn.Close() })
		_ = conn.SetWriteDeadline(time.Now().Add(time.Second))
		_, _ = conn.Write([]byte("ping"))
		assertCut(conn)
	}
	local.CloseDials(peerKey)
	if conn, err := net.DialTimeout("tcp", forward, time.Second); err == nil {
		_ = conn.Close()
		t.Fatal("forward still accepts connections after CloseDials")
	}
}

func TestProxyHalfClose(t *testing.T) {
	for _, name := range []string{"reply", "slow reply", "stall"} {
		t.Run(name, func(t *testing.T) {
			client, inbound := tcpPair(t)
			server, outbound := tcpPair(t)
			window := 250 * time.Millisecond
			switch name {
			case "reply":
				window = 10 * time.Second
			case "slow reply":
				window = 2 * time.Second
			}
			done := make(chan struct{})
			go func() {
				defer close(done)
				proxy(inbound, outbound, window)
			}()
			if err := client.CloseWrite(); err != nil {
				t.Fatal("half-close client")
			}
			var data [1]byte
			if _, err := server.Read(data[:]); err != io.EOF {
				t.Fatal("FIN did not reach server")
			}
			if name == "slow reply" {
				// Longer than the idle window in total, but never silent for it.
				for range 6 {
					time.Sleep(window / 4)
					if _, err := server.Write([]byte("y")); err != nil {
						t.Fatal("slow reply was cut while it made progress")
					}
					_ = client.SetReadDeadline(time.Now().Add(5 * time.Second))
					if _, err := io.ReadFull(client, data[:]); err != nil || data[0] != 'y' {
						t.Fatal("client did not receive the slow reply")
					}
				}
				_ = server.CloseWrite()
			}
			if name == "reply" {
				if _, err := server.Write([]byte("x")); err != nil {
					t.Fatal("write reply after FIN")
				}
				if _, err := io.ReadFull(client, data[:]); err != nil || data[0] != 'x' {
					t.Fatal("client did not receive reply after FIN")
				}
				_ = server.CloseWrite()
			}
			select {
			case <-done:
			case <-time.After(2 * time.Second):
				t.Fatal("half-closed proxy did not exit")
			}
		})
	}
}

func tcpPair(t *testing.T) (*net.TCPConn, *net.TCPConn) {
	t.Helper()
	listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal("listen on loopback")
	}
	defer listener.Close()
	client, err := net.DialTCP("tcp4", nil, listener.Addr().(*net.TCPAddr))
	if err != nil {
		t.Fatal("dial loopback")
	}
	t.Cleanup(func() { _ = client.Close() })
	server, err := listener.AcceptTCP()
	if err != nil {
		t.Fatal("accept loopback connection")
	}
	t.Cleanup(func() { _ = server.Close() })
	for _, conn := range []*net.TCPConn{client, server} {
		_ = conn.SetDeadline(time.Now().Add(20 * time.Second))
	}
	return client, server
}
