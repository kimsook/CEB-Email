"""PyInstaller entry point; --worker deliberately never loads the desktop UI."""
from ceb_emailer.__main__ import main

if __name__ == '__main__':
    raise SystemExit(main())
