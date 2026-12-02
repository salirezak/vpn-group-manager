"""GTK 3 user interface for VPN Group Manager."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from . import nm_backend
from .nm_backend import NmCliError, SystemVpnConnection
from .storage import CONFIG_DIR, GroupStore, VpnConfigEntry, VpnGroup

APP_CSS = b"""
.status-banner-connected {
    background-color: #e6f4ea;
    color: #137333;
    border-radius: 6px;
    padding: 8px 12px;
    border: 1px solid #ceead6;
}
.status-banner-disconnected {
    background-color: #f1f3f4;
    color: #3c4043;
    border-radius: 6px;
    padding: 8px 12px;
    border: 1px solid #dadce0;
}
.group-title {
    font-weight: bold;
    font-size: 13px;
}
.muted-label {
    opacity: 0.82;
    font-size: 11.5px;
}
.badge-connected {
    color: #137333;
    font-weight: bold;
}
.badge-disconnected {
    color: #5f6368;
}
"""


class GroupDialog(Gtk.Dialog):
    """Dialog to create or edit a VPN group."""

    def __init__(
        self,
        parent: Gtk.Window,
        title: str,
        name: str = "",
        username: str = "",
        password: str = "",
        group_type: str = "openvpn",
        allow_type_change: bool = True,
    ) -> None:
        super().__init__(title=title, transient_for=parent, flags=0)
        self.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Save",
            Gtk.ResponseType.OK,
        )
        self.set_default_size(390, -1)
        self.set_default_response(Gtk.ResponseType.OK)

        box = self.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        grid = Gtk.Grid(column_spacing=10, row_spacing=10)
        box.add(grid)

        lbl_type = Gtk.Label(label="Group Type:")
        lbl_type.set_xalign(0)
        self.combo_type = Gtk.ComboBoxText()
        self.combo_type.append("openvpn", "OpenVPN (.ovpn files)")
        self.combo_type.append("openvpn_link", "OpenVPN (Server Links)")
        self.combo_type.append("openconnect", "OpenConnect (Server Links)")
        self.combo_type.set_active_id(group_type)
        self.combo_type.set_sensitive(allow_type_change)
        self.combo_type.set_hexpand(True)

        lbl_name = Gtk.Label(label="Group Name (Prefix):")
        lbl_name.set_xalign(0)
        self.entry_name = Gtk.Entry()
        self.entry_name.set_text(name)
        self.entry_name.set_placeholder_text("e.g. IPbaz")
        self.entry_name.set_hexpand(True)

        lbl_user = Gtk.Label(label="Username:")
        lbl_user.set_xalign(0)
        self.entry_user = Gtk.Entry()
        self.entry_user.set_text(username)
        self.entry_user.set_placeholder_text("Username")
        self.entry_user.set_hexpand(True)

        lbl_pass = Gtk.Label(label="Password:")
        lbl_pass.set_xalign(0)
        pass_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.entry_pass = Gtk.Entry()
        self.entry_pass.set_text(password)
        self.entry_pass.set_visibility(False)
        self.entry_pass.set_placeholder_text("Password")
        self.entry_pass.set_hexpand(True)
        self.entry_pass.set_activates_default(True)

        self.btn_show = Gtk.ToggleButton(label="Show")
        self.btn_show.connect("toggled", self._on_toggle_password)
        pass_box.pack_start(self.entry_pass, True, True, 0)
        pass_box.pack_start(self.btn_show, False, False, 0)

        grid.attach(lbl_type, 0, 0, 1, 1)
        grid.attach(self.combo_type, 1, 0, 1, 1)
        grid.attach(lbl_name, 0, 1, 1, 1)
        grid.attach(self.entry_name, 1, 1, 1, 1)
        grid.attach(lbl_user, 0, 2, 1, 1)
        grid.attach(self.entry_user, 1, 2, 1, 1)
        grid.attach(lbl_pass, 0, 3, 1, 1)
        grid.attach(pass_box, 1, 3, 1, 1)

        self.show_all()

    def _on_toggle_password(self, button: Gtk.ToggleButton) -> None:
        self.entry_pass.set_visibility(button.get_active())

    def get_values(self) -> tuple[str, str, str, str]:
        return (
            self.entry_name.get_text().strip(),
            self.entry_user.get_text().strip(),
            self.entry_pass.get_text(),
            self.combo_type.get_active_id() or "openvpn",
        )


class VpnManagerWindow(Gtk.ApplicationWindow):
    """Main application window."""

    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app, title="VPN Group Manager")
        self.set_default_size(980, 620)
        self.set_icon_name("network-vpn")

        self.store = GroupStore()
        self.system_vpns: Dict[str, SystemVpnConnection] = {}
        self._status_loaded = False
        self.selected_group_id: Optional[str] = (
            self.store.groups[0].id if self.store.groups else None
        )
        self.bookmarked_only = False
        self._rendering_groups = False
        self._rendering_configs = False
        self._busy = False

        self._load_css()
        self._build_ui()
        self._refresh_status_async()
        GLib.timeout_add_seconds(5, self._periodic_refresh)

    def _load_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(APP_CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self) -> None:
        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title("VPN Group Manager")
        header.set_subtitle("Manage OpenVPN groups, credentials, and connections")
        self.set_titlebar(header)

        self.spinner = Gtk.Spinner()
        header.pack_end(self.spinner)

        btn_refresh = Gtk.Button(label="Refresh")
        btn_refresh.connect("clicked", lambda *_: self._refresh_status_async())
        header.pack_start(btn_refresh)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(10)
        root.set_margin_bottom(10)
        root.set_margin_start(12)
        root.set_margin_end(12)
        self.add(root)

        # Top connection banner
        self.banner_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.banner_box.get_style_context().add_class("status-banner-disconnected")
        self.lbl_banner = Gtk.Label(label="Status: Checking...")
        self.lbl_banner.set_xalign(0)
        self.lbl_banner.set_hexpand(True)
        self.btn_disconnect_active = Gtk.Button(label="Disconnect Active")
        self.btn_disconnect_active.set_sensitive(False)
        self.btn_disconnect_active.connect("clicked", self._on_disconnect_active)
        self.banner_box.pack_start(self.lbl_banner, True, True, 0)
        self.banner_box.pack_end(self.btn_disconnect_active, False, False, 0)
        root.pack_start(self.banner_box, False, False, 0)

        # Split pane: Groups (left) | Configs (right)
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(270)
        paned.set_vexpand(True)
        root.pack_start(paned, True, True, 0)

        # Left pane: Groups
        left_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        left_box.set_margin_end(6)

        grp_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        lbl_groups = Gtk.Label(label="Groups")
        lbl_groups.get_style_context().add_class("group-title")
        lbl_groups.set_xalign(0)
        lbl_groups.set_hexpand(True)
        btn_add_grp = Gtk.Button(label="+ New Group")
        btn_add_grp.connect("clicked", self._on_add_group)
        grp_header.pack_start(lbl_groups, True, True, 0)
        grp_header.pack_end(btn_add_grp, False, False, 0)
        left_box.pack_start(grp_header, False, False, 0)

        grp_scroll = Gtk.ScrolledWindow()
        grp_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        grp_scroll.set_shadow_type(Gtk.ShadowType.IN)
        self.group_listbox = Gtk.ListBox()
        self.group_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.group_listbox.connect("row-selected", self._on_group_selected)
        grp_scroll.add(self.group_listbox)
        left_box.pack_start(grp_scroll, True, True, 0)

        grp_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_edit_grp = Gtk.Button(label="Edit Group")
        self.btn_edit_grp.connect("clicked", self._on_edit_group)
        self.btn_del_grp = Gtk.Button(label="Delete Group")
        self.btn_del_grp.connect("clicked", self._on_delete_group)
        grp_actions.pack_start(self.btn_edit_grp, True, True, 0)
        grp_actions.pack_start(self.btn_del_grp, True, True, 0)
        left_box.pack_start(grp_actions, False, False, 0)

        paned.pack1(left_box, resize=False, shrink=False)

        # Right pane: Configs in selected group
        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right_box.set_margin_start(6)

        cfg_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.lbl_group_info = Gtk.Label(label="Select a group or create a new one")
        self.lbl_group_info.set_xalign(0)
        self.lbl_group_info.set_hexpand(True)
        self.lbl_group_info.get_style_context().add_class("group-title")

        self.btn_add_folder = Gtk.Button(label="Add Folder")
        self.btn_add_folder.connect("clicked", self._on_add_folder)
        self.btn_add_folder.set_no_show_all(True)

        self.btn_bulk_links = Gtk.Button(label="Bulk Add Links...")
        self.btn_bulk_links.connect("clicked", self._on_bulk_add_links_dialog)
        self.btn_bulk_links.set_no_show_all(True)

        cfg_top.pack_start(self.lbl_group_info, True, True, 0)
        cfg_top.pack_end(self.btn_add_folder, False, False, 0)
        cfg_top.pack_end(self.btn_bulk_links, False, False, 0)
        right_box.pack_start(cfg_top, False, False, 0)

        # Bookmark filter bar
        filter_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_bookmarked_only = Gtk.ToggleButton(label="★ Bookmarked Only")
        self.btn_bookmarked_only.connect("toggled", self._on_bookmarked_only_toggled)
        filter_bar.pack_start(self.btn_bookmarked_only, False, False, 0)
        right_box.pack_start(filter_bar, False, False, 0)

        self.cfg_scroll = Gtk.ScrolledWindow()
        self.cfg_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.cfg_scroll.set_shadow_type(Gtk.ShadowType.IN)
        self.config_listbox = Gtk.ListBox()
        self.config_listbox.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
        self.config_listbox.set_activate_on_single_click(False)
        self.config_listbox.connect("selected-rows-changed", self._on_config_selection_changed)
        self.cfg_scroll.add(self.config_listbox)
        right_box.pack_start(self.cfg_scroll, True, True, 0)

        cfg_bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.lbl_footer = Gtk.Label(label="Ready")
        self.lbl_footer.set_xalign(0)
        self.lbl_footer.set_hexpand(True)
        self.lbl_footer.get_style_context().add_class("muted-label")

        self.btn_add_to_sys = Gtk.Button(label="Add to System")
        self.btn_add_to_sys.connect("clicked", self._on_add_selected_to_system)
        self.btn_remove_from_sys = Gtk.Button(label="Remove from System")
        self.btn_remove_from_sys.connect("clicked", self._on_remove_selected_from_system)
        self.btn_remove_cfg = Gtk.Button(label="Delete Config")
        self.btn_remove_cfg.connect("clicked", self._on_remove_selected_config)

        cfg_bottom.pack_start(self.lbl_footer, True, True, 0)
        cfg_bottom.pack_end(self.btn_remove_cfg, False, False, 0)
        cfg_bottom.pack_end(self.btn_remove_from_sys, False, False, 0)
        cfg_bottom.pack_end(self.btn_add_to_sys, False, False, 0)
        right_box.pack_start(cfg_bottom, False, False, 0)

        paned.pack2(right_box, resize=True, shrink=False)

        self._render_groups()
        self._render_configs()
        self.show_all()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _is_config_active(self, nm_uuid: str) -> bool:
        sys_conn = self.system_vpns.get(nm_uuid)
        return bool(sys_conn and sys_conn.active)

    def _group_active_config_name(self, grp: VpnGroup) -> Optional[str]:
        for cfg in grp.configs:
            if self._is_config_active(cfg.nm_uuid):
                return cfg.name
        return None

    def _set_busy(self, busy: bool, message: Optional[str] = None) -> None:
        self._busy = busy
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        if message is not None:
            self.lbl_footer.set_text(message)

    def _run_bg(
        self,
        busy_message: str,
        worker: Callable[[], object],
        on_done: Callable[[object], None],
    ) -> None:
        self._set_busy(True, busy_message)

        def target() -> None:
            try:
                result = worker()
                GLib.idle_add(self._finish_bg, on_done, result, None)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._finish_bg, on_done, None, exc)

        threading.Thread(target=target, daemon=True).start()

    def _finish_bg(
        self,
        on_done: Callable[[object], None],
        result: object,
        err: Optional[Exception],
    ) -> bool:
        self._set_busy(False)
        if err is not None:
            self.lbl_footer.set_text(f"Error: {err}")
            self._show_error("Error", str(err))
        else:
            on_done(result)
        return False

    def _show_error(self, title: str, message: str) -> None:
        dlg = Gtk.MessageDialog(
            transient_for=self,
            flags=0,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text=title,
        )
        dlg.format_secondary_text(message)
        dlg.run()
        dlg.destroy()

    def _periodic_refresh(self) -> bool:
        if not self._busy:
            self._refresh_status_async(quiet=True)
        return True

    def _refresh_status_async(self, quiet: bool = False) -> None:
        def worker() -> Dict[str, SystemVpnConnection]:
            return nm_backend.list_vpn_connections()

        def done(vpns: object) -> None:
            self.system_vpns = vpns  # type: ignore[assignment]
            self._status_loaded = True
            self._update_banner()
            self._render_groups()
            self._render_configs()
            if not quiet:
                self.lbl_footer.set_text("Status refreshed.")

        if quiet:
            def bg_quiet() -> None:
                try:
                    vpns = worker()
                    GLib.idle_add(self._apply_quiet_refresh, vpns)
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=bg_quiet, daemon=True).start()
        else:
            self._run_bg("Refreshing status...", worker, done)

    def _apply_quiet_refresh(self, vpns: Dict[str, SystemVpnConnection]) -> bool:
        self.system_vpns = vpns
        self._status_loaded = True
        self._update_banner()
        self._render_groups()
        self._render_configs()
        return False

    def _update_banner(self) -> None:
        active = [v for v in self.system_vpns.values() if v.active]
        ctx = self.banner_box.get_style_context()
        if active:
            ctx.remove_class("status-banner-disconnected")
            ctx.add_class("status-banner-connected")
            names = ", ".join(v.name for v in active)
            self.lbl_banner.set_text(f"Connected to: {names}")
            self.btn_disconnect_active.set_sensitive(True)
        else:
            ctx.remove_class("status-banner-connected")
            ctx.add_class("status-banner-disconnected")
            self.lbl_banner.set_text("Status: No active VPN connection")
            self.btn_disconnect_active.set_sensitive(False)

    # ------------------------------------------------------------------
    # Rendering (preserving selection & scroll position)
    # ------------------------------------------------------------------
    def _render_groups(self) -> None:
        self._rendering_groups = True
        try:
            for child in self.group_listbox.get_children():
                self.group_listbox.remove(child)

            selected_row = None
            for grp in self.store.groups:
                row = Gtk.ListBoxRow()
                row.group_id = grp.id  # type: ignore[attr-defined]

                vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                vbox.set_margin_top(8)
                vbox.set_margin_bottom(8)
                vbox.set_margin_start(10)
                vbox.set_margin_end(10)

                lbl_name = Gtk.Label(label=grp.name)
                lbl_name.set_xalign(0)
                lbl_name.get_style_context().add_class("group-title")

                user_disp = grp.username or "No username"
                type_label = {
                    "openconnect": "OpenConnect",
                    "openvpn_link": "OpenVPN (Links)",
                }.get(grp.group_type, "OpenVPN")
                total_cfgs = len(grp.configs)
                if self._status_loaded:
                    in_sys_count = sum(
                        1 for c in grp.configs if c.nm_uuid in self.system_vpns
                    )
                    count_text = f"{in_sys_count}/{total_cfgs} configs"
                else:
                    count_text = f"{total_cfgs} configs"
                lbl_sub = Gtk.Label(
                    label=f"{type_label}  •  {user_disp}  •  {count_text}"
                )
                lbl_sub.set_xalign(0)
                lbl_sub.get_style_context().add_class("muted-label")

                vbox.pack_start(lbl_name, False, False, 0)
                vbox.pack_start(lbl_sub, False, False, 0)
                row.add(vbox)
                self.group_listbox.add(row)

                if grp.id == self.selected_group_id:
                    selected_row = row

            self.group_listbox.show_all()
            if selected_row is not None:
                self.group_listbox.select_row(selected_row)
            has_group = self.selected_group_id is not None
            self.btn_edit_grp.set_sensitive(has_group)
            self.btn_del_grp.set_sensitive(has_group)
        finally:
            self._rendering_groups = False

    def _get_selected_configs(self, grp: Optional[VpnGroup]) -> List[VpnConfigEntry]:
        if grp is None:
            return []
        sel_uuids = {
            getattr(r, "cfg_uuid", None)
            for r in self.config_listbox.get_selected_rows()
        }
        return [c for c in grp.configs if c.nm_uuid in sel_uuids]

    def _update_bottom_buttons(self) -> None:
        grp = (
            self.store.get_group(self.selected_group_id)
            if self.selected_group_id
            else None
        )
        has_grp_cfgs = bool(grp and grp.configs)
        self.btn_bookmarked_only.set_sensitive(has_grp_cfgs)
        if not has_grp_cfgs:
            self.btn_add_to_sys.set_sensitive(False)
            self.btn_remove_from_sys.set_sensitive(False)
            self.btn_remove_cfg.set_sensitive(False)
            return

        selected = self._get_selected_configs(grp)
        any_missing = self._status_loaded and any(
            c.nm_uuid not in self.system_vpns for c in selected
        )
        any_in_sys = any(c.nm_uuid in self.system_vpns for c in selected)
        self.btn_add_to_sys.set_sensitive(any_missing)
        self.btn_remove_from_sys.set_sensitive(any_in_sys)
        self.btn_remove_cfg.set_sensitive(len(selected) > 0)

    def _render_configs(self) -> None:
        vadj = self.cfg_scroll.get_vadjustment()
        saved_vscroll = vadj.get_value() if vadj else 0.0
        prev_uuids = {
            getattr(r, "cfg_uuid", None)
            for r in self.config_listbox.get_selected_rows()
        }

        self._rendering_configs = True
        try:
            for child in self.config_listbox.get_children():
                self.config_listbox.remove(child)

            grp = (
                self.store.get_group(self.selected_group_id)
                if self.selected_group_id
                else None
            )
            has_grp = grp is not None
            self.btn_add_folder.set_sensitive(has_grp)
            self.btn_bulk_links.set_sensitive(has_grp)

            if grp is None:
                self.lbl_group_info.set_text("Select a group or create a new one")
                self.btn_add_folder.hide()
                self.btn_bulk_links.hide()
                self._update_bottom_buttons()
                self.config_listbox.show_all()
                return

            if grp.group_type in ("openconnect", "openvpn_link"):
                self.btn_add_folder.hide()
                self.btn_bulk_links.show()
            else:
                self.btn_bulk_links.hide()
                self.btn_add_folder.show()

            type_label = {
                "openconnect": "OpenConnect",
                "openvpn_link": "OpenVPN (Links)",
            }.get(grp.group_type, "OpenVPN")
            user_disp = grp.username or "—"
            self.lbl_group_info.set_text(
                f"Group: {grp.name} ({type_label})   |   Username: {user_disp}"
            )

            rows_to_reselect = []

            display_configs = sorted(grp.configs, key=lambda c: not c.bookmarked)
            if self.bookmarked_only:
                display_configs = [c for c in display_configs if c.bookmarked]

            for cfg in display_configs:
                row = Gtk.ListBoxRow()
                row.cfg_uuid = cfg.nm_uuid  # type: ignore[attr-defined]
                row.cfg_name = cfg.name  # type: ignore[attr-defined]

                hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                hbox.set_margin_top(6)
                hbox.set_margin_bottom(6)
                hbox.set_margin_start(10)
                hbox.set_margin_end(10)

                btn_bm = Gtk.Button(label="★" if cfg.bookmarked else "☆")
                btn_bm.set_relief(Gtk.ReliefStyle.NONE)
                btn_bm.set_tooltip_text("Bookmark")
                btn_bm.connect("clicked", self._on_bookmark_toggled, grp.id, cfg.nm_uuid)

                btn_rename = Gtk.Button.new_from_icon_name(
                    "document-edit-symbolic", Gtk.IconSize.BUTTON
                )
                btn_rename.set_relief(Gtk.ReliefStyle.NONE)
                btn_rename.set_tooltip_text("Rename")
                btn_rename.connect("clicked", lambda _b, c=cfg: self._rename_config(c))

                sys_conn = self.system_vpns.get(cfg.nm_uuid)
                is_active = bool(sys_conn and sys_conn.active)
                exists_in_nm = sys_conn is not None

                lbl_name = Gtk.Label(label=cfg.name)
                lbl_name.set_xalign(0)
                lbl_name.set_hexpand(True)

                if not self._status_loaded:
                    status_text = "Checking..."
                    btn_row_action = Gtk.Button(label="...")
                    btn_row_action.set_sensitive(False)
                elif not exists_in_nm:
                    status_text = "Not in system"
                    btn_row_action = Gtk.Button(label="Add to System")
                    btn_row_action.connect(
                        "clicked",
                        lambda _b, c=cfg: self._on_reimport_config(c),
                    )
                else:
                    if is_active:
                        status_text = "● Connected (In System)"
                        btn_label = "Disconnect"
                    else:
                        status_text = "In System • Disconnected"
                        btn_label = "Connect"
                    btn_row_action = Gtk.Button(label=btn_label)
                    btn_row_action.connect(
                        "clicked",
                        lambda _b, u=cfg.nm_uuid, n=cfg.name, act=is_active: self._toggle_vpn(
                            u, n, act
                        ),
                    )

                lbl_status = Gtk.Label(label=status_text)
                lbl_status.get_style_context().add_class(
                    "badge-connected" if is_active else "badge-disconnected"
                )

                hbox.pack_start(btn_bm, False, False, 0)
                hbox.pack_start(lbl_name, True, True, 0)
                hbox.pack_start(lbl_status, False, False, 0)
                hbox.pack_end(btn_rename, False, False, 0)
                hbox.pack_end(btn_row_action, False, False, 0)

                row.add(hbox)
                self.config_listbox.add(row)
                if cfg.nm_uuid in prev_uuids:
                    rows_to_reselect.append(row)

            self.config_listbox.show_all()

            for r in rows_to_reselect:
                self.config_listbox.select_row(r)
            self._update_bottom_buttons()
        finally:
            self._rendering_configs = False

        if vadj and saved_vscroll > 0:
            GLib.idle_add(self._restore_vscroll, saved_vscroll)

    def _restore_vscroll(self, value: float) -> bool:
        vadj = self.cfg_scroll.get_vadjustment()
        if vadj:
            upper = max(0.0, vadj.get_upper() - vadj.get_page_size())
            vadj.set_value(min(value, upper))
        return False

    # ------------------------------------------------------------------
    # Bookmark actions
    # ------------------------------------------------------------------
    def _on_config_selection_changed(self, _listbox: Gtk.ListBox) -> None:
        if self._rendering_configs:
            return
        self._update_bottom_buttons()

    def _on_bookmark_toggled(
        self, _btn: Gtk.Button, group_id: str, cfg_uuid: str
    ) -> None:
        grp = self.store.get_group(group_id)
        if not grp:
            return
        for cfg in grp.configs:
            if cfg.nm_uuid == cfg_uuid:
                cfg.bookmarked = not cfg.bookmarked
                break
        self.store.save()
        self._render_configs()

    def _on_bookmarked_only_toggled(self, btn: Gtk.ToggleButton) -> None:
        self.bookmarked_only = btn.get_active()
        self._render_configs()

    # ------------------------------------------------------------------
    # Group actions
    # ------------------------------------------------------------------
    def _on_group_selected(
        self, _listbox: Gtk.ListBox, row: Optional[Gtk.ListBoxRow]
    ) -> None:
        if self._rendering_groups:
            return
        self.selected_group_id = getattr(row, "group_id", None) if row else None
        has_group = self.selected_group_id is not None
        self.btn_edit_grp.set_sensitive(has_group)
        self.btn_del_grp.set_sensitive(has_group)
        self._render_configs()

    def _on_add_group(self, _btn: Gtk.Button) -> None:
        dlg = GroupDialog(self, "New Group")
        resp = dlg.run()
        name, username, password, group_type = dlg.get_values()
        dlg.destroy()

        if resp != Gtk.ResponseType.OK:
            return
        if not name:
            self._show_error("Invalid Name", "Please enter a group name.")
            return

        grp = self.store.add_group(name, username, password, group_type=group_type)
        self.selected_group_id = grp.id
        self._render_groups()
        self._render_configs()
        self.lbl_footer.set_text(f"Group '{grp.name}' created.")

    def _on_edit_group(self, _btn: Gtk.Button) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return
        active_name = self._group_active_config_name(grp)
        if active_name:
            self._show_error(
                "Cannot Edit Group",
                f"Config '{active_name}' is currently connected. Please disconnect first.",
            )
            return

        dlg = GroupDialog(
            self,
            "Edit Group",
            name=grp.name,
            username=grp.username,
            password=grp.password,
            group_type=grp.group_type,
            allow_type_change=False,
        )
        resp = dlg.run()
        new_name, new_user, new_pass, _ = dlg.get_values()
        dlg.destroy()

        if resp != Gtk.ResponseType.OK:
            return
        if not new_name:
            self._show_error("Invalid Name", "Group name cannot be empty.")
            return

        old_prefix = grp.name
        grp.name = new_name
        grp.username = new_user
        grp.password = new_pass

        def worker() -> int:
            updated = 0
            for cfg in grp.configs:
                if old_prefix != new_name and cfg.name.startswith(f"{old_prefix} - "):
                    suffix = cfg.name[len(old_prefix) + 3 :]
                    cfg.name = f"{new_name} - {suffix}"
                if cfg.nm_uuid in self.system_vpns:
                    try:
                        nm_backend.apply_credentials(
                            cfg.nm_uuid, new_user, new_pass, vpn_type=grp.group_type
                        )
                        nm_backend.rename_connection(cfg.nm_uuid, cfg.name)
                        updated += 1
                    except NmCliError:
                        pass
            return updated

        def done(updated: object) -> None:
            self.store.save()
            self._render_groups()
            self._refresh_status_async()
            self.lbl_footer.set_text(
                f"Group '{grp.name}' saved ({updated} system configs updated)."
            )

        self._run_bg("Updating group configs...", worker, done)

    def _on_delete_group(self, _btn: Gtk.Button) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return
        active_name = self._group_active_config_name(grp)
        if active_name:
            self._show_error(
                "Cannot Delete Group",
                f"Config '{active_name}' is currently connected. Please disconnect first.",
            )
            return

        dlg = Gtk.MessageDialog(
            transient_for=self,
            flags=0,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=f"Delete group '{grp.name}'?",
        )
        dlg.format_secondary_text(
            f"This group contains {len(grp.configs)} configs. Also delete them from NetworkManager?"
        )
        chk = Gtk.CheckButton(label="Delete configs from system (NetworkManager)")
        chk.set_active(True)
        dlg.get_content_area().add(chk)
        chk.show()

        resp = dlg.run()
        remove_from_nm = chk.get_active()
        dlg.destroy()

        if resp != Gtk.ResponseType.YES:
            return

        configs_to_delete = list(grp.configs)
        self.store.delete_group(grp.id)
        self.selected_group_id = (
            self.store.groups[0].id if self.store.groups else None
        )

        def worker() -> None:
            if remove_from_nm:
                for cfg in configs_to_delete:
                    try:
                        nm_backend.delete_vpn(cfg.nm_uuid)
                    except NmCliError:
                        pass

        def done(_res: object) -> None:
            self._render_groups()
            self._refresh_status_async()
            self.lbl_footer.set_text(f"Group '{grp.name}' deleted.")

        self._run_bg("Deleting group...", worker, done)

    # ------------------------------------------------------------------
    # Bulk import / System sync actions
    # ------------------------------------------------------------------
    def _on_add_files(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileChooserDialog(
            title="Select OpenVPN Config Files (.ovpn)",
            transient_for=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        dlg.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Add",
            Gtk.ResponseType.OK,
        )
        dlg.set_select_multiple(True)

        flt = Gtk.FileFilter()
        flt.set_name("OpenVPN files (*.ovpn)")
        flt.add_pattern("*.ovpn")
        flt.add_pattern("*.OVPN")
        dlg.add_filter(flt)

        resp = dlg.run()
        paths = [Path(p) for p in dlg.get_filenames()] if resp == Gtk.ResponseType.OK else []
        dlg.destroy()

        if paths:
            self._import_paths(paths)

    def _on_add_folder(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileChooserDialog(
            title="Select Folder Containing .ovpn Files",
            transient_for=self,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dlg.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Add All",
            Gtk.ResponseType.OK,
        )
        resp = dlg.run()
        folder = dlg.get_filename() if resp == Gtk.ResponseType.OK else None
        dlg.destroy()

        if not folder:
            return
        folder_path = Path(folder)
        paths = sorted(
            [
                p
                for p in folder_path.iterdir()
                if p.is_file() and p.suffix.lower() == ".ovpn"
            ]
        )
        if not paths:
            self._show_error("No Files Found", "No .ovpn files were found in this folder.")
            return
        self._import_paths(paths)

    def _collect_group_fingerprints(self, grp: VpnGroup) -> Set[str]:
        fps: Set[str] = set()
        for c in grp.configs:
            if not c.fingerprint:
                if grp.group_type == "openconnect" and c.gateway:
                    c.fingerprint = nm_backend.compute_openconnect_fingerprint(
                        c.gateway
                    )
                elif c.source_file and Path(c.source_file).is_file():
                    c.fingerprint = nm_backend.compute_ovpn_fingerprint(
                        Path(c.source_file)
                    )
            if c.fingerprint:
                fps.add(c.fingerprint)
        return fps

    def _import_paths(self, paths: List[Path]) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return

        def worker() -> tuple[int, int, int, List[str]]:
            existing_sys = nm_backend.list_vpn_connections()
            by_name = {v.name: v.uuid for v in existing_sys.values()}
            known_uuids = {c.nm_uuid for c in grp.configs}
            known_fps = self._collect_group_fingerprints(grp)

            added = 0
            linked = 0
            duplicates = 0
            errors: List[str] = []

            for p in paths:
                fp = nm_backend.compute_ovpn_fingerprint(p)
                if fp and fp in known_fps:
                    duplicates += 1
                    continue

                target_name = f"{grp.name} - {p.stem}"
                if target_name in by_name:
                    existing_uuid = by_name[target_name]
                    try:
                        nm_backend.apply_credentials(
                            existing_uuid,
                            grp.username,
                            grp.password,
                            vpn_type=grp.group_type,
                        )
                        if existing_uuid not in known_uuids:
                            grp.configs.append(
                                VpnConfigEntry(
                                    name=target_name,
                                    nm_uuid=existing_uuid,
                                    source_file=str(p),
                                    fingerprint=fp,
                                )
                            )
                            known_uuids.add(existing_uuid)
                        if fp:
                            known_fps.add(fp)
                        linked += 1
                    except NmCliError as exc:
                        errors.append(f"{p.name}: {exc}")
                    continue

                try:
                    final_name, nm_uuid = nm_backend.import_ovpn_file(
                        p, grp.name, grp.username, grp.password
                    )
                    grp.configs.append(
                        VpnConfigEntry(
                            name=final_name,
                            nm_uuid=nm_uuid,
                            source_file=str(p),
                            fingerprint=fp,
                        )
                    )
                    by_name[final_name] = nm_uuid
                    known_uuids.add(nm_uuid)
                    if fp:
                        known_fps.add(fp)
                    added += 1
                except NmCliError as exc:
                    errors.append(f"{p.name}: {exc}")

            return added, linked, duplicates, errors

        def done(res: object) -> None:
            added, linked, duplicates, errors = res  # type: ignore[misc]
            self.store.save()
            self._render_groups()
            self._refresh_status_async()
            msg = f"Import finished: {added} added, {linked} updated, {duplicates} duplicate(s) skipped."
            if errors:
                msg += f" ({len(errors)} errors)"
                self._show_error("Some Files Failed", "\n".join(errors[:10]))
            self.lbl_footer.set_text(msg)

        self._run_bg(f"Importing {len(paths)} config files...", worker, done)

    # ------------------------------------------------------------------
    # OpenConnect link import actions
    # ------------------------------------------------------------------
    def _on_add_single_link(self, _widget: Gtk.Widget) -> None:
        raw = self.entry_oc_link.get_text().strip()
        if not raw:
            return
        self.entry_oc_link.set_text("")
        self._import_links([raw])

    def _on_paste_links_clipboard(self, _btn: Gtk.Button) -> None:
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        text = clipboard.wait_for_text()
        if not text or not text.strip():
            self._show_error("Clipboard Empty", "No text found in clipboard.")
            return
        links = [line.strip() for line in text.splitlines() if line.strip()]
        if not links:
            self._show_error("No Links Found", "No valid lines found in clipboard.")
            return
        self._import_links(links)

    def _on_bulk_add_links_dialog(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.Dialog(
            title="Bulk Add OpenConnect Links",
            transient_for=self,
            flags=0,
        )
        dlg.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Add Links",
            Gtk.ResponseType.OK,
        )
        dlg.set_default_size(460, 300)

        box = dlg.get_content_area()
        box.set_spacing(8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        lbl = Gtk.Label(label="Enter one OpenConnect link per line (separated by Enter):")
        lbl.set_xalign(0)
        box.add(lbl)

        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.set_vexpand(True)
        tv = Gtk.TextView()
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        scroll.add(tv)
        box.add(scroll)
        dlg.show_all()

        resp = dlg.run()
        buf = tv.get_buffer()
        start, end = buf.get_bounds()
        text = buf.get_text(start, end, False)
        dlg.destroy()

        if resp != Gtk.ResponseType.OK:
            return
        links = [line.strip() for line in text.splitlines() if line.strip()]
        if links:
            self._import_links(links)

    def _import_links(self, links: List[str]) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp or grp.group_type not in ("openconnect", "openvpn_link"):
            return

        is_ovpn_link = grp.group_type == "openvpn_link"
        cache_dir = CONFIG_DIR / "fetched_ovpn" / grp.id

        def worker() -> tuple[int, int, int, List[str]]:
            existing_sys = nm_backend.list_vpn_connections()
            by_name = {v.name: v.uuid for v in existing_sys.values()}
            known_uuids = {c.nm_uuid for c in grp.configs}
            known_fps = self._collect_group_fingerprints(grp)

            added = 0
            linked = 0
            duplicates = 0
            errors: List[str] = []

            for raw_link in links:
                try:
                    gateway, label = nm_backend.parse_openconnect_link(raw_link)
                except NmCliError as exc:
                    errors.append(str(exc))
                    continue

                if not is_ovpn_link:
                    fp = nm_backend.compute_openconnect_fingerprint(gateway)
                    if fp in known_fps:
                        duplicates += 1
                        continue
                else:
                    fp = ""

                target_name = f"{grp.name} - {label}" if grp.name else label
                if not is_ovpn_link and target_name in by_name:
                    existing_uuid = by_name[target_name]
                    try:
                        nm_backend.apply_credentials(
                            existing_uuid,
                            grp.username,
                            grp.password,
                            vpn_type=grp.group_type,
                        )
                        if existing_uuid not in known_uuids:
                            grp.configs.append(
                                VpnConfigEntry(
                                    name=target_name,
                                    nm_uuid=existing_uuid,
                                    gateway=gateway,
                                    fingerprint=fp,
                                )
                            )
                            known_uuids.add(existing_uuid)
                        known_fps.add(fp)
                        linked += 1
                    except NmCliError as exc:
                        errors.append(f"{raw_link}: {exc}")
                    continue

                try:
                    if is_ovpn_link:
                        _lbl, gw, ovpn_path = nm_backend.fetch_ovpn_from_link(
                            raw_link, grp.username, grp.password, cache_dir
                        )
                        fp = nm_backend.compute_ovpn_fingerprint(ovpn_path)
                        if fp and fp in known_fps:
                            duplicates += 1
                            continue
                        final_name, nm_uuid = nm_backend.import_ovpn_file(
                            ovpn_path, grp.name, grp.username, grp.password
                        )
                        grp.configs.append(
                            VpnConfigEntry(
                                name=final_name,
                                nm_uuid=nm_uuid,
                                source_file=str(ovpn_path),
                                gateway=gw,
                                fingerprint=fp,
                            )
                        )
                    else:
                        final_name, nm_uuid, gw = nm_backend.import_openconnect_link(
                            raw_link, grp.name, grp.username, grp.password
                        )
                        grp.configs.append(
                            VpnConfigEntry(
                                name=final_name,
                                nm_uuid=nm_uuid,
                                gateway=gw,
                                fingerprint=fp,
                            )
                        )
                    by_name[final_name] = nm_uuid
                    known_uuids.add(nm_uuid)
                    if fp:
                        known_fps.add(fp)
                    added += 1
                except NmCliError as exc:
                    errors.append(f"{raw_link}: {exc}")

            return added, linked, duplicates, errors

        def done(res: object) -> None:
            added, linked, duplicates, errors = res  # type: ignore[misc]
            self.store.save()
            self._render_groups()
            self._refresh_status_async()
            msg = f"Links processed: {added} added, {linked} updated, {duplicates} duplicate(s) skipped."
            if errors:
                msg += f" ({len(errors)} errors)"
                self._show_error("Some Links Failed", "\n".join(errors[:10]))
            self.lbl_footer.set_text(msg)

        kind = "OpenVPN" if is_ovpn_link else "OpenConnect"
        self._run_bg(f"Adding {len(links)} {kind} link(s)...", worker, done)

    def _on_reimport_config(self, cfg: VpnConfigEntry) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return

        if grp.group_type == "openconnect":
            gateway = cfg.gateway
            if not gateway:
                self._show_error(
                    "Missing Link",
                    f"No server link stored for '{cfg.name}'.",
                )
                return

            def worker_oc() -> str:
                final_name, new_uuid, gw = nm_backend.import_openconnect_link(
                    gateway, grp.name, grp.username, grp.password
                )
                if cfg.name and cfg.name != final_name:
                    nm_backend.rename_connection(new_uuid, cfg.name)
                cfg.nm_uuid = new_uuid
                cfg.gateway = gw
                return cfg.name

            def done_oc(name: object) -> None:
                self.store.save()
                self._refresh_status_async()
                self.lbl_footer.set_text(f"Config '{name}' added to system.")

            self._run_bg(f"Adding '{cfg.name}' to system...", worker_oc, done_oc)
            return

        src_path = Path(cfg.source_file) if cfg.source_file else None
        if src_path is None or not src_path.is_file():
            dlg = Gtk.FileChooserDialog(
                title=f"Select .ovpn File for '{cfg.name}'",
                transient_for=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dlg.add_buttons(
                "Cancel",
                Gtk.ResponseType.CANCEL,
                "Select",
                Gtk.ResponseType.OK,
            )
            flt = Gtk.FileFilter()
            flt.set_name("OpenVPN files (*.ovpn)")
            flt.add_pattern("*.ovpn")
            flt.add_pattern("*.OVPN")
            dlg.add_filter(flt)
            resp = dlg.run()
            chosen = dlg.get_filename() if resp == Gtk.ResponseType.OK else None
            dlg.destroy()
            if not chosen:
                return
            src_path = Path(chosen)

        assert src_path is not None

        def worker() -> str:
            final_name, new_uuid = nm_backend.import_ovpn_file(
                src_path, grp.name, grp.username, grp.password
            )
            if cfg.name and cfg.name != final_name:
                nm_backend.rename_connection(new_uuid, cfg.name)
            cfg.nm_uuid = new_uuid
            cfg.source_file = str(src_path)
            return cfg.name

        def done(name: object) -> None:
            self.store.save()
            self._refresh_status_async()
            self.lbl_footer.set_text(f"Config '{name}' added to system.")

        self._run_bg(f"Adding '{cfg.name}' to system...", worker, done)

    def _on_add_selected_to_system(self, _btn: Gtk.Button) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return
        targets = self._get_selected_configs(grp)
        missing = [c for c in targets if c.nm_uuid not in self.system_vpns]
        if not missing:
            return

        if len(missing) == 1:
            self._on_reimport_config(missing[0])
            return

        def worker() -> tuple[int, List[str]]:
            added = 0
            errors: List[str] = []
            for cfg in missing:
                try:
                    if grp.group_type == "openconnect":
                        if not cfg.gateway:
                            errors.append(f"{cfg.name}: missing server link")
                            continue
                        final_name, new_uuid, gw = nm_backend.import_openconnect_link(
                            cfg.gateway, grp.name, grp.username, grp.password
                        )
                        cfg.gateway = gw
                    elif grp.group_type == "openvpn_link":
                        if cfg.source_file and Path(cfg.source_file).is_file():
                            final_name, new_uuid = nm_backend.import_ovpn_file(
                                Path(cfg.source_file), grp.name, grp.username, grp.password
                            )
                        elif cfg.gateway:
                            final_name, new_uuid, gw, cached_path = (
                                nm_backend.import_openvpn_link(
                                    cfg.gateway,
                                    grp.name,
                                    grp.username,
                                    grp.password,
                                    CONFIG_DIR / "fetched_ovpn" / grp.id,
                                )
                            )
                            cfg.gateway = gw
                            cfg.source_file = cached_path
                        else:
                            errors.append(f"{cfg.name}: missing server link")
                            continue
                    else:
                        if not cfg.source_file or not Path(cfg.source_file).is_file():
                            errors.append(f"{cfg.name}: missing .ovpn file")
                            continue
                        final_name, new_uuid = nm_backend.import_ovpn_file(
                            Path(cfg.source_file), grp.name, grp.username, grp.password
                        )
                    if cfg.name and cfg.name != final_name:
                        nm_backend.rename_connection(new_uuid, cfg.name)
                    cfg.nm_uuid = new_uuid
                    added += 1
                except NmCliError as exc:
                    errors.append(f"{cfg.name}: {exc}")
            return added, errors

        def done(res: object) -> None:
            added, errors = res  # type: ignore[misc]
            self.store.save()
            self._refresh_status_async()
            msg = f"Added {added} config(s) to system."
            if errors:
                msg += f" ({len(errors)} errors)"
                self._show_error("Some Configs Failed", "\n".join(errors[:10]))
            self.lbl_footer.set_text(msg)

        self._run_bg(f"Adding {len(missing)} config(s) to system...", worker, done)

    def _on_remove_selected_from_system(self, _btn: Gtk.Button) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return
        targets = self._get_selected_configs(grp)
        if not targets:
            return

        for cfg in targets:
            if self._is_config_active(cfg.nm_uuid):
                self._show_error(
                    "Cannot Remove from System",
                    f"Config '{cfg.name}' is currently connected. Please disconnect first.",
                )
                return

        in_system = [c for c in targets if c.nm_uuid in self.system_vpns]
        if not in_system:
            self.lbl_footer.set_text("Selected config(s) are already absent from system.")
            return

        def worker() -> int:
            removed = 0
            for cfg in in_system:
                try:
                    nm_backend.delete_vpn(cfg.nm_uuid)
                    removed += 1
                except NmCliError:
                    pass
            return removed

        def done(removed: object) -> None:
            self._refresh_status_async()
            self.lbl_footer.set_text(
                f"Removed {removed} config(s) from NetworkManager (kept in group)."
            )

        self._run_bg(
            f"Removing {len(in_system)} config(s) from system...", worker, done
        )

    # ------------------------------------------------------------------
    # Rename / Connect / Disconnect / Delete actions
    # ------------------------------------------------------------------
    def _rename_config(self, cfg: VpnConfigEntry) -> None:
        if self._is_config_active(cfg.nm_uuid):
            self._show_error(
                "Cannot Rename Config",
                f"Config '{cfg.name}' is currently connected. Please disconnect first.",
            )
            return

        dlg = Gtk.Dialog(
            title="Rename Config",
            transient_for=self,
            flags=0,
        )
        dlg.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Save",
            Gtk.ResponseType.OK,
        )
        dlg.set_default_size(360, -1)
        dlg.set_default_response(Gtk.ResponseType.OK)

        box = dlg.get_content_area()
        box.set_spacing(8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        lbl = Gtk.Label(label="New Config Name:")
        lbl.set_xalign(0)
        entry = Gtk.Entry()
        entry.set_text(cfg.name)
        entry.set_activates_default(True)
        box.add(lbl)
        box.add(entry)
        dlg.show_all()

        resp = dlg.run()
        new_name = entry.get_text().strip()
        dlg.destroy()

        if resp != Gtk.ResponseType.OK:
            return
        if not new_name:
            self._show_error("Invalid Name", "Config name cannot be empty.")
            return
        if new_name == cfg.name:
            return

        def worker() -> None:
            if cfg.nm_uuid in self.system_vpns:
                nm_backend.rename_connection(cfg.nm_uuid, new_name)
            cfg.name = new_name

        def done(_res: object) -> None:
            self.store.save()
            self._refresh_status_async()
            self.lbl_footer.set_text(f"Config renamed to '{new_name}'.")

        self._run_bg("Renaming config...", worker, done)

    def _toggle_vpn(self, nm_uuid: str, name: str, is_active: bool) -> None:
        grp = (
            self.store.get_group(self.selected_group_id)
            if self.selected_group_id
            else None
        )
        is_oc = bool(grp and grp.group_type == "openconnect")

        def worker() -> bool:
            if is_active:
                nm_backend.disconnect_vpn(nm_uuid)
                if is_oc:
                    try:
                        nm_backend.clear_openconnect_cookie(nm_uuid)
                    except NmCliError:
                        pass
                return False
            if is_oc:
                try:
                    nm_backend.clear_openconnect_cookie(nm_uuid)
                except NmCliError:
                    pass
            nm_backend.connect_vpn(nm_uuid)
            return True

        def done(connected: object) -> None:
            self._refresh_status_async()
            if connected:
                self.lbl_footer.set_text(f"Connected to: {name}")
            else:
                self.lbl_footer.set_text(f"Disconnected from: {name}")

        action_msg = f"Disconnecting {name}..." if is_active else f"Connecting to {name}..."
        self._run_bg(action_msg, worker, done)

    def _on_disconnect_active(self, _btn: Gtk.Button) -> None:
        active = [v for v in self.system_vpns.values() if v.active]
        if not active:
            return

        def worker() -> None:
            for v in active:
                nm_backend.disconnect_vpn(v.uuid)

        def done(_res: object) -> None:
            self._refresh_status_async()
            self.lbl_footer.set_text("VPN disconnected.")

        self._run_bg("Disconnecting...", worker, done)

    def _on_remove_selected_config(self, _btn: Gtk.Button) -> None:
        if not self.selected_group_id:
            return
        grp = self.store.get_group(self.selected_group_id)
        if not grp:
            return

        targets = self._get_selected_configs(grp)
        if not targets:
            return

        for cfg in targets:
            if self._is_config_active(cfg.nm_uuid):
                self._show_error(
                    "Cannot Delete Config",
                    f"Config '{cfg.name}' is currently connected. Please disconnect first.",
                )
                return

        target_uuids = {c.nm_uuid for c in targets}
        grp.configs = [c for c in grp.configs if c.nm_uuid not in target_uuids]
        self.store.save()

        def worker() -> None:
            for uid in target_uuids:
                try:
                    nm_backend.delete_vpn(uid)
                except NmCliError:
                    pass

        def done(_res: object) -> None:
            self._render_groups()
            self._refresh_status_async()
            self.lbl_footer.set_text(f"Deleted {len(target_uuids)} config(s).")

        self._run_bg(f"Deleting {len(target_uuids)} config(s)...", worker, done)


class VpnManagerApp(Gtk.Application):
    """GTK Application wrapper."""

    def __init__(self) -> None:
        super().__init__(application_id="ir.alireza.vpn_group_manager")

    def do_activate(self) -> None:
        GLib.set_prgname("ir.alireza.vpn_group_manager")
        Gtk.Window.set_default_icon_name("network-vpn")
        Gtk.Widget.set_default_direction(Gtk.TextDirection.LTR)
        win = self.props.active_window
        if not win:
            win = VpnManagerWindow(self)
        win.present()


def run() -> int:
    app = VpnManagerApp()
    return app.run(None)
