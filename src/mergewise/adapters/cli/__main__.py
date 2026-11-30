"""The `mergewise` command."""
import argparse
import sys

from mergewise import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mergewise", description="Automatic, learning code review.")
    parser.add_argument("--version", action="version", version=f"mergewise {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    stub = sub.add_parser("dev-stub", help="serve the API examples from openapi.yaml, for client development")
    stub.add_argument("--port", type=int, default=8766)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "dev-stub":
        from mergewise.adapters.http_api.stub import serve_stub

        serve_stub(port=args.port)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
