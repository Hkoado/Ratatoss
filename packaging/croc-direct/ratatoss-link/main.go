// Command ratatoss-link is the Ratatoss control-channel sidecar (ADR 0004 §2).
//
// It holds the Node's two Tailcat node keys, runs a Tailcat listener pinned to
// one DERP region that admits only the dial keys the Node allows, and forwards
// TCP between loopback and the WireGuard tunnel in both directions. The Node
// talks to it over a loopback HTTP API guarded by a per-launch bearer token.
// File data never uses this channel; control traffic may relay over DERP.
//
// The build copies this directory to cmd/ratatoss-link in the patched Croc
// tree so it can import Croc's vendored Tailcat package.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/schollz/croc/v11/internal/tailcat"
)

// Version is the sidecar's own version; the build checks it against build.py.
const Version = "1.0.0-ratatoss.1"

const regionPickTimeout = 30 * time.Second

func main() {
	os.Exit(run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
}

func run(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) == 1 && (args[0] == "--version" || args[0] == "version") {
		fmt.Fprintf(stdout, "ratatoss-link version %s\n", Version)
		return 0
	}
	if len(args) == 0 {
		fmt.Fprintln(stderr, "usage: ratatoss-link --version | pick-region | serve  (serve reads its JSON config on stdin)")
		return 2
	}
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	flags.SetOutput(stderr)
	cachePath := flags.String("derp-map-cache", "", "file that caches the DERP map between runs")
	verbose := flags.Bool("verbose", false, "write Tailcat debug logs to stderr (may include addresses)")
	if err := flags.Parse(args[1:]); err != nil || flags.NArg() != 0 {
		return 2
	}
	var cache tailcat.DERPMapCache
	if *cachePath != "" {
		cache = &fileDERPMapCache{path: *cachePath}
	}
	switch args[0] {
	case "pick-region":
		return pickRegion(cache, stdout, stderr)
	case "serve":
		return serve(stdin, stdout, stderr, cache, *verbose)
	default:
		fmt.Fprintf(stderr, "ratatoss-link: unknown command %q\n", args[0])
		return 2
	}
}

// pickRegion measures latency to every region of the Tailcat DERP map once and
// prints the nearest one. The Node stores the result as derp_home_region.
func pickRegion(cache tailcat.DERPMapCache, stdout, stderr io.Writer) int {
	ctx, cancel := context.WithTimeout(context.Background(), regionPickTimeout)
	defer cancel()
	options := []any{}
	if cache != nil {
		options = append(options, cache)
	}
	derpMap, err := tailcat.FetchDERPMap(ctx, options...)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: fetch DERP map: %v\n", err)
		return 1
	}
	regionID, err := tailcat.PickBestRegion(ctx, derpMap)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: pick DERP region: %v\n", err)
		return 1
	}
	result := map[string]any{"region_id": int(regionID), "region_code": ""}
	if region := derpMap.Regions[regionID]; region != nil {
		result["region_code"] = region.RegionCode
	}
	return writeJSONLine(stdout, stderr, result)
}

func serve(stdin io.Reader, stdout, stderr io.Writer, cache tailcat.DERPMapCache, verbose bool) int {
	reader := bufio.NewReader(stdin)
	line, err := reader.ReadBytes('\n')
	if err != nil && !(errors.Is(err, io.EOF) && len(line) > 0) {
		fmt.Fprintln(stderr, "ratatoss-link: serve expects one JSON config line on stdin")
		return 2
	}
	config, err := parseConfig(line)
	clear(line)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: %v\n", err)
		return 2
	}
	logf := func(string, ...any) {}
	if verbose {
		logf = func(format string, args ...any) { fmt.Fprintf(stderr, format+"\n", args...) }
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	link, err := startLink(ctx, config, cache, logf)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: %v\n", err)
		return 1
	}
	defer link.Close()
	api, err := startAPI(link, config.APIToken)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: %v\n", err)
		return 1
	}
	defer api.Close()

	ready := map[string]any{
		"api":           api.Addr(),
		"listen_public": link.listenPublic.String(),
		"dial_public":   link.dialPublic.String(),
		"region_id":     int(link.regionID),
		"version":       Version,
	}
	if code := writeJSONLine(stdout, stderr, ready); code != 0 {
		return code
	}

	// The Node keeps stdin open for the sidecar's lifetime. EOF means the Node
	// exited, so the sidecar must not outlive it and keep admitting peers.
	parentGone := make(chan struct{})
	go func() {
		_, _ = io.Copy(io.Discard, reader)
		close(parentGone)
	}()
	select {
	case <-ctx.Done():
	case <-parentGone:
	case <-api.shutdown:
	}
	return 0
}

func writeJSONLine(stdout, stderr io.Writer, value any) int {
	encoded, err := json.Marshal(value)
	if err != nil {
		fmt.Fprintf(stderr, "ratatoss-link: %v\n", err)
		return 1
	}
	if _, err := fmt.Fprintf(stdout, "%s\n", encoded); err != nil {
		return 1
	}
	return 0
}
