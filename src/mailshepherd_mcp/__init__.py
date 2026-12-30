"""mailshepherd-mcp: MCP server for Apple Mail on macOS."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("mailshepherd-mcp")
except PackageNotFoundError:  # pragma: no cover - running from a bare checkout
    __version__ = "0.0.0+unknown"


def main(argv: list[str] | None = None) -> None:
    """Console-script entry point: ``mailshepherd-mcp [--version]``.

    Without arguments it serves MCP over stdio. Configuration is read from
    the environment (see ``--help``).
    """
    import argparse
    import logging

    parser = argparse.ArgumentParser(
        prog="mailshepherd-mcp",
        description="MCP server for Apple Mail on macOS (stdio transport).",
        epilog=(
            "Environment: MAILSHEPHERD_MCP_ROLE=reader|organizer|admin "
            "(default reader), MAILSHEPHERD_MCP_PERMISSIONS=read,move,restore,"
            "dispose (overrides the role), MAILSHEPHERD_MCP_SNAPSHOT_DB, "
            "MAILSHEPHERD_MCP_ROOT. Requires Full Disk Access for the launching "
            "app."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.parse_args(argv)

    # stdout is the MCP channel; logs must go to stderr only.
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )

    from .server import run

    run()


__all__ = ["main", "__version__"]
