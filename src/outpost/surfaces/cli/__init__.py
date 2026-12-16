"""Command-line entry point."""

from argparse import ArgumentParser
from importlib.metadata import version


def main() -> None:
    parser = ArgumentParser(prog="outpost")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('outpost')}"
    )
    parser.parse_args()
    parser.print_help()
