"""Toon het vaste formulierargument voor precies de ingebouwde workersoftware."""

import os
import sys

from shc_api.connector_transition import LOCAL_PROPOSAL

from .runtime import blijf_zichtbaar

if __name__ == "__main__":
    print("shc_allinone.start_" + LOCAL_PROPOSAL.rsplit(":", 1)[1], flush=True)
    # Als eerste start in TrueNAS: blijf draaien, anders kan het formulier dit log niet tonen.
    if os.getpid() == 1:
        print("Neem de regel hierboven over als laatste argument (zie CUSTOM_APP.md). Deze container start de app"
              " niet en blijft draaien tot je hem stopt.", file=sys.stderr, flush=True)
    blijf_zichtbaar(0, None)
