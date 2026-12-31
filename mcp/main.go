// Command agent-rca-mcp serves the read-only Viewer API as MCP tools.
//
// Stdout carries only the MCP protocol. Diagnostics go to stderr and never
// contain configuration values, request URLs or upstream response bodies.
package main

import (
	"context"
	"fmt"
	"os"
	"os/signal"
	"syscall"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const maxRequestBytes = 1 << 20

func main() {
	os.Exit(run())
}

func run() int {
	transport := os.Getenv("MCP_TRANSPORT")
	if transport != "" && transport != "stdio" && transport != "http" {
		fmt.Fprintln(os.Stderr, "agent-rca-mcp: MCP_TRANSPORT must be stdio or http")
		return 2
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	var config remoteConfig
	var server *mcp.Server
	var err error
	if transport == "http" {
		config, err = loadRemoteConfig(os.Getenv, os.Getenv("VIEWER_BEARER_TOKEN"))
		if err != nil {
			fmt.Fprintln(os.Stderr, "agent-rca-mcp: configuration error:", err)
			return 2
		}
	}
	if config.servers == nil {
		client, err := newViewerClient(os.Getenv("VIEWER_API_ORIGIN"), os.Getenv("VIEWER_BEARER_TOKEN"))
		if err != nil {
			fmt.Fprintln(os.Stderr, "agent-rca-mcp: configuration error:", err)
			return 2
		}
		server, err = newServer(client)
		if err != nil {
			fmt.Fprintln(os.Stderr, "agent-rca-mcp: tool registration failed")
			return 1
		}
	}
	if transport == "http" {
		if serveRemote(ctx, config, server) != nil {
			fmt.Fprintln(os.Stderr, "agent-rca-mcp: HTTP server ended with an error")
			return 1
		}
		return 0
	}

	err = server.Run(ctx, &mcp.StdioTransport{MaxLineLength: maxRequestBytes})
	if err != nil && ctx.Err() == nil {
		// The SDK error may quote client input, so it is not logged.
		fmt.Fprintln(os.Stderr, "agent-rca-mcp: stdio session ended with an error")
		return 1
	}
	return 0
}
