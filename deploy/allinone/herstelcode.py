"""Wachtwoord vergeten: eenmalige herstelcode voor de enige beheerder, vanuit de Shell van de Custom App.

Gebruik in TrueNAS (Apps › my_house › Shell): ``python -IB -m shc_allinone.herstelcode``. De code verschijnt alleen
in die terminal, niet in het containerlog.
"""

import os

from .runtime import drop_privileges
from .supervisor import service_env


def main() -> None:
    env = service_env()
    drop_privileges()  # als gebruiker 568, net als de API: de database kent alleen die gebruiker
    os.execve("/opt/venv/bin/shc-api", ["shc-api", "herstelcode"], env)  # noqa: S606 - vast pad in de image


if __name__ == "__main__":
    main()
