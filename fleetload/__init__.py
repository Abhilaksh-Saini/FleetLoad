"""FleetLoad: distributed load testing as a Python package."""
__version__ = "0.1.0"

from .api import Test
from .coordinator import Result, arun, run
from .launchers import docker, host, local, ssh

__all__ = ["Result", "Test", "arun", "docker", "host", "local", "run", "ssh"]
