"""Provide the command-line interface."""

import argparse
from importlib.metadata import version

from pydantic import ValidationError

from arr2wetrakr.config import Settings


def main() -> int:
    """Parse arguments and run the selected command."""
    parser = argparse.ArgumentParser(description="Sync Sonarr and Radarr to WeTrakr.")
    parser.add_argument("--version", action="version", version=version("arr2wetrakr"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("check-config", help="Validate configuration without connecting.")
    args = parser.parse_args()
    if args.command == "check-config":
        try:
            Settings()
        except ValidationError as exc:
            parser.exit(1, f"Invalid configuration:\n{exc}\n")
        print("Configuration is valid.")
    return 0
