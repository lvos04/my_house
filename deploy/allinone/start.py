"""Vast startpunt voor het TrueNAS-formulier: dezelfde naam in elke versie vanaf 0.3.3.

Images tot en met 0.3.2 missen deze module en starten er dus niet mee. Een nieuwere image weigert een oudere
build op opslag die al met nieuwere software draaide (supervisor.bewaak_versie)."""

from . import supervisor

if __name__ == "__main__":
    raise SystemExit(supervisor.start(versiebewaking=True))
