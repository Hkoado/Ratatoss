"""Run the Node or controller, or work with manifests on the command line."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from .manifest import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_PIECE_SIZE,
    Manifest,
    build_manifest,
    verify_batch,
    verify_file,
)
from .settings import LOOPBACK, NodeSettings, controller_database, node_data_dir

NODE_CONFIG_NAME = "node.toml"


def node_config_path(settings: NodeSettings, override: Path | None = None) -> Path | None:
    """Pick --config, then RATATOSS_NODE_CONFIG, then node.toml in the data directory."""
    if override is not None:
        return override
    configured = os.environ.get("RATATOSS_NODE_CONFIG")
    if configured:
        return Path(configured)
    default = settings.data_dir / NODE_CONFIG_NAME
    return default if default.is_file() else None


def pairing_manager(settings: NodeSettings, identity, *, bundled_croc: Path | None = None,
                    bundled_link: Path | None = None):
    """Direct pairing (ADR 0004 §3) needs Croc and the ratatoss-link sidecar.

    Windows and macOS paired installers ship both binaries with the app.
    Elsewhere RATATOSS_CROC_EXECUTABLE and RATATOSS_LINK_EXECUTABLE point at lab
    builds, optionally pinned with RATATOSS_CROC_SHA256 and RATATOSS_LINK_SHA256.
    Without both binaries the UI reports pairing as unavailable.
    """
    from .pairing import DEFAULT_RELAY, CrocCardChannel, LinkHost, PairingError, PairingManager

    croc = os.environ.get("RATATOSS_CROC_EXECUTABLE") or bundled_croc
    link = os.environ.get("RATATOSS_LINK_EXECUTABLE") or bundled_link
    if croc is None or link is None or not Path(croc).is_file() or not Path(link).is_file():
        return None
    channel = CrocCardChannel(Path(croc), os.environ.get("RATATOSS_PAIRING_RELAY") or DEFAULT_RELAY,
                              work_root=settings.data_dir / "pairing-work",
                              expected_sha256=os.environ.get("RATATOSS_CROC_SHA256") or None)
    try:
        channel.verify()
    except PairingError:
        return None
    host = LinkHost(Path(link), settings.data_dir, identity,
                    expected_sha256=os.environ.get("RATATOSS_LINK_SHA256") or None)
    manager = PairingManager(settings.data_dir, channel, host)
    # Paired devices reach this Node's listener from startup; queued unpair notices go out.
    manager.start()
    return manager


def prepare_node(settings: NodeSettings, port: int, config: Path | None = None, *,
                 bundled_croc: Path | None = None, bundled_direct_croc: Path | None = None,
                 bundled_link: Path | None = None):
    from .app import create_app
    from .database import NODE_DATABASE_NAME, initialize_database
    from .identity import load_or_create_identity

    # An unreadable identity stops startup instead of minting a replacement.
    identity = load_or_create_identity(settings.data_dir)
    initialize_database(settings.data_dir / NODE_DATABASE_NAME, "node")
    pairing = pairing_manager(settings, identity, bundled_croc=bundled_croc, bundled_link=bundled_link)
    config = node_config_path(settings, config)
    if direct_croc := os.environ.get("RATATOSS_CROC_DIRECT_EXECUTABLE"):
        bundled_direct_croc = Path(direct_croc)
    if config is None:
        if pairing is None:
            return create_app(port, identity=identity)
        from .paired_node import from_installation

        agent = from_installation(settings.data_dir, pairing, bundled_direct_croc)
        return create_app(port, agent, identity=identity, pairing=pairing)

    from .agent import NodeAgent
    from .controller_client import ControllerClient
    from .node_config import NodeConfig
    from .store import NodeStore

    node_config = NodeConfig.load(config, bundled_croc=bundled_croc,
                                  bundled_direct_croc=bundled_direct_croc)
    store = NodeStore(settings.data_dir)
    agent = NodeAgent(
        store, ControllerClient(node_config.controller_url, ca_file=node_config.ca_file),
        adapters=node_config.croc_adapters(settings.data_dir / "croc-work"),
        budgets=node_config.budgets(), relay_links=node_config.relay_links(),
        rx_slots=node_config.rx_slots, tx_slots=node_config.tx_slots,
        download_dir=node_config.download_dir, max_source_bytes=node_config.max_source_bytes,
        display_name=node_config.display_name,
    )
    return create_app(port, agent, identity, pairing=pairing)


def main(argv: list[str] | None = None, *, bundled_croc: Path | None = None,
         bundled_direct_croc: Path | None = None, bundled_link: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ratatoss")
    commands = parser.add_subparsers(dest="command")
    serve = commands.add_parser("serve", help="Run the loopback UI")
    serve.add_argument("--port", type=int)
    serve.add_argument("--data-dir", type=Path)
    serve.add_argument("--config", type=Path, help="Node controller and transport settings in TOML")
    init = commands.add_parser("init", help="Initialize a local SQLite database")
    roles = init.add_subparsers(dest="role", required=True)
    node = roles.add_parser("node", help="Initialize the Node database")
    node.add_argument("--data-dir", type=Path)
    controller = roles.add_parser("controller", help="Initialize the controller database")
    controller.add_argument("--db", type=Path)
    control = commands.add_parser("controller", help="Run and administer the controller")
    operations = control.add_subparsers(dest="controller_command", required=True)
    controller_serve = operations.add_parser("serve", help="Serve the controller API over HTTPS")
    controller_serve.add_argument("--db", type=Path)
    controller_serve.add_argument("--config", type=Path, required=True, help="Controller topology and budgets in TOML")
    controller_serve.add_argument("--pair-key-file", type=Path, required=True,
                                  help="Private file with 64 lowercase hex digits")
    controller_serve.add_argument("--host", default=LOOPBACK)
    controller_serve.add_argument("--port", type=int, default=9443)
    controller_serve.add_argument("--ssl-certfile", type=Path, required=True)
    controller_serve.add_argument("--ssl-keyfile", type=Path, required=True)
    issue = operations.add_parser("issue-enrollment", help="Print a one-time enrollment code")
    issue.add_argument("--db", type=Path)
    create = commands.add_parser("manifest", help="Create a manifest")
    create.add_argument("file", type=Path)
    create.add_argument("-o", "--output", type=Path, help="Write to a new file instead of stdout")
    create.add_argument("--piece-size", type=int, default=DEFAULT_PIECE_SIZE, help="Bytes")
    create.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Bytes")
    verify = commands.add_parser("verify", help="Verify a file or staged batch")
    verify.add_argument("file", type=Path)
    verify.add_argument("manifest", type=Path)
    verify.add_argument("--batch", type=int, help="Zero-based batch index")
    args = parser.parse_args(argv)

    try:
        if args.command == "controller":
            from .controller.service import run

            return run(args)

        if args.command == "init":
            from .database import NODE_DATABASE_NAME, initialize_database

            path = (node_data_dir(args.data_dir) / NODE_DATABASE_NAME if args.role == "node"
                    else controller_database(args.db))
            initialize_database(path, args.role)
            print(f"Initialized {args.role} database")
            return 0

        if args.command in (None, "serve"):
            settings = NodeSettings.load(getattr(args, "port", None), getattr(args, "data_dir", None))
            config = getattr(args, "config", None)
            import uvicorn

            app = prepare_node(settings, settings.port, config, bundled_croc=bundled_croc,
                               bundled_direct_croc=bundled_direct_croc, bundled_link=bundled_link)
            uvicorn.run(app, host=LOOPBACK, port=settings.port, proxy_headers=False)
            return 0

        if args.command == "manifest":
            manifest = build_manifest(args.file, piece_size=args.piece_size, batch_size=args.batch_size)
            output = (manifest.to_json() + "\n").encode("utf-8")
            if args.output is None:
                sys.stdout.buffer.write(output)
            else:
                with args.output.open("xb") as destination:
                    destination.write(output)
            return 0
        manifest = Manifest.from_json(args.manifest.read_text(encoding="utf-8-sig"))
        verified = (verify_file(args.file, manifest) if args.batch is None
                    else verify_batch(args.file, manifest, args.batch))
        print("Verified" if verified else "Verification failed")
        return 0 if verified else 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"ratatoss: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
