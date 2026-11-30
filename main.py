"""Start the source checkout without installing it into the shared environment."""

import sys
from pathlib import Path


def main() -> int:
    source_root = Path(__file__).resolve().parent / "src"
    sys.path.insert(0, str(source_root))

    from cad_library.app import main as start_app

    return start_app()


if __name__ == "__main__":
    raise SystemExit(main())
