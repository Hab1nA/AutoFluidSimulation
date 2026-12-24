"""Allow `python -m autofluid` to run the CLI."""

from autofluid.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
