#!/usr/bin/env python3
"""Launch the desktop app, or use the CLI when arguments are supplied."""

import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        from stoat_exporter.cli import main as cli_main

        return cli_main(argv)

    from stoat_exporter.gui import launch_gui

    return launch_gui()


if __name__ == "__main__":
    sys.exit(main())
