# VPN Group Manager

A GTK 3 desktop application for Linux (NetworkManager) to organize OpenVPN and OpenConnect VPN configurations into credentialed groups.

## Features

- **Three group types:**
  - **OpenVPN (.ovpn files):** Bulk-import `.ovpn` files from a folder.
  - **OpenVPN (Server Links):** Fetch `.ovpn` profiles from OpenVPN Access Server links.
  - **OpenConnect (Server Links):** Bulk-add AnyConnect / OpenConnect server links.
- **Per-group credentials:** Username and password are stored per group and synced to NetworkManager connections.
- **Duplicate detection:** Detects duplicates using server and certificate SHA-256 fingerprints.
- **System menu control:** Add/remove configs to/from NetworkManager without deleting them from your groups, bookmark favorites, and connect/disconnect directly from the app.

## Run

```bash
python3 main.py
```

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

---

*Built with AI assistance.*
