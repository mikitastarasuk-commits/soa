"""Service configuration from environment variables (12-factor)."""

import os
import socket
from dataclasses import dataclass, field
from typing import Self


def _container_ip() -> str:
    """Container IP on the docker network; this is what gets registered in Consul."""
    return socket.gethostbyname(socket.gethostname())


@dataclass(frozen=True, slots=True)
class Settings:
    service_name: str
    service_port: int = 8000
    instance_id: str = field(default_factory=socket.gethostname)
    advertise_address: str = field(default_factory=_container_ip)
    consul_url: str = "http://consul:8500"
    rabbitmq_url: str = "amqp://guest:guest@rabbitmq:5672/"
    database_url: str | None = None

    @classmethod
    def from_env(cls) -> Self:
        env = os.environ
        return cls(
            service_name=env["SERVICE_NAME"],
            service_port=int(env.get("SERVICE_PORT", "8000")),
            instance_id=env.get("INSTANCE_ID") or socket.gethostname(),
            advertise_address=env.get("ADVERTISE_ADDRESS") or _container_ip(),
            consul_url=env.get("CONSUL_URL", "http://consul:8500"),
            rabbitmq_url=env.get("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/"),
            database_url=env.get("DATABASE_URL"),
        )

    @property
    def consul_service_id(self) -> str:
        return f"{self.service_name}-{self.instance_id}"
