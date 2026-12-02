"""Persistent storage for VPN groups and their configurations."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

CONFIG_DIR = Path.home() / ".config" / "vpn-group-manager"
GROUPS_FILE = CONFIG_DIR / "groups.json"


@dataclass
class VpnConfigEntry:
    """Represents a single imported VPN connection inside a group."""

    name: str
    nm_uuid: str
    source_file: str = ""
    gateway: str = ""
    fingerprint: str = ""
    bookmarked: bool = False


@dataclass
class VpnGroup:
    """Represents a group of VPN configs sharing username and password."""

    id: str
    name: str
    username: str
    password: str
    group_type: str = "openvpn"  # "openvpn" or "openconnect"
    configs: List[VpnConfigEntry] = field(default_factory=list)

    @classmethod
    def create(
        cls,
        name: str,
        username: str,
        password: str,
        group_type: str = "openvpn",
    ) -> "VpnGroup":
        return cls(
            id=str(uuid.uuid4()),
            name=name.strip(),
            username=username.strip(),
            password=password,
            group_type=group_type,
            configs=[],
        )


class GroupStore:
    """Loads and saves VPN groups to disk with restricted permissions."""

    def __init__(self, path: Path = GROUPS_FILE) -> None:
        self.path = path
        self.groups: List[VpnGroup] = []
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.groups = []
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.groups = []
            return

        loaded: List[VpnGroup] = []
        for g in raw.get("groups", []):
            configs = [
                VpnConfigEntry(
                    name=c["name"],
                    nm_uuid=c["nm_uuid"],
                    source_file=c.get("source_file", ""),
                    gateway=c.get("gateway", ""),
                    fingerprint=c.get("fingerprint", ""),
                    bookmarked=bool(c.get("bookmarked", False)),
                )
                for c in g.get("configs", [])
                if "name" in c and "nm_uuid" in c
            ]
            loaded.append(
                VpnGroup(
                    id=g["id"],
                    name=g["name"],
                    username=g.get("username", ""),
                    password=g.get("password", ""),
                    group_type=g.get("group_type", "openvpn"),
                    configs=configs,
                )
            )
        self.groups = loaded

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"groups": [asdict(g) for g in self.groups]}
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(self.path)

    def get_group(self, group_id: str) -> Optional[VpnGroup]:
        for g in self.groups:
            if g.id == group_id:
                return g
        return None

    def add_group(
        self,
        name: str,
        username: str,
        password: str,
        group_type: str = "openvpn",
    ) -> VpnGroup:
        group = VpnGroup.create(name, username, password, group_type=group_type)
        self.groups.append(group)
        self.save()
        return group

    def delete_group(self, group_id: str) -> Optional[VpnGroup]:
        for i, g in enumerate(self.groups):
            if g.id == group_id:
                removed = self.groups.pop(i)
                self.save()
                return removed
        return None
