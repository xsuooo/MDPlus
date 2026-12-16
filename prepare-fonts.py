"""Run during setup; produce Qt-compatible fonts from the existing repository."""

from pathlib import Path
from mdplus_native.fonts import prepare_fonts


if __name__ == "__main__":
    repository = Path(__file__).resolve().parent
    for output in prepare_fonts(repository, repository / ".build/fonts"):
        print(output)
