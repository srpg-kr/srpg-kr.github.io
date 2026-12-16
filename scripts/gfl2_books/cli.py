from __future__ import annotations

import argparse
from pathlib import Path

from .config import load_config
from .pipeline import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract GFL2 Books and build the local story viewer data."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parents[1] / "books_pipeline.example.toml",
    )
    parser.add_argument(
        "--force-extract",
        action="store_true",
        help="Ignore a matching cached AssetStudio extraction.",
    )
    args = parser.parse_args(argv)
    run(load_config(args.config), force_extract=args.force_extract)
    return 0
