"""NetworkManager (nmcli) backend for importing, configuring, and toggling OpenVPN connections."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import ssl
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


class NmCliError(RuntimeError):
    """Raised when an nmcli command fails."""


@dataclass
class SystemVpnConnection:
    uuid: str
    name: str
    active: bool = False


def _run_nmcli(args: List[str], timeout: int = 25) -> str:
    try:
        proc = subprocess.run(
            ["nmcli", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise NmCliError("nmcli tool was not found on this system.") from exc
    except subprocess.TimeoutExpired as exc:
        raise NmCliError("nmcli command timed out.") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise NmCliError(err or f"nmcli failed with exit code {proc.returncode}")
    return proc.stdout


def list_vpn_connections() -> Dict[str, SystemVpnConnection]:
    """Return all NetworkManager VPN connections keyed by UUID, with active status."""
    all_out = _run_nmcli(["-t", "-f", "UUID,TYPE,NAME", "connection", "show"])
    active_out = _run_nmcli(
        ["-t", "-f", "UUID,TYPE", "connection", "show", "--active"]
    )

    active_uuids = set()
    for line in active_out.splitlines():
        parts = line.split(":", 1)
        if len(parts) == 2 and parts[1] == "vpn":
            active_uuids.add(parts[0])

    result: Dict[str, SystemVpnConnection] = {}
    for line in all_out.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        conn_uuid, conn_type, raw_name = parts
        if conn_type != "vpn":
            continue
        name = raw_name.replace("\\:", ":")
        result[conn_uuid] = SystemVpnConnection(
            uuid=conn_uuid,
            name=name,
            active=(conn_uuid in active_uuids),
        )
    return result


def import_ovpn_file(
    file_path: Path,
    group_name: str,
    username: str,
    password: str,
) -> Tuple[str, str]:
    """Import a .ovpn file into NetworkManager, rename it with group prefix, and apply credentials.

    Returns (final_name, nm_uuid).
    """
    out = _run_nmcli(["connection", "import", "type", "openvpn", "file", str(file_path)])
    match = UUID_RE.search(out)
    if not match:
        raise NmCliError(f"Could not find UUID in import output: {out}")

    nm_uuid = match.group(0)
    prefix = group_name.strip()
    final_name = f"{prefix} - {file_path.stem}" if prefix else file_path.stem

    try:
        _run_nmcli(["connection", "modify", nm_uuid, "connection.id", final_name])
        apply_credentials(nm_uuid, username, password)
    except Exception:
        # Roll back partial import if modifying fails
        try:
            _run_nmcli(["connection", "delete", "uuid", nm_uuid])
        except NmCliError:
            pass
        raise

    return final_name, nm_uuid


def parse_openconnect_link(raw_link: str) -> Tuple[str, str]:
    """Normalize an OpenConnect link into (gateway, display_label)."""
    cleaned = raw_link.strip()
    if not cleaned:
        raise NmCliError("OpenConnect link cannot be empty.")

    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if not parsed.netloc:
            raise NmCliError(f"Invalid OpenConnect link: {raw_link}")
        path = parsed.path.rstrip("/")
        gateway = f"{parsed.netloc}{path}" if path else parsed.netloc
        label = parsed.netloc
        return gateway, label

    gateway = cleaned.rstrip("/")
    label = gateway.split("/", 1)[0]
    return gateway, label


def import_openconnect_link(
    raw_link: str,
    group_name: str,
    username: str,
    password: str,
) -> Tuple[str, str, str]:
    """Create a NetworkManager OpenConnect VPN connection from a server link.

    Returns (final_name, nm_uuid, gateway).
    """
    gateway, label = parse_openconnect_link(raw_link)
    prefix = group_name.strip()
    final_name = f"{prefix} - {label}" if prefix else label

    out = _run_nmcli(
        [
            "connection",
            "add",
            "type",
            "vpn",
            "vpn-type",
            "openconnect",
            "con-name",
            final_name,
            "--",
            "vpn.data",
            f"gateway={gateway},protocol=anyconnect",
        ]
    )
    match = UUID_RE.search(out)
    if not match:
        raise NmCliError(f"Could not find UUID in add output: {out}")

    nm_uuid = match.group(0)
    try:
        apply_credentials(nm_uuid, username, password, vpn_type="openconnect")
    except Exception:
        try:
            _run_nmcli(["connection", "delete", "uuid", nm_uuid])
        except NmCliError:
            pass
        raise

    return final_name, nm_uuid, gateway


def _http_get_text(
    url: str,
    username: str,
    password: str,
    timeout: int = 12,
) -> str:
    req = urllib.request.Request(url, method="GET")
    if username.strip() or password:
        token = base64.b64encode(
            f"{username.strip()}:{password}".encode("utf-8")
        ).decode("ascii")
        req.add_header("Authorization", f"Basic {token}")
    req.add_header("User-Agent", "OpenVPNConnect/3.0")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read().decode("utf-8", errors="replace")
        raise


def _looks_like_ovpn(content: str) -> bool:
    low = content.lower()
    return ("remote " in low or "client" in low) and (
        "<ca>" in low or "dev " in low or "proto " in low
    )


def compute_ovpn_fingerprint(file_path: Path) -> str:
    """Compute a SHA-256 fingerprint from an .ovpn file's servers and certificates."""
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    remotes: List[str] = []
    protos: List[str] = []
    cert_refs: List[str] = []
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        low = line.lower()
        if low.startswith("remote "):
            remotes.append(low)
        elif low.startswith("proto "):
            protos.append(low)
        elif low.startswith(("ca ", "cert ", "key ", "tls-auth ", "tls-crypt ")):
            cert_refs.append(line)

    blocks: List[str] = []
    for tag in ("ca", "cert", "key", "tls-auth", "tls-crypt"):
        m = re.search(
            rf"<{tag}>\s*(.*?)\s*</{tag}>",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if m:
            normalized_block = "\n".join(
                ln.strip() for ln in m.group(1).splitlines() if ln.strip()
            )
            blocks.append(f"<{tag}>\n{normalized_block}\n</{tag}>")

    parts = sorted(remotes) + sorted(protos) + sorted(cert_refs) + blocks
    if not parts:
        # Fallback to normalized full text if no standard directives matched
        parts = [" ".join(text.split())]

    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return f"ovpn:{digest}"


def compute_openconnect_fingerprint(gateway: str) -> str:
    """Compute a SHA-256 fingerprint from a normalized OpenConnect gateway."""
    digest = hashlib.sha256(gateway.strip().lower().encode("utf-8")).hexdigest()
    return f"oc:{digest}"


def fetch_ovpn_from_link(
    raw_link: str,
    username: str,
    password: str,
    cache_dir: Path,
) -> Tuple[str, str, Path]:
    """Fetch an .ovpn profile from an OpenVPN Access Server or direct .ovpn URL.

    Returns (display_label, normalized_gateway, cached_ovpn_path).
    """
    gateway, label = parse_openconnect_link(raw_link)
    cleaned = raw_link.strip()

    candidates: List[str] = []
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        candidates.append(cleaned)
        base = cleaned.rstrip("/")
        candidates.extend(
            [
                f"{base}/rest/GetUserlogin",
                f"{base}/rest/GetAutologin",
            ]
        )
    else:
        host_only = gateway.split("/", 1)[0]
        candidates.extend(
            [
                f"https://{gateway}/rest/GetUserlogin",
                f"https://{host_only}:943/rest/GetUserlogin",
                f"https://{gateway}/rest/GetAutologin",
                f"https://{host_only}:943/rest/GetAutologin",
                f"https://{gateway}",
            ]
        )

    last_err = ""
    ovpn_text = ""
    for url in candidates:
        try:
            body = _http_get_text(url, username, password)
            if _looks_like_ovpn(body):
                ovpn_text = body
                break
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)

    if not ovpn_text:
        raise NmCliError(
            f"Could not fetch .ovpn profile from '{raw_link}'"
            + (f" ({last_err})" if last_err else "")
        )

    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "server"
    dest_path = cache_dir / f"{safe_label}.ovpn"
    dest_path.write_text(ovpn_text, encoding="utf-8")
    os.chmod(dest_path, 0o600)
    return label, gateway, dest_path


def import_openvpn_link(
    raw_link: str,
    group_name: str,
    username: str,
    password: str,
    cache_dir: Path,
) -> Tuple[str, str, str, str]:
    """Fetch .ovpn from server link and import it into NetworkManager.

    Returns (final_name, nm_uuid, gateway, cached_ovpn_path).
    """
    _label, gateway, ovpn_path = fetch_ovpn_from_link(
        raw_link, username, password, cache_dir
    )
    final_name, nm_uuid = import_ovpn_file(ovpn_path, group_name, username, password)
    return final_name, nm_uuid, gateway, str(ovpn_path)


def apply_credentials(
    nm_uuid: str,
    username: str,
    password: str,
    vpn_type: str = "openvpn",
) -> None:
    """Update username and password for an existing NetworkManager VPN connection."""
    args = ["connection", "modify", nm_uuid]
    user = username.strip()

    if vpn_type == "openconnect":
        args.extend(["+vpn.data", "save_passwords=yes"])
        if user:
            args.extend(["+vpn.data", f"username={user}"])
        if password:
            args.extend(["+vpn.data", "password-flags=0"])

        secrets: List[str] = []
        if user:
            secrets.append(f"form:main:username={user}")
        if password:
            secrets.append(f"form:main:password={password}")
            secrets.append(f"password={password}")
        if secrets:
            args.extend(["vpn.secrets", ",".join(secrets)])
    else:
        if user:
            args.extend(["+vpn.data", f"username={user}"])
        if password:
            args.extend(
                ["+vpn.data", "password-flags=0", "vpn.secrets", f"password={password}"]
            )

    if len(args) > 3:
        _run_nmcli(args)


def rename_connection(nm_uuid: str, new_name: str) -> None:
    _run_nmcli(["connection", "modify", nm_uuid, "connection.id", new_name])


def connect_vpn(nm_uuid: str) -> None:
    _run_nmcli(["connection", "up", "uuid", nm_uuid], timeout=35)


def clear_openconnect_cookie(nm_uuid: str) -> None:
    """Remove any stale session cookie from an OpenConnect connection's vpn.secrets."""
    out = _run_nmcli(["-s", "-t", "-f", "vpn.secrets", "connection", "show", "uuid", nm_uuid]).strip()
    raw = out.split(":", 1)[1] if ":" in out else ""
    if not raw or "cookie =" not in raw:
        return
    items = [
        p.strip()
        for p in raw.split(", ")
        if "=" in p and not p.strip().startswith("cookie =")
    ]
    if items:
        new_secrets = ",".join(p.replace(" = ", "=", 1) for p in items)
        _run_nmcli(["connection", "modify", nm_uuid, "vpn.secrets", new_secrets])
    else:
        _run_nmcli(["connection", "modify", nm_uuid, "vpn.secrets", ""])


def connect_openconnect_vpn(
    nm_uuid: str,
    gateway: str,
    username: str,
    password: str,
) -> None:
    """Authenticate with OpenConnect to obtain a session cookie/gwcert, then activate via nmcli."""
    gw = gateway.strip()
    if not gw:
        data_out = _run_nmcli(["-g", "vpn.data", "connection", "show", "uuid", nm_uuid])
        m_gw = re.search(r"gateway\s*=\s*([^,\s]+)", data_out)
        if m_gw:
            gw = m_gw.group(1)
    if not gw:
        raise NmCliError("OpenConnect gateway is missing for this connection.")

    base_cmd = [
        "openconnect",
        "--non-inter",
        "--protocol=anyconnect",
        f"--user={username.strip()}",
        "--passwd-on-stdin",
        "--authenticate",
    ]
    pw_input = f"{password}\n"

    try:
        p1 = subprocess.run(
            [*base_cmd, gw],
            input=pw_input,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except FileNotFoundError as exc:
        raise NmCliError("openconnect binary was not found on this system.") from exc
    except subprocess.TimeoutExpired as exc:
        raise NmCliError("OpenConnect authentication timed out.") from exc

    combined = (p1.stderr or "") + "\n" + (p1.stdout or "")
    if p1.returncode != 0:
        m_pin = re.search(r"--servercert\s+(\S+)", combined)
        if not m_pin:
            err = (p1.stderr or p1.stdout or "").strip()
            raise NmCliError(err or "OpenConnect authentication failed.")
        pin = m_pin.group(1)
        try:
            p1 = subprocess.run(
                [*base_cmd, f"--servercert={pin}", gw],
                input=pw_input,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise NmCliError("OpenConnect authentication timed out.") from exc
        if p1.returncode != 0:
            err = (p1.stderr or p1.stdout or "").strip()
            raise NmCliError(err or "OpenConnect authentication failed.")

    kv: Dict[str, str] = {}
    for line in p1.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip().strip("'")

    cookie = kv.get("COOKIE", "")
    gwcert = kv.get("FINGERPRINT", "")
    resolve = kv.get("RESOLVE", "")
    if not cookie:
        raise NmCliError("OpenConnect did not return a session cookie.")

    mod_args = [
        "connection",
        "modify",
        nm_uuid,
        "+vpn.data",
        "cookie-flags=0",
        "+vpn.data",
        "gateway-flags=0",
        "+vpn.data",
        "gwcert-flags=0",
        "+vpn.data",
        "resolve-flags=0",
        "+vpn.secrets",
        f"cookie={cookie}",
        "+vpn.secrets",
        f"gateway={gw}",
    ]
    if gwcert:
        mod_args.extend(["+vpn.secrets", f"gwcert={gwcert}"])
    if resolve:
        mod_args.extend(["+vpn.secrets", f"resolve={resolve}"])
    _run_nmcli(mod_args)
    _run_nmcli(["connection", "up", "uuid", nm_uuid], timeout=35)


def disconnect_vpn(nm_uuid: str) -> None:
    _run_nmcli(["connection", "down", "uuid", nm_uuid], timeout=20)


def delete_vpn(nm_uuid: str) -> None:
    _run_nmcli(["connection", "delete", "uuid", nm_uuid], timeout=15)
