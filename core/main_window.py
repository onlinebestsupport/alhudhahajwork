"""Section 7 — Flet admin shell and mobile-responsive main window."""
# v2.5 — CRITICAL FIX: clock loop no longer calls page.update()
#
#   ROOT CAUSE:
#     _clock_loop() ran every 1 second and called self.page.update()
#     globally. This wiped the browser-side state of every TextField
#     in every tab, mid-keystroke. This was the PRIMARY cause of the
#     "text disappears while typing" bug across the entire admin panel.
#
#   FIX:
#     • _clock_loop() now uses leaf-only update on status_time_label
#     • All other page.update() calls in this file audited
#     • _auto_refresh_loop() relies on each tab's own typing guard
#
#   Preserved from v2.4:
#     • Data Admin tab (super_admin only)
#     • Compact header, scrollable tab bar
#     • Responsive dialogs and status bar
# =================================================================================

import flet as ft
import asyncio
import json
from datetime import datetime

from core.helpers import responsive_dialog_size
from core.runtime_logging import log_event, log_exception, APP_BUILD_ID

try:
    from core.dashboard_tab import DashboardTab
except ImportError:
    DashboardTab = None

try:
    from core.travelers_tab import TravelersTab
except ImportError:
    TravelersTab = None

try:
    from core.batches_tab import BatchesTab
except ImportError:
    BatchesTab = None

try:
    from core.payments_tab import PaymentsTab
except ImportError:
    PaymentsTab = None

try:
    from core.receipts_tab import ReceiptsTab
except ImportError:
    ReceiptsTab = None

try:
    from core.invoices_tab import InvoicesTab
except ImportError:
    InvoicesTab = None

try:
    from core.reports_tab import ReportsTab
except ImportError:
    ReportsTab = None

try:
    from core.users_tab import UsersTab
except ImportError:
    UsersTab = None

try:
    from core.frontpage_settings_tab import FrontPageSettingsTab
except ImportError as _e:
    print(f"[IMPORT] frontpage_settings_tab failed: {_e}")
    FrontPageSettingsTab = None

try:
    from core.data_admin_tab import DataAdminTab
    print("[IMPORT] Loaded DataAdminTab from core.data_admin_tab")
except ImportError as _e:
    print(f"[IMPORT] core.data_admin_tab failed: {_e}")
    DataAdminTab = None

try:
    from core.system_test_tab import SystemTestTab
    print("[IMPORT] Loaded SystemTestTab from core.system_test_tab")
except ImportError as _e:
    print(f"[IMPORT] core.system_test_tab failed: {_e}")
    SystemTestTab = None

BackupTab = None
try:
    from core.backups_tab import BackupTab
    print("[IMPORT] Loaded BackupTab from core.backups_tab")
except ImportError as e1:
    print(f"[IMPORT] core.backups_tab failed: {e1}")
    try:
        from core.backup_tab import BackupTab
        print("[IMPORT] Loaded BackupTab from core.backup_tab")
    except ImportError as e2:
        print(f"[IMPORT] core.backup_tab failed: {e2}")
        BackupTab = None

try:
    from core.company_settings_dialog import CompanySettingsDialog
except ImportError:
    CompanySettingsDialog = None


ROLE_DEFAULT_PERMISSIONS = {
    "super_admin": {
        "view_dashboard", "manage_travelers", "manage_batches",
        "manage_passport_reader",
        "manage_payments", "manage_invoices", "manage_receipts",
        "view_reports", "manage_users", "manage_frontpage",
        "manage_backups", "manage_data_admin", "manage_system_tests",
    },
    "admin": {
        "view_dashboard", "manage_travelers", "manage_batches",
        "manage_passport_reader",
        "manage_payments", "manage_invoices", "manage_receipts",
        "view_reports", "manage_frontpage", "manage_backups",
    },
    "staff": {
        "view_dashboard", "manage_travelers", "manage_passport_reader",
        "manage_payments",
        "manage_receipts", "view_reports",
    },
    "viewer": {"view_dashboard", "view_reports"},
}


def _user_has_permission(user, perm_key):
    if not user:
        return False
    role = str(user.get("role", "")).strip().lower()
    if role == "super_admin":
        return True
    raw = user.get("permissions", "")
    if isinstance(raw, (list, set, tuple, frozenset)):
        return perm_key in raw
    s = str(raw).strip() if raw else ""
    if not s:
        defaults = ROLE_DEFAULT_PERMISSIONS.get(
            role, ROLE_DEFAULT_PERMISSIONS["viewer"])
        return perm_key in defaults
    if s.startswith("["):
        try:
            return perm_key in set(json.loads(s))
        except Exception:
            pass
    return perm_key in {x.strip() for x in s.split("|") if x.strip()}


class MainWindowView:

    def __init__(self, page: ft.Page, db, current_user, on_logout=None):
        self.page = page
        self.db = db
        self.current_user = current_user
        self.on_logout = on_logout

        self.dashboard_tab = None
        self.travelers_tab = None
        self.batches_tab = None
        self.payments_tab = None
        self.receipts_tab = None
        self.invoices_tab = None
        self.reports_tab = None
        self.users_tab = None
        self.frontpage_tab = None
        self.backup_tab = None
        self.data_admin_tab = None
        self.system_test_tab = None

        self.tab_instances = {}
        self.tabs_control = None
        self.admin_tab_content = None
        self.admin_tab_buttons = []
        self.admin_tab_selector = None
        self.admin_tab_labels = []
        self.admin_tab_views = []
        self.status_time_label = None
        self._clock_running = False
        self._refresh_running = False
        self.root = None
        log_event("MAIN", "ADMIN_SHELL_INIT", db=self.db,
                  user_role=self.current_user.get("role", "unknown"),
                  build=APP_BUILD_ID)
        try:
            self.page.on_resize = self._on_page_resize
        except Exception as ex:
            log_exception("MAIN", "RESIZE_HANDLER_REGISTER_FAILED", ex,
                          db=self.db)
        self._log_viewport_context("init")

    def _viewport_context(self):
        """Return non-sensitive client sizing details for responsive diagnostics."""
        def number(*names):
            for name in names:
                try:
                    value = getattr(self.page, name, None)
                    if value is not None:
                        return round(float(value), 2)
                except (TypeError, ValueError):
                    continue
            return 0
        width = number("width", "window_width")
        height = number("height", "window_height")
        platform = str(getattr(self.page, "platform", "") or "unknown")
        return {
            "platform": platform[:40],
            "viewport_width": width,
            "viewport_height": height,
            "mobile_breakpoint": width == 0 or width < 700,
            "orientation": ("portrait" if height > width else
                            "landscape" if width else "unknown"),
            "device_pixel_ratio": number("device_pixel_ratio", "pixel_ratio"),
        }

    def _log_viewport_context(self, source):
        log_event("MAIN", "CLIENT_VIEWPORT", db=self.db, source=source,
                  **self._viewport_context())

    def _on_page_resize(self, e=None):
        self._log_viewport_context("resize")

    # =============================================================================
    # Navigation callback
    # =============================================================================
    def _on_navigate(self, tab_name, action=None):
        print(f"[NAV] _on_navigate(tab_name='{tab_name}', action={action})")
        log_event("NAV", "TAB_NAVIGATE", db=self.db, tab=tab_name,
                  action=action)
        try:
            if self.tabs_control is None:
                self._show_snack("⚠️ Tabs not initialized yet")
                return
            idx = None
            visible_labels = self.admin_tab_labels
            for i, lbl in enumerate(visible_labels):
                plain = lbl.split(" ", 1)[-1] if " " in lbl else lbl
                if plain == tab_name:
                    idx = i
                    break
            if idx is None:
                self._show_snack(f"⚠️ '{tab_name}' tab is not visible")
                return
            self._select_admin_tab(idx)
            # v2.5 — leaf update only on the custom admin tab shell.
            try:
                self.tabs_control.update()
            except Exception:
                pass
            if action == "add":
                tab_inst = self.tab_instances.get(tab_name)
                if tab_inst is None:
                    return
                for method_name in ("open_add_dialog", "open_create_dialog",
                                    "add_record", "add_new",
                                    "open_manual_invoice"):
                    fn = getattr(tab_inst, method_name, None)
                    if callable(fn):
                        try:
                            fn(None)
                        except Exception as ex:
                            print(f"[NAV] {tab_name}.{method_name} failed: {ex}")
                            log_exception("NAV", "TAB_ACTION_FAILED", ex,
                                          db=self.db, tab=tab_name,
                                          method=method_name)
                        break
        except Exception as ex:
            print(f"[NAV] _on_navigate failed: {ex}")
            log_exception("NAV", "TAB_NAVIGATE_FAILED", ex, db=self.db,
                          tab=tab_name, action=action)
            self._show_snack(f"⚠️ Navigation error: {ex}")

    # =============================================================================
    # _select_admin_tab — switch tabs without a swipe-enabled TabBarView
    # =============================================================================
    def _select_admin_tab(self, index):
        if not self.admin_tab_views or not (0 <= index < len(self.admin_tab_views)):
            return
        self.admin_tab_content.content = self.admin_tab_views[index]
        for i, button in enumerate(self.admin_tab_buttons):
            try:
                button.style = ft.ButtonStyle(
                    color=ft.Colors.BLUE_900 if i == index else ft.Colors.BLUE_GREY_700,
                    bgcolor=ft.Colors.BLUE_50 if i == index else ft.Colors.WHITE,
                    padding=ft.Padding.symmetric(horizontal=12, vertical=8),
                )
                button.update()
            except Exception:
                pass
        try:
            self.admin_tab_content.update()
        except Exception:
            pass
        log_event("NAV", "ADMIN_TAB_SELECTED", db=self.db,
                  index=index, tab=self.admin_tab_labels[index])

    # =============================================================================
    # build()
    # =============================================================================
    def build(self):
        company_name = "Alhudha Haj Travel"
        try:
            if not self.db.company_settings.empty:
                company_name = str(
                    self.db.company_settings.iloc[0].get(
                        'company_name', '')
                ) or company_name
        except Exception:
            pass

        user_name = self.current_user.get('full_name', 'User')
        user_role = self.current_user.get('role', 'user')

        # =====================================================================
        # HEADER
        # =====================================================================
        def open_settings(e):
            if CompanySettingsDialog is None:
                self._show_snack("⚠️ Settings dialog not available")
                return
            def on_save():
                self.refresh_all()
            dlg = CompanySettingsDialog(
                self.page, self.db, self.current_user,
                on_save_callback=on_save)
            dlg.show()

        def refresh_click(e):
            self.refresh_all()
            self._show_snack("🔄 Refreshed")

        def reload_click(e):
            try:
                if hasattr(self.db, "reload_all"):
                    self.db.reload_all()
                self.refresh_all()
                self._show_snack("✅ Data reloaded from disk")
            except Exception as ex:
                print(f"[RELOAD] failed: {ex}")
                self._show_snack(f"❌ Reload failed: {ex}")

        def storage_info_click(e):
            try:
                if hasattr(self.db, "get_data_folder_info"):
                    info = self.db.get_data_folder_info()
                else:
                    info = {
                        "data_path": str(getattr(self.db, "data_dir", "?")),
                        "note": "get_data_folder_info() not available",
                    }
                lines = [f"{k}: {v}" for k, v in info.items()
                         if k != "files"]
                files = info.get("files", [])
                if files:
                    lines.append("")
                    lines.append("CSV files:")
                    for f in files:
                        lines.append(
                            f"  • {f['name']} — {f['size_bytes']} bytes — "
                            f"{f['modified'][:19]}")
                dialog_w, dialog_h = responsive_dialog_size(
                    self.page, 600, 520)
                d = ft.AlertDialog(
                    title=ft.Row([
                        ft.Icon(ft.Icons.FOLDER, color="#0ea5e9"),
                        ft.Text("Storage Diagnostics",
                                weight=ft.FontWeight.BOLD),
                    ], spacing=8),
                    content=ft.Container(
                        content=ft.Text("\n".join(lines),
                                        size=11,
                                        selectable=True,
                                        font_family="Consolas"),
                        width=dialog_w,
                        height=dialog_h,
                        padding=10),
                    actions=[
                        ft.TextButton(
                            content=ft.Text("Close"),
                            on_click=lambda ev: self.page.pop_dialog()),
                    ])
                self.page.show_dialog(d)
            except Exception as ex:
                self._show_snack(f"❌ {ex}")

        def about_click(e):
            self.show_about()

        settings_menu = ft.PopupMenuButton(
            icon=ft.Icons.MORE_VERT,
            icon_color=ft.Colors.WHITE,
            icon_size=22,
            tooltip="Menu",
            items=[
                ft.PopupMenuItem(
                    content=ft.Text("🏢 Company Settings"),
                    on_click=open_settings),
                ft.PopupMenuItem(
                    content=ft.Text("💰 Tax"),
                    on_click=open_settings),
                ft.PopupMenuItem(
                    content=ft.Text("🎯 Tours"),
                    on_click=open_settings),
                ft.PopupMenuItem(),
                ft.PopupMenuItem(
                    content=ft.Text("🔄 Reload Data"),
                    on_click=reload_click),
                ft.PopupMenuItem(
                    content=ft.Text("💾 Storage Info"),
                    on_click=storage_info_click),
                ft.PopupMenuItem(),
                ft.PopupMenuItem(
                    content=ft.Text("ℹ️ About"),
                    on_click=about_click),
            ])

        def logout_click(e):
            def confirm(ev):
                self.page.pop_dialog()
                if self.on_logout:
                    self.on_logout()
            d = ft.AlertDialog(
                title=ft.Text("Logout"),
                content=ft.Text("Are you sure you want to log out?"),
                actions=[
                    ft.TextButton(
                        content=ft.Text("No"),
                        on_click=lambda ev: self.page.pop_dialog()),
                    ft.Button(
                        content=ft.Text("Yes, Logout"),
                        on_click=confirm,
                        bgcolor=ft.Colors.RED_600,
                        color=ft.Colors.WHITE),
                ])
            self.page.show_dialog(d)

        logo_image = ft.Image(
            src="/static/logo.png",
            width=36, height=36,
            fit=ft.BoxFit.CONTAIN,
            error_content=ft.Icon(ft.Icons.TRAVEL_EXPLORE,
                                  color=ft.Colors.WHITE, size=22),
        )

        header = ft.Container(
            content=ft.Row(
                controls=[
                    ft.Container(
                        content=logo_image,
                        width=36, height=36,
                        alignment=ft.Alignment.CENTER,
                    ),
                    ft.Column(
                        controls=[
                            ft.Text("Alhudha",
                                    size=14,
                                    weight=ft.FontWeight.BOLD,
                                    color=ft.Colors.WHITE),
                            ft.Text(user_name[:18] if user_name else "Admin",
                                    size=9,
                                    color=ft.Colors.BLUE_100),
                        ],
                        spacing=0,
                        expand=True,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                    ft.IconButton(
                        icon=ft.Icons.REFRESH,
                        icon_color=ft.Colors.WHITE,
                        icon_size=20,
                        tooltip="Refresh",
                        on_click=refresh_click),
                    settings_menu,
                    ft.IconButton(
                        icon=ft.Icons.LOGOUT,
                        icon_color=ft.Colors.WHITE,
                        icon_size=20,
                        tooltip="Logout",
                        on_click=logout_click),
                ],
                spacing=4,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.Padding.symmetric(horizontal=10, vertical=6),
            bgcolor=ft.Colors.BLUE_800)

        # =====================================================================
        # TABS
        # =====================================================================
        def make_placeholder(label, icon):
            return ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Icon(icon, size=56, color=ft.Colors.GREY_400),
                        ft.Text(label, size=18,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.GREY_700,
                                text_align=ft.TextAlign.CENTER),
                        ft.Text("Tab unavailable. Check Railway logs for TAB_BUILD_FAILED.",
                                size=12, color=ft.Colors.RED_700,
                                text_align=ft.TextAlign.CENTER),
                    ],
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    alignment=ft.MainAxisAlignment.CENTER,
                    spacing=10),
                alignment=ft.Alignment.CENTER,
                expand=True,
                padding=30,
                bgcolor=ft.Colors.WHITE,
                border=ft.Border.all(1, "#fecaca"))

        def build_tab_content(cls, plain_label, icon, attr_name):
            if cls is None:
                print(f"[TAB] {plain_label}: no module (placeholder shown)")
                log_event("TAB", "TAB_MODULE_MISSING", level="ERROR", db=self.db,
                          tab=plain_label, attribute=attr_name)
                return make_placeholder(plain_label, icon)
            try:
                print(f"[TAB] {plain_label}: building...")
                log_event("TAB", "TAB_BUILD_START", db=self.db,
                          tab=plain_label, attribute=attr_name)

                if cls is DashboardTab:
                    instance = cls(
                        self.page, self.db, self.current_user,
                        on_navigate=self._on_navigate)
                else:
                    instance = cls(
                        self.page, self.db, self.current_user)

                setattr(self, attr_name, instance)
                self.tab_instances[plain_label] = instance

                content = instance.build()
                print(f"[TAB] {plain_label}: ✅ SUCCESS "
                      f"({type(content).__name__})")
                log_event("TAB", "TAB_BUILD_SUCCESS", db=self.db,
                          tab=plain_label, attribute=attr_name,
                          content_type=type(content).__name__)
                return content
            except Exception as ex:
                import traceback
                print(f"[TAB] {plain_label}: ❌ FAILED: {ex}")
                traceback.print_exc()
                log_exception("TAB", "TAB_BUILD_FAILED", ex, db=self.db,
                              tab=plain_label, attribute=attr_name)
                # Keep the shell usable, but expose the concrete constructor
                # failure in the tab so Railway diagnostics are actionable.
                return make_placeholder(
                    f"{plain_label} unavailable: {type(ex).__name__}", icon)

        TAB_DEFINITIONS = [
            ("📊 Dashboard", ft.Icons.DASHBOARD, "dashboard_tab",
             "view_dashboard",   DashboardTab),
            ("📦 Batches",   ft.Icons.INVENTORY, "batches_tab",
             "manage_batches",   BatchesTab),
            ("👥 Travelers", ft.Icons.PEOPLE,    "travelers_tab",
             "manage_travelers", TravelersTab),
            ("💰 Payments",  ft.Icons.PAYMENTS,  "payments_tab",
             "manage_payments",  PaymentsTab),
            ("🧾 Receipts",  ft.Icons.RECEIPT,   "receipts_tab",
             "manage_receipts",  ReceiptsTab),
            ("📄 Invoices",  ft.Icons.DESCRIPTION, "invoices_tab",
             "manage_invoices",  InvoicesTab),
            ("📈 Reports",   ft.Icons.ANALYTICS, "reports_tab",
             "view_reports",     ReportsTab),
            ("👤 Users",     ft.Icons.PERSON,    "users_tab",
             "manage_users",     UsersTab),
            ("🌐 Front Page", ft.Icons.PUBLIC,   "frontpage_tab",
             "manage_frontpage", FrontPageSettingsTab),
            ("💾 Backup",    ft.Icons.BACKUP,    "backup_tab",
             "manage_backups",   BackupTab),
            ("🗄️ Data Admin", ft.Icons.STORAGE, "data_admin_tab",
             "manage_data_admin", DataAdminTab),
            ("🧪 System Tests", ft.Icons.HEALTH_AND_SAFETY, "system_test_tab",
             "manage_system_tests", SystemTestTab),
        ]

        # Verify that every tab permission is represented in Users controls.
        try:
            from core.users_tab import PERMISSION_CATALOG as USER_PERMISSIONS
            tab_permissions = {perm for _, _, _, perm, _ in TAB_DEFINITIONS}
            user_permissions = {perm for perm, _, _ in USER_PERMISSIONS}
            missing_in_users = sorted(tab_permissions - user_permissions)
            unused_user_permissions = sorted(user_permissions - tab_permissions)
            log_event(
                "MAIN", "TAB_PERMISSION_REGISTRY_CHECK",
                level="ERROR" if missing_in_users else "INFO", db=self.db,
                missing_in_users=missing_in_users,
                unused_user_permissions=unused_user_permissions,
                tab_count=len(TAB_DEFINITIONS))
        except Exception as ex:
            log_exception("MAIN", "TAB_PERMISSION_REGISTRY_CHECK_FAILED", ex,
                          db=self.db)

        print(f"[MAIN] user='{user_name}' role='{user_role}'")

        tab_labels = []
        for label, icon, attr_name, perm_key, cls in TAB_DEFINITIONS:
            allowed = _user_has_permission(self.current_user, perm_key)
            log_event("TAB", "TAB_ACCESS_DECISION", db=self.db,
                      tab=label, permission=perm_key, allowed=allowed)
            if not allowed:
                print(f"[TAB] {label.strip()}: ⛔ denied")
                continue

            if attr_name == "data_admin_tab":
                if str(user_role).strip().lower() != "super_admin":
                    print(f"[TAB] {label.strip()}: ⛔ super_admin only")
                    continue

            if attr_name == "system_test_tab":
                if str(user_role).strip().lower() != "super_admin":
                    print(f"[TAB] {label.strip()}: ⛔ super_admin only")
                    continue

            plain_label = label.split(" ", 1)[-1]
            content = build_tab_content(cls, plain_label, icon, attr_name)
            tab_labels.append((label, icon, content))

        if not tab_labels:
            tab_labels.append((
                "⛔ No Access",
                ft.Icons.LOCK,
                make_placeholder("No Access", ft.Icons.LOCK)))

        print(f"[MAIN] showing {len(tab_labels)} tab(s)")
        log_event("MAIN", "ADMIN_TABS_READY", db=self.db,
                  tab_count=len(tab_labels), tabs=[label for label, _, _ in tab_labels])

        # Do not use ft.Tabs/ft.TabBarView here. Flet's TabBarView treats a
        # horizontal touch that starts inside a table as tab navigation. On
        # mobile Safari/Chrome that can expose the public page or reconnect to
        # login. A scrollable header row preserves the earlier visual design,
        # while the content host below remains swipe-neutral.
        self.admin_tab_labels = [label for label, _, _ in tab_labels]
        self.admin_tab_views = [
            ft.Container(content=view, expand=True, padding=0)
            for _, _, view in tab_labels
        ]

        self.admin_tab_content = ft.Container(
            content=self.admin_tab_views[0], expand=True, padding=0)
        self.admin_tab_buttons = []
        for index, (label, _, _) in enumerate(tab_labels):
            button = ft.TextButton(
                content=ft.Text(label, size=11),
                on_click=lambda e, i=index: self._select_admin_tab(i),
            )
            self.admin_tab_buttons.append(button)
        tab_bar = ft.Container(
            content=ft.Row(self.admin_tab_buttons, spacing=2, tight=True,
                           scroll=ft.ScrollMode.AUTO),
            height=48, bgcolor=ft.Colors.WHITE,
            border=ft.Border(bottom=ft.BorderSide(1, ft.Colors.GREY_300)),
        )
        self.tabs_control = ft.Container(
            content=ft.Column([
                tab_bar,
                self.admin_tab_content,
            ], expand=True, spacing=0),
            expand=True,
        )
        self._select_admin_tab(0)
        log_event("MAIN", "ADMIN_TAB_SHELL_READY", db=self.db,
                  tab_count=len(self.admin_tab_labels), swipe_navigation=False)

        # =====================================================================
        # STATUS BAR
        # =====================================================================
        self.status_time_label = ft.Text(
            datetime.now().strftime("%H:%M:%S"),
            size=10, color=ft.Colors.GREY_700)

        status_bar = ft.Container(
            content=ft.Row(
                controls=[
                    ft.Text("Ready", size=10, color=ft.Colors.GREY_700),
                    ft.Container(expand=True),
                    self.status_time_label,
                ], spacing=8),
            padding=ft.Padding.symmetric(horizontal=10, vertical=4),
            bgcolor=ft.Colors.GREY_100,
            border=ft.Border(top=ft.BorderSide(1, ft.Colors.GREY_300)))

        # =====================================================================
        # ROOT
        # =====================================================================
        self.root = ft.Column(
            controls=[header, self.tabs_control, status_bar],
            spacing=0,
            expand=True)
        self._log_viewport_context("admin_shell_ready")

        try:
            self.page.run_task(self._clock_loop)
            self.page.run_task(self._auto_refresh_loop)
        except Exception as ex:
            print(f"[MAIN] run_task failed: {ex}")
            log_exception("MAIN", "BACKGROUND_TASK_START_FAILED", ex,
                          db=self.db)

        return self.root

    # =============================================================================
    # _clock_loop  (v2.5 — LEAF-ONLY update)
    # =============================================================================
    async def _clock_loop(self):
        """
        v2.5 CRITICAL FIX:
          Was: self.page.update() every 1 second → wiped every
          TextField's browser state across every tab.
          Now: leaf-only update on status_time_label.
        """
        if self._clock_running:
            return
        self._clock_running = True
        try:
            while True:
                try:
                    if self.status_time_label:
                        self.status_time_label.value = (
                            datetime.now().strftime("%H:%M:%S"))
                        # v2.5 — leaf-only update (was: self.page.update())
                        try:
                            self.status_time_label.update()
                        except Exception:
                            break
                except Exception:
                    break
                await asyncio.sleep(1)
        except Exception as ex:
            print(f"[CLOCK] stopped: {ex}")
        finally:
            self._clock_running = False

    # =============================================================================
    # _auto_refresh_loop  (v2.5 — relies on each tab's own typing guard)
    # =============================================================================
    async def _auto_refresh_loop(self):
        """
        v2.5: This loop calls refresh_all() every 30s. Each tab's
        refresh() has its own typing guard (v1.x + v3.x) so typing
        in any tab is protected.
        """
        if self._refresh_running:
            return
        self._refresh_running = True
        try:
            while True:
                await asyncio.sleep(30)
                try:
                    self.refresh_all()
                except Exception as ex:
                    print(f"[AUTO REFRESH] {ex}")
                    log_exception("MAIN", "AUTO_REFRESH_FAILED", ex,
                                  db=self.db)
        except Exception as ex:
            print(f"[AUTO REFRESH] stopped: {ex}")
            log_exception("MAIN", "AUTO_REFRESH_STOPPED", ex, db=self.db)
        finally:
            self._refresh_running = False

    def refresh_all(self):
        log_event("MAIN", "REFRESH_ALL_START", db=self.db)
        for name in ('dashboard_tab', 'travelers_tab', 'batches_tab',
                     'payments_tab', 'receipts_tab', 'invoices_tab',
                     'reports_tab', 'users_tab', 'frontpage_tab',
                     'backup_tab', 'data_admin_tab', 'system_test_tab'):
            tab = getattr(self, name, None)
            if tab is None:
                log_event("TAB", "TAB_REFRESH_SKIPPED_NOT_INITIALIZED",
                          db=self.db, tab=name)
                continue
            if not hasattr(tab, 'refresh'):
                log_event("TAB", "TAB_REFRESH_SKIPPED_NO_METHOD",
                          db=self.db, tab=name)
                continue
            if tab is not None and hasattr(tab, 'refresh'):
                try:
                    tab.refresh()
                    log_event("TAB", "TAB_REFRESH_SUCCESS", db=self.db,
                              tab=name)
                except Exception as ex:
                    print(f"[REFRESH {name}] {ex}")
                    log_exception("TAB", "TAB_REFRESH_FAILED", ex,
                                  db=self.db, tab=name)
        log_event("MAIN", "REFRESH_ALL_COMPLETE", db=self.db)

    def refresh_dashboard(self):
        self.refresh_all()

    def show_about(self):
        def close(ev):
            self.page.pop_dialog()
        dialog = ft.AlertDialog(
            title=ft.Text("About"),
            content=ft.Column(
                controls=[
                    ft.Text("Alhudha Haj Travel System",
                            size=16, weight=ft.FontWeight.BOLD),
                    ft.Text("Version 3.0.0 (Web)"),
                    ft.Text("© Alhudha Travel"),
                    ft.Divider(),
                    ft.Text(f"User: {self.current_user.get('full_name','')}",
                            size=12),
                    ft.Text(f"Role: {self.current_user.get('role','')}",
                            size=12),
                ],
                tight=True,
                spacing=8),
            actions=[
                ft.Button(content=ft.Text("Close"), on_click=close),
            ])
        self.page.show_dialog(dialog)

    # v2.5 — use show_dialog (leaf-safe)
    def _show_snack(self, message):
        try:
            self.page.show_dialog(
                ft.SnackBar(content=ft.Text(message)))
        except Exception as ex:
            print(f"[SNACK] {message} ({ex})")
