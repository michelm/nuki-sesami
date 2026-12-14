from __future__ import annotations

import sys


def main() -> None:
    try:
        from nuki_sesami.web.server import main as server_main  # noqa: PLC0415
    except ModuleNotFoundError as err:
        if err.name == "aiohttp":
            sys.stderr.write('nuki-sesami-web requires the optional "web" extra: pip install "nuki-sesami[web]"\n')
            sys.exit(1)
        raise
    server_main()


__all__ = ["main"]
