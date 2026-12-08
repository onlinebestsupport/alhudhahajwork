# =================================================================================
# core/data_admin_tab.py — Data Administration (SUPER_ADMIN ONLY)
# =================================================================================
# VERSION HISTORY
#   v3.1 — Synced backup counter to scan both standard and legacy folders.
#          Now counts all *.zip files exactly like BackupView.
# =================================================================================


# =================================================================================
# §1  MODULE HEADER & IMPORTS
# =================================================================================

import hashlib
import io
import os
import secrets
import shutil
import traceback
import zipfile
import asyncio
import tempfile
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import flet as ft
import pandas as pd

try:
    from core.helpers import (send_file_to_user, get_app_base_path,
                              responsive_dialog_size)
except ImportError:
    # §1.1 — Fallback if helper module missing (keeps UI usable)
    def send_file_to_user(page, path, label="Download"):
        return None
    def get_app_base_path():
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    def responsive_dialog_size(page, desktop_width, desktop_height,
                               **kwargs):
        return desktop_width, desktop_height

try:
    from core.runtime_logging import log_event, log_exception
except ImportError:
    def log_event(component, event, **kwargs):
        return None
    def log_exception(component, event, error, **kwargs):
        print(f"[ERROR][{component}][{event}] {error}", flush=True)


# §1.2 — Responsive breakpoint (px). Below this we stack the toolbar vertically.
MOBILE_BREAKPOINT = 700

# §1.3 — Document location is derived from the database/cloud-aware data root.
DOCUMENTS_ROOT = None
_CSV_UPLOAD_TOKENS = {}


def create_csv_upload_token(target_name, user_id=""):
    """Create a short-lived one-time browser-upload token for a CSV target."""
    safe_name = Path(str(target_name or "")).name
    if safe_name != target_name or not safe_name.lower().endswith(".csv"):
        raise ValueError("Invalid CSV target")
    token = secrets.token_urlsafe(32)
    _CSV_UPLOAD_TOKENS[token] = {
        "target_name": safe_name,
        "user_id": str(user_id or ""),
        "expires_at": time.time() + 600,
    }
    return token


def consume_csv_upload_token(token):
    """Consume and return a valid one-time upload token payload."""
    payload = _CSV_UPLOAD_TOKENS.pop(str(token or ""), None)
    if not payload or payload["expires_at"] < time.time():
        return None
    return payload


def peek_csv_upload_token(token):
    """Read a valid upload token without consuming its one-time grant."""
    payload = _CSV_UPLOAD_TOKENS.get(str(token or ""))
    if not payload or payload["expires_at"] < time.time():
        if payload:
            _CSV_UPLOAD_TOKENS.pop(str(token or ""), None)
        return None
    return payload


# =================================================================================
# §2  MODULE-LEVEL HELPERS
# =================================================================================

# ---------------------------------------------------------------------------------
# §2.1  _safe_str — normalise any value to a trimmed string
# ---------------------------------------------------------------------------------
def _safe_str(v):
    """Return a clean str for a value; treats NaN/None/null/nat as ''."""
    if v is None:
        return ""
    if isinstance(v, float) and v != v:  # NaN check
        return ""
    try:
        s = str(v).strip()
    except Exception:
        return ""
    if s.lower() in ("nan", "none", "nat", "null"):
        return ""
    return s


# ---------------------------------------------------------------------------------
# §2.2  _human_size — bytes → human-readable string
# ---------------------------------------------------------------------------------
def _human_size(n):
    """Convert byte count to '123 B' / '1.2 KB' / '3.45 MB' / '1.23 GB'."""
    try:
        n = float(n)
    except Exception:
        return "?"
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n/1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n/(1024*1024):.2f} MB"
    return f"{n/(1024*1024*1024):.2f} GB"


def _sha256_bytes(data):
    """Return a short content fingerprint safe for runtime diagnostics."""
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------
# §2.3  _dir_size — total bytes + file count for a directory tree
# ---------------------------------------------------------------------------------
def _dir_size(root: Path):
    """Return (bytes, file_count) for all files under root."""
    total = 0
    count = 0
    try:
        for f in root.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                    count += 1
                except Exception:
                    pass
    except Exception:
        pass
    return total, count


# =================================================================================
# §3  class DataAdminTab  (super_admin only)
# =================================================================================
class DataAdminTab:

    # -----------------------------------------------------------------------------
    # §3.1  __init__ — constructor + role gate
    # -----------------------------------------------------------------------------
    def __init__(self, page, db, current_user):
        self.page_ref = page
        self.db = db
        self.current_user = current_user or {}
        configured_data_dir = getattr(db, "data_dir", None)
        self.data_dir = Path(
            configured_data_dir or (Path(get_app_base_path()) / "data")
        ).resolve()
        self.documents_dir = (self.data_dir / "documents").resolve()

        # UI handles filled by setup_ui()
        self.stats_labels = {}          # CSV stats
        self.cards_container = None     # Column of CSV cards
        self.status_label = None        # bottom-line status
        self.root = None                # top-level Container

        # ---- Documents section handles ----
        self.docs_stats_labels = {}     # {"folders": Text, "files": Text, "size": Text}
        self.docs_folders_container = None
        self.docs_backups_container = None

        # File picker plumbing
        self.file_picker = ft.FilePicker()
        self._picker_registered = False
        self._pending_upload_table = None   # single CSV upload target

        # Role check
        role = _safe_str(self.current_user.get("role", "")).lower()
        if role != "super_admin":
            print(f"[DATA-ADMIN] ⛔ Access denied (role={role})")
            self.root = self._access_denied_ui()
            return

        try:
            self.setup_ui()
        except Exception as e:
            print(f"[DATA-ADMIN] setup_ui FAILED: {e}")
            traceback.print_exc()
            self.root = self._error_ui(e)
            return

        try:
            self.refresh()
        except Exception as e:
            print(f"[DATA-ADMIN] refresh FAILED: {e}")
            traceback.print_exc()

    # -----------------------------------------------------------------------------
    # §3.2  build
    # -----------------------------------------------------------------------------
    def build(self):
        return self.root

    # -----------------------------------------------------------------------------
    # §3.3  _is_narrow
    # -----------------------------------------------------------------------------
    def _is_narrow(self):
        try:
            w = self.page_ref.width
            if w is None:
                w = getattr(self.page_ref.window, "width", None)
            return (w or 1200) < MOBILE_BREAKPOINT
        except Exception:
            return False

    # -----------------------------------------------------------------------------
    # §3.4  _access_denied_ui
    # -----------------------------------------------------------------------------
    def _access_denied_ui(self):
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.LOCK, size=64, color=ft.Colors.RED_400),
                ft.Text("Access Denied", size=22,
                        weight=ft.FontWeight.BOLD,
                        color=ft.Colors.RED_700),
                ft.Text(
                    "Only super administrators can access "
                    "Data Administration.\n"
                    "Contact your administrator if you believe "
                    "this is a mistake.",
                    size=12, color=ft.Colors.GREY_600,
                    text_align=ft.TextAlign.CENTER),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER,
               spacing=12),
            padding=60, alignment=ft.Alignment.CENTER,
            bgcolor="#fef2f2", border_radius=12,
            border=ft.Border.all(1, "#fecaca"),
            expand=True)

    # -----------------------------------------------------------------------------
    # §3.5  _error_ui
    # -----------------------------------------------------------------------------
    def _error_ui(self, exc):
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.WARNING_AMBER, size=48,
                        color=ft.Colors.ORANGE_600),
                ft.Text("Data Administration failed to load", size=18,
                        weight=ft.FontWeight.BOLD),
                ft.Text(str(exc), size=12,
                        color=ft.Colors.RED_500, selectable=True),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER,
               spacing=10),
            padding=40, bgcolor="#fef3c7", border_radius=12,
            alignment=ft.Alignment.CENTER, expand=True)

    # =============================================================================
    # §3.6  setup_ui (Custom Tab Implementation to avoid Flet bugs)
    # =============================================================================
    def setup_ui(self):
        narrow = self._is_narrow()

        # ---- §3.6.1  Header banner ----
        header = ft.Container(
            content=ft.Row([
                ft.Text("🗄️", size=22 if narrow else 26),
                ft.Column([
                    ft.Text("Data Administration",
                            size=14 if narrow else 16,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.WHITE),
                    ft.Text("Direct access to your database files",
                            size=9 if narrow else 10,
                            color=ft.Colors.BLUE_100,
                            max_lines=1,
                            overflow=ft.TextOverflow.ELLIPSIS),
                ], spacing=2, expand=True),
                ft.Container(
                    content=ft.Text("SUPER ADMIN",
                                    size=9, color=ft.Colors.WHITE,
                                    weight=ft.FontWeight.BOLD),
                    padding=ft.Padding.symmetric(horizontal=8, vertical=4),
                    bgcolor="#dc2626",
                    border_radius=6),
            ], spacing=8 if narrow else 12),
            padding=ft.Padding.symmetric(
                horizontal=12 if narrow else 22,
                vertical=10 if narrow else 14),
            gradient=ft.LinearGradient(
                begin=ft.Alignment.CENTER_LEFT,
                end=ft.Alignment.CENTER_RIGHT,
                colors=["#7f1d1d", "#b91c1c", "#dc2626"]),
            border_radius=12)

        # =====================================================================
        # TAB 1: DATABASE TABLES (CSV)
        # =====================================================================
        
        # ---- Stats cards row ----
        stat_specs = [
            ("tables",  "📄", "Tables",     "#2563eb"),
            ("rows",    "📊", "Total Rows", "#059669"),
            ("size",    "💾", "DB Size",    "#7c3aed"),
            ("backups", "📦", "Full Backups", "#d97706"),
        ]
        stat_cards = []
        for key, icon, label, color in stat_specs:
            value = ft.Text("0", size=16 if narrow else 18,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.WHITE)
            self.stats_labels[key] = value
            stat_cards.append(ft.Container(
                content=ft.Column([
                    ft.Row([
                        ft.Text(icon, size=14),
                        ft.Text(label, size=10,
                                color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=4),
                    value,
                ], spacing=2,
                   horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                padding=10, bgcolor=color, border_radius=10, height=64,
                col={"xs": 6, "sm": 6, "md": 3}))

        csv_stats_row = ft.ResponsiveRow(stat_cards, spacing=6, run_spacing=6)

        # ---- Toolbar ----
        def _btn(label, icon, color, handler, expand=False):
            return ft.Button(
                content=ft.Row([
                    ft.Icon(icon, size=16, color=ft.Colors.WHITE),
                    ft.Text(label, size=11,
                            color=ft.Colors.WHITE,
                            weight=ft.FontWeight.BOLD),
                ], spacing=6, tight=True,
                   alignment=ft.MainAxisAlignment.CENTER),
                on_click=handler,
                height=42,
                bgcolor=color,
                expand=expand)

        reset_log_btn = _btn(
            "Reset Activity Log", ft.Icons.DELETE_SWEEP,
            "#991b1b", self.reset_activity_log_confirm, expand=narrow)

        import_all_btn = _btn(
            "Import All (Local Files)", ft.Icons.CLOUD_UPLOAD,
            "#7c3aed", self.import_all_files, expand=narrow)

        if narrow:
            csv_toolbar_inner = ft.Column([
                import_all_btn,
                _btn("Export All (ZIP)", ft.Icons.DOWNLOAD,
                     "#0891b2", self.export_all_zip, expand=True),
                _btn("Create Backup Now", ft.Icons.SAVE,
                     "#059669", self.create_backup, expand=True),
                _btn("Refresh List", ft.Icons.REFRESH,
                     "#2563eb", self.refresh, expand=True),
                reset_log_btn,
            ], spacing=8)
        else:
            csv_toolbar_inner = ft.Column([
                ft.Row([
                    import_all_btn,
                    _btn("Export All (ZIP)", ft.Icons.DOWNLOAD,
                         "#0891b2", self.export_all_zip),
                    _btn("Create Backup Now", ft.Icons.SAVE,
                         "#059669", self.create_backup),
                    _btn("Refresh List", ft.Icons.REFRESH,
                         "#2563eb", self.refresh),
                ], spacing=8),
                ft.Row([
                    reset_log_btn,
                ], spacing=8),
            ], spacing=8)

        csv_toolbar = ft.Container(
            content=csv_toolbar_inner,
            padding=10,
            bgcolor=ft.Colors.WHITE,
            border_radius=12,
            border=ft.Border.all(1, "#e2e8f0"))

        # ---- Container for CSV cards ----
        self.cards_container = ft.Column(spacing=8)
        self.csv_backups_container = ft.Column(spacing=4)

        # ---- Tab 1 Assembly ----
        tab1_content = ft.Column(
            controls=[
                csv_stats_row,
                csv_toolbar,
                ft.Container(
                    content=ft.Column([
                        ft.Row([
                            ft.Text("📋", size=14),
                            ft.Text("Database Tables",
                                    size=13,
                                    weight=ft.FontWeight.BOLD,
                                    color="#1e40af"),
                        ], spacing=6),
                        ft.Text(
                            "Each card below represents one CSV "
                            f"file in {self.data_dir}. Download to view "
                            "in Excel, or upload to replace.",
                            size=10, color=ft.Colors.GREY_600,
                            italic=True),
                        self.cards_container,
                        ft.Divider(height=1, color="#e2e8f0"),
                        ft.Row([
                            ft.Text("💾", size=14),
                            ft.Text("Latest 10 CSV replacement backups",
                                    size=13, weight=ft.FontWeight.BOLD,
                                    color="#92400e"),
                        ], spacing=6),
                        ft.Text(
                            "The newest ten pre-upload/pre-import files are "
                            "listed below. Older backups remain available and "
                            "are not deleted automatically.",
                            size=10, color=ft.Colors.GREY_600,
                            italic=True),
                        self.csv_backups_container,
                    ], spacing=8),
                    padding=12, bgcolor=ft.Colors.WHITE,
                    border_radius=12,
                    border=ft.Border.all(1, "#e2e8f0")),
            ],
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            expand=True
        )

        # =====================================================================
        # TAB 2: TRAVELER DOCUMENTS
        # =====================================================================
        documents_section = self._build_documents_section()

        tab2_content = ft.Column(
            controls=[
                documents_section
            ],
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            expand=True
        )

        # =====================================================================
        # CUSTOM TAB NAVIGATION (Replaces crashing ft.Tabs)
        # =====================================================================
        self.tab_content_container = ft.Container(content=tab1_content, expand=True)

        # Define tab switching logic
        def _switch_tab(index):
            if index == 0:
                self.tab_content_container.content = tab1_content
                btn_db.style = ft.ButtonStyle(bgcolor="#e2e8f0", color="#0f172a")
                btn_docs.style = ft.ButtonStyle(color=ft.Colors.GREY_600)
            else:
                self.tab_content_container.content = tab2_content
                btn_docs.style = ft.ButtonStyle(bgcolor="#e2e8f0", color="#0f172a")
                btn_db.style = ft.ButtonStyle(color=ft.Colors.GREY_600)
            self._safe_update()

        # Tab Buttons
        btn_db = ft.TextButton(
            content=ft.Row([ft.Icon(ft.Icons.TABLE_CHART), ft.Text("Database Tables")]),
            on_click=lambda e: _switch_tab(0),
            style=ft.ButtonStyle(bgcolor="#e2e8f0", color="#0f172a", shape=ft.RoundedRectangleBorder(radius=8))
        )
        btn_docs = ft.TextButton(
            content=ft.Row([ft.Icon(ft.Icons.FOLDER_SHARED), ft.Text("Traveler Documents")]),
            on_click=lambda e: _switch_tab(1),
            style=ft.ButtonStyle(color=ft.Colors.GREY_600, shape=ft.RoundedRectangleBorder(radius=8))
        )

        tab_nav = ft.Row(
            controls=[btn_db, btn_docs],
            spacing=10
        )

        # ---- Status label ----
        self.status_label = ft.Text("Ready.", size=10,
                                    color=ft.Colors.GREY_600, italic=True)

        self.root = ft.Container(
            content=ft.Column(
                controls=[
                    header,
                    ft.Container(height=4),
                    tab_nav,
                    ft.Divider(height=1, color="#e2e8f0"),
                    self.tab_content_container,
                    self.status_label,
                ],
                spacing=10, expand=True,
            ),
            padding=10, bgcolor="#f0f2f5", expand=True,
        )

        # ---- Register picker ----
        self._register_picker()

    # -----------------------------------------------------------------------------
    # §3.7  _register_picker
    # -----------------------------------------------------------------------------
    def _register_picker(self):
        if self._picker_registered:
            return
        try:
            if hasattr(self.page_ref, "services"):
                if self.file_picker not in self.page_ref.services:
                    self.page_ref.services.append(self.file_picker)
                    self._picker_registered = True
                    print("[DATA-ADMIN] FilePicker registered ✅")
            else:
                if self.file_picker not in self.page_ref.overlay:
                    self.page_ref.overlay.append(self.file_picker)
                    self._picker_registered = True
                    print("[DATA-ADMIN] FilePicker registered via overlay ✅")
            try:
                self.page_ref.update()
            except Exception:
                pass
        except Exception as ex:
            print(f"[DATA-ADMIN] picker registration failed: {ex}")

    # =============================================================================
    # §3.8  refresh — scan CSVs + documents
    # =============================================================================
    def refresh(self, e=None):
        log_event("DATA_ADMIN", "CSV_REFRESH_START", db=self.db,
                  data_dir=str(self.data_dir))
        try:
            # ---- CSVs ----
            self.cards_container.controls.clear()

            csvs = sorted(self.data_dir.glob("*.csv"))
            total_rows = 0
            total_size = 0
            table_rows = {}
            travelers_fingerprint = None

            for csv_file in csvs:
                try:
                    df = pd.read_csv(csv_file, nrows=0)
                    col_names = list(df.columns)
                    with open(csv_file, "r", encoding="utf-8") as fh:
                        row_count = max(0, sum(1 for _ in fh) - 1)
                    size = csv_file.stat().st_size
                    mtime = datetime.fromtimestamp(
                        csv_file.stat().st_mtime)
                    total_rows += row_count
                    total_size += size
                    table_rows[csv_file.name] = row_count
                    if csv_file.name == "travelers.csv":
                        travelers_frame = pd.read_csv(csv_file)
                        travelers_fingerprint = _sha256_bytes(
                            travelers_frame.to_csv(index=False).encode(
                                "utf-8-sig"))

                    self.cards_container.controls.append(
                        self._build_table_card(
                            csv_file.name, row_count, size,
                            col_names, mtime))
                except Exception as ex:
                    log_exception(
                        "DATA_ADMIN", "CSV_REFRESH_FILE_FAILED", ex,
                        db=self.db, csv_name=csv_file.name,
                        csv_path=str(csv_file))

            backup_count = 0
            try:
                # Scan both standard and legacy directories, just like BackupView
                scan_dirs = [
                    self.data_dir / "backups",
                    self.data_dir.parent / "backups"
                ]
                for d in scan_dirs:
                    if d.exists():
                        backup_count += len(list(d.glob("*.zip")))
            except Exception:
                pass

            self.stats_labels["tables"].value = str(len(csvs))
            self.stats_labels["rows"].value = str(total_rows)
            self.stats_labels["size"].value = _human_size(total_size)
            self.stats_labels["backups"].value = str(backup_count)
            csv_backup_count = self._refresh_csv_replacement_backups()

            # ---- Documents ----
            self._documents_refresh()

            self._show_status(
                f"✅ Loaded {len(csvs)} tables, "
                f"{total_rows} rows, {backup_count} full backups, "
                f"{csv_backup_count} CSV replacement backups",
                ft.Colors.GREEN_700)

            self._safe_update()
            log_event(
                "DATA_ADMIN", "CSV_REFRESH_SUCCESS", db=self.db,
                data_dir=str(self.data_dir), table_count=len(csvs),
                total_rows=total_rows, total_size=total_size,
                backup_count=backup_count, table_rows=table_rows,
                full_backup_zip_count=backup_count,
                csv_replacement_backup_count=csv_backup_count,
                travelers_row_count=table_rows.get("travelers.csv"),
                travelers_fingerprint=travelers_fingerprint)
            self._log_database_correlation(
                source="CSV_REFRESH", data_admin_table_rows=table_rows,
                csv_replacement_backup_count=csv_backup_count,
                full_backup_zip_count=backup_count)
        except Exception as ex:
            log_exception(
                "DATA_ADMIN", "CSV_REFRESH_FAILED", ex, db=self.db,
                data_dir=str(self.data_dir))
            self._show_status(f"❌ Refresh failed: {ex}",
                              ft.Colors.RED_500)

    # =============================================================================
    # §3.8b  _log_database_correlation — compare loaded state with CSV cards
    # =============================================================================
    def _log_database_correlation(self, source, data_admin_table_rows=None,
                                  target_name=None,
                                  csv_replacement_backup_count=None,
                                  full_backup_zip_count=None):
        """Log the loaded database counts beside the Data Admin counts."""
        try:
            known_tables = (
                "users", "travelers", "batches", "payments", "invoices",
                "receipts", "activity_log", "backup_history",
                "company_settings")
            loaded_rows = {}
            for table in known_tables:
                frame = getattr(self.db, table, None)
                if frame is not None:
                    loaded_rows[f"{table}.csv"] = len(frame)
            admin_rows = dict(data_admin_table_rows or {})
            comparable = {
                name: {"database": loaded_rows.get(name),
                       "data_admin": admin_rows.get(name)}
                for name in sorted(set(loaded_rows) & set(admin_rows))
            }
            mismatches = {
                name: values for name, values in comparable.items()
                if values["database"] != values["data_admin"]
            }
            backup_dir = self.data_dir / "backups"
            replacement_files = []
            if backup_dir.exists():
                for pattern in ("*.pre-upload.bak", "*.pre-import.bak"):
                    replacement_files.extend(backup_dir.glob(pattern))
            if full_backup_zip_count is None:
                full_backup_zip_count = len(list(backup_dir.glob("*.zip"))) \
                    if backup_dir.exists() else 0
            if csv_replacement_backup_count is None:
                csv_replacement_backup_count = len(replacement_files)
            log_event(
                "DATA_ADMIN", "DATABASE_STATE_CORRELATION", db=self.db,
                source=source, target_name=target_name,
                data_dir=str(self.data_dir),
                loaded_table_rows=loaded_rows,
                data_admin_table_rows=admin_rows,
                loaded_total_rows=sum(loaded_rows.values()),
                data_admin_total_rows=sum(admin_rows.values()),
                comparable_table_count=len(comparable),
                mismatch_count=len(mismatches), mismatches=mismatches,
                full_backup_zip_count=full_backup_zip_count,
                csv_replacement_backup_count=csv_replacement_backup_count,
                total_backup_artifacts=(full_backup_zip_count +
                                        csv_replacement_backup_count))
            return mismatches
        except Exception as ex:
            log_exception(
                "DATA_ADMIN", "DATABASE_STATE_CORRELATION_FAILED", ex,
                db=self.db, source=source, data_dir=str(self.data_dir))
            return {"_error": str(ex)}

    # =============================================================================
    # §3.8a  _refresh_csv_replacement_backups — show latest ten, retain all
    # =============================================================================
    def _refresh_csv_replacement_backups(self):
        """Render the newest ten CSV replacement backups without deleting any."""
        container = getattr(self, "csv_backups_container", None)
        if container is None:
            return 0
        container.controls.clear()
        backup_dir = self.data_dir / "backups"
        backups = []
        try:
            if backup_dir.exists():
                for pattern in ("*.pre-upload.bak", "*.pre-import.bak"):
                    for path in backup_dir.glob(pattern):
                        try:
                            stat = path.stat()
                            backups.append((stat.st_mtime, path, stat.st_size))
                        except OSError as ex:
                            log_exception(
                                "DATA_ADMIN", "CSV_BACKUP_STAT_FAILED", ex,
                                db=self.db, backup_path=str(path))
            backups.sort(key=lambda item: item[0], reverse=True)
            for mtime, path, size in backups[:10]:
                timestamp = datetime.fromtimestamp(mtime).strftime(
                    "%Y-%m-%d %H:%M")
                container.controls.append(
                    ft.Container(
                        content=ft.Row([
                            ft.Text(path.name, size=10, expand=True,
                                    max_lines=1,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                            ft.Text(
                                f"{timestamp} · {_human_size(size)}", size=9,
                                color=ft.Colors.GREY_600),
                        ], spacing=6),
                        padding=ft.Padding.symmetric(horizontal=8, vertical=5),
                        bgcolor="#fffbeb",
                        border=ft.Border.all(1, "#fde68a"),
                        border_radius=6))
            if not backups:
                container.controls.append(
                    ft.Text("No CSV replacement backups yet.", size=10,
                            color=ft.Colors.GREY_600, italic=True))
            log_event(
                "DATA_ADMIN", "CSV_BACKUP_LIST_REFRESHED", db=self.db,
                backup_dir=str(backup_dir), total_count=len(backups),
                displayed_count=min(10, len(backups)))
            return len(backups)
        except Exception as ex:
            log_exception(
                "DATA_ADMIN", "CSV_BACKUP_LIST_REFRESH_FAILED", ex,
                db=self.db, backup_dir=str(backup_dir))
            container.controls.append(
                ft.Text("Unable to list CSV replacement backups.", size=10,
                        color=ft.Colors.RED_600))
            return 0

    # =============================================================================
    # §3.9  _build_table_card
    # =============================================================================
    def _build_table_card(self, name, rows, size, cols, mtime):
        narrow = self._is_narrow()

        chips = []
        for c in cols[:8]:
            chips.append(
                ft.Container(
                    content=ft.Text(str(c), size=9, color="#1e40af",
                                    weight=ft.FontWeight.BOLD),
                    padding=ft.Padding.symmetric(
                        horizontal=6, vertical=2),
                    bgcolor="#dbeafe", border_radius=6))
        if len(cols) > 8:
            chips.append(
                ft.Container(
                    content=ft.Text(f"+{len(cols)-8} more", size=9,
                                    color=ft.Colors.GREY_600),
                    padding=ft.Padding.symmetric(
                        horizontal=6, vertical=2),
                    bgcolor="#f1f5f9", border_radius=6))
        chip_row = ft.Row(chips, spacing=4)

        def _download(e, _n=name):   self._download_csv(_n)
        def _upload(e, _n=name):     self._upload_csv(_n)
        def _preview(e, _n=name):    self._preview_csv(_n)

        actions_row = ft.Row([
            ft.TextButton(
                content=ft.Row([
                    ft.Icon(ft.Icons.VISIBILITY, size=14, color="#0f172a"),
                    ft.Text("Preview", size=11, color="#0f172a"),
                ], spacing=4, tight=True),
                on_click=_preview),
            ft.TextButton(
                content=ft.Row([
                    ft.Icon(ft.Icons.DOWNLOAD, size=14, color="#0891b2"),
                    ft.Text("Download", size=11, color="#0891b2"),
                ], spacing=4, tight=True),
                on_click=_download),
            ft.TextButton(
                content=ft.Row([
                    ft.Icon(ft.Icons.UPLOAD, size=14, color="#dc2626"),
                    ft.Text("Upload Replace", size=11, color="#dc2626"),
                ], spacing=4, tight=True),
                on_click=_upload),
        ], spacing=0, alignment=ft.MainAxisAlignment.END)

        return ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text(name, size=12,
                            weight=ft.FontWeight.BOLD,
                            color="#0f172a", expand=True,
                            max_lines=1,
                            overflow=ft.TextOverflow.ELLIPSIS),
                    ft.Container(
                        content=ft.Text(f"{rows} rows", size=9,
                                        color=ft.Colors.WHITE,
                                        weight=ft.FontWeight.BOLD),
                        padding=ft.Padding.symmetric(
                            horizontal=6, vertical=2),
                        bgcolor="#2563eb", border_radius=8),
                    ft.Container(
                        content=ft.Text(_human_size(size), size=9,
                                        color=ft.Colors.GREY_700),
                        padding=ft.Padding.symmetric(
                            horizontal=6, vertical=2),
                        bgcolor="#f1f5f9", border_radius=8),
                ], spacing=6),
                ft.Text(f"🕒 {mtime.strftime('%Y-%m-%d %H:%M')}  ·  "
                        f"🧮 {len(cols)} columns",
                        size=9, color=ft.Colors.GREY_600),
                chip_row,
                actions_row,
            ], spacing=6),
            padding=12, bgcolor="#f8fafc",
            border=ft.Border.all(1, "#e2e8f0"),
            border_radius=10)

    # =============================================================================
    # §3.10  reset_activity_log_confirm
    # =============================================================================
    def reset_activity_log_confirm(self, e=None):
        log_path = self.data_dir / "activity_log.csv"

        if not log_path.exists():
            self._snack("⚠️ activity_log.csv not found",
                        ft.Colors.ORANGE_700)
            return

        try:
            with open(log_path, "r", encoding="utf-8") as fh:
                current_rows = max(0, sum(1 for _ in fh) - 1)
        except Exception:
            current_rows = 0

        header_line = ""
        try:
            with open(log_path, "r", encoding="utf-8") as fh:
                header_line = fh.readline().strip()
        except Exception:
            pass

        def do_reset(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass
            try:
                backup_dir = self.data_dir / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup_path = backup_dir / f"activity_log.{stamp}.pre-reset.bak"
                shutil.copy2(log_path, backup_path)
                print(f"[DATA-ADMIN] activity log backup: {backup_path}")

                if header_line:
                    with open(log_path, "w", encoding="utf-8") as fh:
                        fh.write(header_line + "\n")
                else:
                    with open(log_path, "w", encoding="utf-8") as fh:
                        fh.write("timestamp,user_id,action,details\n")

                try:
                    if hasattr(self.db, "reload_activity_log"):
                        self.db.reload_activity_log()
                    elif hasattr(self.db, "reload_all"):
                        self.db.reload_all()
                except Exception:
                    pass

                self.refresh()
                self._snack(
                    f"✅ Activity log cleared — "
                    f"{current_rows} rows removed.\n"
                    f"Backup saved: {backup_path.name}",
                    ft.Colors.GREEN_700)

                try:
                    self.db.log_activity(
                        self.current_user.get("id"),
                        "reset_activity_log",
                        f"Cleared {current_rows} activity log rows")
                except Exception:
                    pass
            except Exception as ex:
                print(f"[DATA-ADMIN] reset log error: {ex}")
                traceback.print_exc()
                self._snack(f"❌ Reset failed: {ex}", ft.Colors.RED_500)

        def cancel(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Row([
                ft.Icon(ft.Icons.WARNING_AMBER, size=24, color="#dc2626"),
                ft.Text("Reset Activity Log?",
                        weight=ft.FontWeight.BOLD, size=15),
            ], spacing=8),
            content=ft.Column([
                ft.Text("This will permanently delete ALL "
                        "activity log entries.", size=12),
                ft.Container(height=8),
                ft.Container(
                    content=ft.Column([
                        ft.Text(f"📊 Current entries:  {current_rows}",
                                size=11, weight=ft.FontWeight.BOLD,
                                color="#991b1b"),
                        ft.Text("📁 File:  activity_log.csv",
                                size=11, color="#991b1b"),
                        ft.Text("💾 Backup:  will be saved to "
                                f"{self.data_dir / 'backups'}",
                                size=11, color="#991b1b"),
                    ], spacing=4),
                    padding=10, bgcolor="#fee2e2", border_radius=6,
                    border=ft.Border.all(1, "#fecaca")),
                ft.Container(height=8),
                ft.Text("⚠️ A timestamped backup of the current log "
                        "will be created BEFORE the reset. "
                        "You can restore it from the Backups folder "
                        "if needed.",
                        size=10, color=ft.Colors.GREY_600, italic=True),
            ], spacing=6, tight=True),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=cancel),
                ft.Button(
                    content=ft.Row([
                        ft.Icon(ft.Icons.DELETE_SWEEP, size=16,
                                color=ft.Colors.WHITE),
                        ft.Text("Reset Now", color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=6, tight=True),
                    on_click=do_reset,
                    bgcolor="#dc2626"),
            ])
        self.page_ref.show_dialog(dlg)

    # =============================================================================
    # §3.11  import_all_files
    # =============================================================================
    def import_all_files(self, e=None):
        async def _pick():
            try:
                files = await self.file_picker.pick_files(
                    allow_multiple=True,
                    with_data=True,
                    allowed_extensions=["csv"],
                )
                if not files:
                    self._snack("⚠️ No files selected",
                                ft.Colors.ORANGE_700)
                    return
                self._do_bulk_import(files)
            except Exception as ex:
                print(f"[DATA-ADMIN] bulk picker error: {ex}")
                traceback.print_exc()
                self._snack(f"❌ File picker error: {ex}",
                            ft.Colors.RED_500)

        try:
            self.page_ref.run_task(_pick)
        except Exception as ex:
            print(f"[DATA-ADMIN] run_task failed: {ex}")
            self._snack(f"⚠️ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.12  _do_bulk_import
    # =============================================================================
    def _do_bulk_import(self, files):
        existing = {p.name.lower(): p for p in self.data_dir.glob("*.csv")}

        plan = []
        for f in files:
            fname = getattr(f, "name", "") or ""
            base = Path(fname).name
            if not base.lower().endswith(".csv"):
                plan.append({"file": f, "base": base,
                             "target": None, "status": "non-csv"})
                continue
            target = self.data_dir / base
            if base.lower() in existing:
                plan.append({"file": f, "base": base,
                             "target": target, "status": "replace"})
            else:
                plan.append({"file": f, "base": base,
                             "target": target, "status": "new"})

        if not plan:
            self._snack("⚠️ No usable files", ft.Colors.ORANGE_700)
            return

        replaces = [p for p in plan if p["status"] == "replace"]
        news     = [p for p in plan if p["status"] == "new"]
        skipped  = [p for p in plan if p["status"] == "non-csv"]

        def _row_count(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    return max(0, sum(1 for _ in fh) - 1)
            except Exception:
                return "?"

        replace_rows = [
            ft.Row([
                ft.Icon(ft.Icons.SWAP_HORIZ, size=12, color="#dc2626"),
                ft.Text(p["base"], size=10, expand=True,
                        max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text(f"{_row_count(p['target'])} rows",
                        size=9, color=ft.Colors.GREY_600),
            ], spacing=6) for p in replaces[:30]
        ]
        new_rows = [
            ft.Row([
                ft.Icon(ft.Icons.ADD_CIRCLE, size=12, color="#059669"),
                ft.Text(p["base"], size=10, expand=True,
                        max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text("new", size=9, color="#059669",
                        weight=ft.FontWeight.BOLD),
            ], spacing=6) for p in news[:30]
        ]
        skip_rows = [
            ft.Row([
                ft.Icon(ft.Icons.BLOCK, size=12, color=ft.Colors.GREY_500),
                ft.Text(p["base"] or "(unnamed)", size=10,
                        color=ft.Colors.GREY_500, expand=True,
                        max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS),
            ], spacing=6) for p in skipped[:10]
        ]

        def do_import(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass
            self._execute_bulk_import(plan)

        def cancel(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass

        blocks = [
            ft.Text(f"Selected {len(plan)} file(s) from local system.",
                    size=12, weight=ft.FontWeight.BOLD),
            ft.Container(height=6),
        ]
        if replaces:
            blocks.append(ft.Container(
                content=ft.Column([
                    ft.Text(f"🔁 Will REPLACE ({len(replaces)}):",
                            size=11, weight=ft.FontWeight.BOLD,
                            color="#991b1b"),
                    *replace_rows,
                ], spacing=3),
                padding=10, bgcolor="#fee2e2", border_radius=6,
                border=ft.Border.all(1, "#fecaca")))
            blocks.append(ft.Container(height=6))
        if news:
            blocks.append(ft.Container(
                content=ft.Column([
                    ft.Text(f"➕ New tables ({len(news)}):",
                            size=11, weight=ft.FontWeight.BOLD,
                            color="#065f46"),
                    *new_rows,
                ], spacing=3),
                padding=10, bgcolor="#d1fae5", border_radius=6,
                border=ft.Border.all(1, "#a7f3d0")))
            blocks.append(ft.Container(height=6))
        if skipped:
            blocks.append(ft.Container(
                content=ft.Column([
                    ft.Text(f"⏭️ Skipped ({len(skipped)}):",
                            size=11, weight=ft.FontWeight.BOLD,
                            color=ft.Colors.GREY_600),
                    *skip_rows,
                ], spacing=3),
                padding=10, bgcolor="#f1f5f9", border_radius=6))
            blocks.append(ft.Container(height=6))

        blocks.append(ft.Text(
            "⚠️ A timestamped backup of each replaced file will be "
            f"saved to {self.data_dir / 'backups'} before overwrite.",
            size=10, italic=True, color=ft.Colors.GREY_600))

        dlg_w, dlg_h = responsive_dialog_size(self.page_ref, 520, 460)
        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Row([
                ft.Icon(ft.Icons.UPLOAD_FILE, size=22, color="#2563eb"),
                ft.Text("Import All — Confirm",
                        weight=ft.FontWeight.BOLD, size=15),
            ], spacing=8),
            content=ft.Container(
                content=ft.Column(blocks, spacing=4,
                                  scroll=ft.ScrollMode.AUTO),
                width=dlg_w, height=dlg_h, padding=4),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=cancel),
                ft.Button(
                    content=ft.Row([
                        ft.Icon(ft.Icons.CLOUD_UPLOAD, size=16,
                                color=ft.Colors.WHITE),
                        ft.Text("Import All Now", color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=6, tight=True),
                    on_click=do_import,
                    bgcolor="#2563eb"),
            ])
        self.page_ref.show_dialog(dlg)

    # =============================================================================
    # §3.13  _execute_bulk_import
    # =============================================================================
    def _execute_bulk_import(self, plan):
        backup_dir = self.data_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        imported, failed = [], []
        skipped = 0

        for p in plan:
            if p["status"] == "non-csv":
                skipped += 1
                continue
            try:
                f = p["file"]
                data = getattr(f, "bytes", None)
                if not data:
                    src = getattr(f, "path", None)
                    if src and os.path.exists(src):
                        with open(src, "rb") as fh:
                            data = fh.read()
                if not data:
                    failed.append((p["base"], "empty file"))
                    continue

                new_df = pd.read_csv(io.BytesIO(data))
                target = p["target"]

                if p["status"] == "replace":
                    try:
                        old_cols = list(
                            pd.read_csv(target, nrows=0).columns)
                        new_cols = list(new_df.columns)
                        missing = [c for c in old_cols
                                   if c not in new_cols]
                        if missing:
                            failed.append((
                                p["base"],
                                f"missing cols: {', '.join(missing[:3])}"))
                            continue
                        new_df = new_df.reindex(columns=old_cols)
                    except Exception as e:
                        print(f"[DATA-ADMIN] col check skip "
                              f"{p['base']}: {e}")

                    shutil.copy2(
                        target,
                        backup_dir / f"{p['base']}.{stamp}.pre-import.bak")

                new_df.to_csv(target, index=False, encoding="utf-8-sig")
                imported.append((p["base"], len(new_df),
                                 "replaced" if p["status"] == "replace"
                                 else "created"))
            except Exception as ex:
                print(f"[DATA-ADMIN] import error {p.get('base')}: {ex}")
                failed.append((p.get("base", "?"), str(ex)))

        try:
            if hasattr(self.db, "reload_all"):
                self.db.reload_all()
            elif hasattr(self.db, "reload"):
                self.db.reload()
        except Exception:
            pass

        self.refresh()

        parts = []
        if imported: parts.append(f"✅ {len(imported)} imported")
        if failed:   parts.append(f"❌ {len(failed)} failed")
        if skipped:  parts.append(f"⏭️ {skipped} skipped")
        self._snack("  ·  ".join(parts) if parts else "Nothing imported",
                    ft.Colors.GREEN_700 if imported else ft.Colors.RED_500)

        if failed:
            fail_lines = [f"• {n}: {err}" for n, err in failed[:20]]
            self.page_ref.show_dialog(ft.AlertDialog(
                modal=True,
                title=ft.Text("⚠️ Some files failed"),
                content=ft.Text("\n".join(fail_lines), size=11,
                                selectable=True),
                actions=[ft.TextButton(
                    content=ft.Text("OK"),
                    on_click=lambda e: self.page_ref.pop_dialog())],
            ))

    # =============================================================================
    # §3.14  _download_csv
    # =============================================================================
    def _download_csv(self, name):
        try:
            path = self.data_dir / name
            if not path.exists():
                self._snack(f"⚠️ {name} not found")
                return
            url = send_file_to_user(self.page_ref, str(path), name)
            self._snack(f"⬇️ Downloading {name}", ft.Colors.BLUE_700)
            if url:
                try:
                    self.page_ref.launch_url(url)
                except Exception:
                    pass
        except Exception as ex:
            print(f"[DATA-ADMIN] download error: {ex}")
            self._snack(f"❌ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.15  export_all_zip
    # =============================================================================
    def export_all_zip(self, e=None):
        try:
            # Export archives are disposable runtime artifacts, not business
            # data. tempfile.gettempdir() is portable across Windows/macOS/
            # Linux and keeps Railway's persistent volume limited to /app/data.
            out_dir = Path(tempfile.gettempdir()) / "alhudha_exports"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bundle = out_dir / f"alhudha_full_db_{stamp}.zip"

            with zipfile.ZipFile(bundle, "w",
                                 zipfile.ZIP_DEFLATED) as z:
                for f in self.data_dir.glob("*.csv"):
                    z.write(f, arcname=f.name)
                for f in self.data_dir.glob("*.json"):
                    z.write(f, arcname=f.name)

            url = send_file_to_user(self.page_ref, str(bundle),
                                    "Full DB export")
            self._snack(f"✅ Export bundle: {bundle.name}",
                        ft.Colors.GREEN_700)
            if url:
                try:
                    self.page_ref.launch_url(url)
                except Exception:
                    pass
        except Exception as ex:
            print(f"[DATA-ADMIN] export error: {ex}")
            self._snack(f"❌ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.16  create_backup
    # =============================================================================
    def create_backup(self, e=None):
        try:
            if hasattr(self.db, "create_backup"):
                path = self.db.create_backup()
                self._snack(f"✅ Backup created: {Path(path).name}",
                            ft.Colors.GREEN_700)
                self.refresh()
            else:
                self._snack("⚠️ db.create_backup() not available",
                            ft.Colors.ORANGE_700)
        except Exception as ex:
            print(f"[DATA-ADMIN] backup error: {ex}")
            self._snack(f"❌ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.17  _preview_csv — Loads FULL CSV with a ListView scrollbar
    # =============================================================================
    def _preview_csv(self, name):
        try:
            path = self.data_dir / name
            if not path.exists():
                self._snack(f"⚠️ {name} not found")
                return

            df = pd.read_csv(path)
            total_rows = len(df)

            header_text = " | ".join(str(c) for c in df.columns)
            lines = [header_text, "─" * 80]

            for _, row in df.iterrows():
                row_str = " | ".join(str(v)[:30].ljust(30) for v in row.values)
                lines.append(row_str)

            narrow = self._is_narrow()

            preview_list = ft.ListView(
                controls=[
                    ft.Text(line, size=10, font_family="Consolas",
                            selectable=True, no_wrap=True)
                    for line in lines
                ],
                spacing=0,
                expand=True
            )

            dialog = ft.AlertDialog(
                modal=True,
                title=ft.Text(f"👁️ {name} — Full Preview ({total_rows} rows)",
                              weight=ft.FontWeight.BOLD,
                              size=13 if narrow else 14),
                content=ft.Container(
                    content=preview_list,
                    width=None if narrow else 900,
                    height=None if narrow else 600,
                    expand=narrow,
                    padding=10,
                    bgcolor=ft.Colors.WHITE,
                    border=ft.Border.all(1, ft.Colors.GREY_300),
                    border_radius=8
                ),
                actions=[
                    ft.TextButton(
                        content=ft.Text("Close"),
                        on_click=lambda e: self.page_ref.pop_dialog()),
                ])
            self.page_ref.show_dialog(dialog)
        except Exception as ex:
            print(f"[DATA-ADMIN] preview error: {ex}")
            traceback.print_exc()
            self._snack(f"❌ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.18  _upload_csv
    # =============================================================================
    def _upload_csv(self, name):
        def do_pick(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass
            self._pending_upload_table = name
            try:
                token = create_csv_upload_token(
                    name, self.current_user.get("id", ""))
                url = (f"/data-admin-csv-upload?token="
                       f"{urllib.parse.quote(token)}")
                log_event(
                    "DATA_ADMIN", "CSV_BROWSER_UPLOADER_OPENED",
                    db=self.db, target_name=name)

                async def _open_browser_uploader():
                    try:
                        launcher = ft.UrlLauncher()
                        try:
                            await launcher.launch_url(
                                url, web_only_window_name="_blank")
                        except TypeError:
                            # Older Flet builds do not accept the target kwarg.
                            await launcher.launch_url(url)
                        log_event(
                            "DATA_ADMIN", "CSV_BROWSER_UPLOADER_LAUNCHED",
                            db=self.db, target_name=name)
                    except Exception as launch_error:
                        log_exception(
                            "DATA_ADMIN", "CSV_BROWSER_UPLOADER_LAUNCH_FAILED",
                            launch_error, db=self.db, target_name=name)
                        self._snack(
                            f"⚠️ Browser uploader error: {launch_error}",
                            ft.Colors.RED_500)

                run_task = getattr(self.page_ref, "run_task", None)
                if callable(run_task):
                    run_task(_open_browser_uploader)
                else:
                    # Keep compatibility with minimal Flet test/page objects.
                    asyncio.create_task(_open_browser_uploader())
            except Exception as ex:
                log_exception(
                    "DATA_ADMIN", "CSV_BROWSER_UPLOADER_OPEN_FAILED", ex,
                    db=self.db, target_name=name)
                self._snack(f"⚠️ Browser uploader error: {ex}",
                            ft.Colors.RED_500)

        def cancel(ev):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass

        path = self.data_dir / name
        current_rows = "?"
        try:
            with open(path, "r", encoding="utf-8") as fh:
                current_rows = max(0, sum(1 for _ in fh) - 1)
        except Exception:
            pass

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Row([
                ft.Icon(ft.Icons.WARNING_AMBER, color="#dc2626"),
                ft.Text("Replace CSV?", weight=ft.FontWeight.BOLD),
            ], spacing=8),
            content=ft.Column([
                ft.Text(f"You are about to REPLACE the entire contents "
                        f"of '{name}'.", size=12),
                ft.Container(height=6),
                ft.Container(
                    content=ft.Text(
                        f"Current: {current_rows} rows\n\n"
                        f"⚠️ A timestamped backup will be created "
                        f"in {self.data_dir / 'backups'} before replacing.",
                        size=11, color="#991b1b"),
                    padding=10, bgcolor="#fee2e2", border_radius=6),
            ], spacing=6, tight=True),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=cancel),
                ft.Button(
                    content=ft.Row([
                        ft.Icon(ft.Icons.UPLOAD, size=16,
                                color=ft.Colors.WHITE),
                        ft.Text("Choose File", color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD),
                    ], spacing=6, tight=True),
                    on_click=do_pick,
                    bgcolor="#dc2626"),
            ])
        self.page_ref.show_dialog(dialog)

    # =============================================================================
    # §3.19  _do_upload
    # =============================================================================
    def _do_upload(self, file_obj):
        name = self._pending_upload_table
        if not name:
            return
        target = self.data_dir / name
        log_event(
            "DATA_ADMIN", "CSV_UPLOAD_START", db=self.db,
            source_name=getattr(file_obj, "name", ""),
            target_name=name, target_path=str(target),
            data_dir=str(self.data_dir), target_exists=target.exists())
        try:
            old_fingerprint = None
            content_changed = None
            if target.exists():
                try:
                    old_frame = pd.read_csv(target)
                    old_fingerprint = _sha256_bytes(
                        old_frame.to_csv(index=False).encode("utf-8-sig"))
                except Exception as old_error:
                    log_exception(
                        "DATA_ADMIN", "CSV_UPLOAD_OLD_FINGERPRINT_FAILED",
                        old_error, db=self.db, target_name=name,
                        target_path=str(target))
            data = getattr(file_obj, "bytes", None)
            fname = getattr(file_obj, "name", "upload.csv")
            if not data:
                src = getattr(file_obj, "path", None)
                if src and os.path.exists(src):
                    with open(src, "rb") as fh:
                        data = fh.read()
            if not data:
                log_event(
                    "DATA_ADMIN", "CSV_UPLOAD_REJECTED", level="WARN",
                    db=self.db, source_name=fname, target_name=name,
                    target_path=str(target), reason="empty_file")
                self._snack("⚠️ Empty file", ft.Colors.RED_500)
                return

            new_df = pd.read_csv(io.BytesIO(data))
            log_event(
                "DATA_ADMIN", "CSV_UPLOAD_PARSED", db=self.db,
                source_name=fname, target_name=name,
                target_path=str(target), byte_count=len(data),
                row_count=len(new_df), columns=list(new_df.columns),
                source_fingerprint=_sha256_bytes(data))

            try:
                old_df = pd.read_csv(target, nrows=0)
                old_cols = list(old_df.columns)
                new_cols = list(new_df.columns)
                missing = [c for c in old_cols if c not in new_cols]
                if missing:
                    log_event(
                        "DATA_ADMIN", "CSV_UPLOAD_REJECTED", level="WARN",
                        db=self.db, source_name=fname, target_name=name,
                        target_path=str(target), reason="missing_columns",
                        missing_columns=missing[:20], expected_columns=old_cols)
                    self._snack(
                        f"⚠️ Missing columns: {', '.join(missing[:5])}",
                        ft.Colors.RED_500)
                    return
                new_df = new_df.reindex(columns=old_cols)
                candidate_fingerprint = _sha256_bytes(
                    new_df.to_csv(index=False).encode("utf-8-sig"))
                content_changed = (old_fingerprint is None or
                                   old_fingerprint != candidate_fingerprint)
                log_event(
                    "DATA_ADMIN", "CSV_UPLOAD_VALIDATED", db=self.db,
                    source_name=fname, target_name=name,
                    target_path=str(target), expected_columns=old_cols,
                    row_count=len(new_df),
                    candidate_fingerprint=candidate_fingerprint,
                    content_changed=content_changed)
            except Exception as e:
                print(f"[DATA-ADMIN] column check skipped: {e}")
                log_exception(
                    "DATA_ADMIN", "CSV_UPLOAD_COLUMN_CHECK_FAILED", e,
                    db=self.db, source_name=fname, target_name=name,
                    target_path=str(target))

            backup_dir = self.data_dir / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = backup_dir / f"{name}.{stamp}.pre-upload.bak"
            if target.exists():
                shutil.copy2(target, backup_path)
                log_event(
                    "DATA_ADMIN", "CSV_UPLOAD_BACKUP_CREATED", db=self.db,
                    source_name=fname, target_name=name,
                    target_path=str(target), backup_path=str(backup_path),
                    backup_size=backup_path.stat().st_size)

            # Write beside the destination and atomically replace it. A browser
            # upload or disk error must never leave the live CSV truncated.
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8-sig", newline="",
                        dir=str(target.parent), prefix=f".{name}.",
                        suffix=".upload.tmp", delete=False) as handle:
                    temp_path = Path(handle.name)
                    new_df.to_csv(handle, index=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, target)
            finally:
                if temp_path is not None and temp_path.exists():
                    temp_path.unlink()

            log_event(
                "DATA_ADMIN", "CSV_UPLOAD_WRITTEN", db=self.db,
                source_name=fname, target_name=name,
                target_path=str(target), byte_count=target.stat().st_size,
                row_count=len(new_df), backup_path=str(backup_path)
                if backup_path.exists() else None)

            try:
                if hasattr(self.db, "reload_all"):
                    self.db.reload_all()
                elif hasattr(self.db, "reload"):
                    self.db.reload()
                else:
                    raise RuntimeError("Database has no CSV reload method")
                loaded = getattr(self.db, name[:-4], None)
                log_event(
                    "DATA_ADMIN", "CSV_UPLOAD_RELOAD_SUCCESS", db=self.db,
                    source_name=fname, target_name=name,
                    target_path=str(target), row_count=len(new_df),
                    in_memory_row_count=(len(loaded)
                                         if loaded is not None else None))
            except Exception as reload_error:
                log_exception(
                    "DATA_ADMIN", "CSV_UPLOAD_RELOAD_FAILED", reload_error,
                    db=self.db, source_name=fname, target_name=name,
                    target_path=str(target), row_count=len(new_df))
                self._snack(
                    f"⚠️ Saved {name}, but reload failed; check Railway logs",
                    ft.Colors.ORANGE_700)
                return

            self.refresh()
            change_note = ("content changed" if content_changed
                           else "content unchanged")
            self._snack(
                f"✅ Replaced {name} with {len(new_df)} rows "
                f"from {fname} ({change_note})",
                ft.Colors.GREEN_700)
        except Exception as ex:
            log_exception(
                "DATA_ADMIN", "CSV_UPLOAD_FAILED", ex, db=self.db,
                source_name=getattr(file_obj, "name", ""),
                target_name=name, target_path=str(target))
            self._snack(f"❌ Upload failed: {ex}", ft.Colors.RED_500)
        finally:
            self._pending_upload_table = None

    # =============================================================================
    # §3.20  _show_status
    # =============================================================================
    def _show_status(self, message, color=ft.Colors.GREY_700):
        try:
            if self.status_label is not None:
                self.status_label.value = message
                self.status_label.color = color
        except Exception:
            pass
        self._safe_update()

    # =============================================================================
    # §3.21  _snack
    # =============================================================================
    def _snack(self, msg, color=ft.Colors.GREEN_700):
        try:
            self.page_ref.show_dialog(
                ft.SnackBar(content=ft.Text(msg), bgcolor=color))
        except Exception:
            pass

    # =============================================================================
    # §3.22  _safe_update
    # =============================================================================
    def _safe_update(self):
        try:
            if self.root is not None:
                self.root.update()
        except Exception:
            pass

    # =============================================================================
    # §3.23  _build_documents_section
    # =============================================================================
    def _build_documents_section(self):
        # ---- Header row with live stats ----
        def stat_chip(key, icon, color):
            value = ft.Text("—", size=12,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.WHITE)
            self.docs_stats_labels[key] = value
            return ft.Container(
                content=ft.Row([
                    ft.Text(icon, size=12),
                    value,
                ], spacing=4, tight=True),
                padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                bgcolor=color, border_radius=8)

        stats_row = ft.Row([
            stat_chip("folders", "👥", "#0d9488"),
            stat_chip("files",   "📎", "#0891b2"),
            stat_chip("size",    "💾", "#7c3aed"),
        ], spacing=6, wrap=True)

        # ---- Action buttons ----
        def _act_btn(label, icon, color, handler):
            return ft.Button(
                content=ft.Row([
                    ft.Icon(icon, size=14, color=ft.Colors.WHITE),
                    ft.Text(label, size=11, color=ft.Colors.WHITE,
                            weight=ft.FontWeight.BOLD),
                ], spacing=5, tight=True),
                on_click=handler,
                height=38, bgcolor=color,
                style=ft.ButtonStyle(
                    shape=ft.RoundedRectangleBorder(radius=8)))

        actions_row = ft.Row([
            # Use ft.OpenUrl to open the Upload page synchronously
            ft.Button(
                content=ft.Row([
                    ft.Icon(ft.Icons.DRIVE_FOLDER_UPLOAD, size=14, color=ft.Colors.WHITE),
                    ft.Text("Upload Folder (Web)", size=11, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                ], spacing=5, tight=True),
                action=ft.OpenUrl("/upload-folder-page", target="_blank"),
                height=38, bgcolor="#0284c7",
                style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8))
            ),
            _act_btn("Download All (ZIP)", ft.Icons.DOWNLOAD,
                     "#0891b2", self._documents_export_zip),
            _act_btn("Import ZIP (Restore)", ft.Icons.UPLOAD_FILE,
                     "#7c3aed", self._documents_import_zip),
            _act_btn("Backup Now", ft.Icons.SAVE,
                     "#059669", self._documents_create_backup),
            _act_btn("Refresh", ft.Icons.REFRESH,
                     "#2563eb", lambda e: self._documents_refresh()),
        ], spacing=6, wrap=True)

        # ---- Container for the per-traveler list ----
        self.docs_folders_container = ft.Column(spacing=4)

        # ---- Container for the recent backups ----
        self.docs_backups_container = ft.Column(spacing=2)

        # ---- Assemble ----
        return ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text("📁", size=16),
                    ft.Column([
                        ft.Text("Traveler Documents",
                                size=13, weight=ft.FontWeight.BOLD,
                                color="#1e40af"),
                        ft.Text("Passports, photos, aadhaar, PAN, "
                                "vaccine certs — persisted on the "
                                "Railway Volume",
                                size=10, color=ft.Colors.GREY_600,
                                italic=True),
                    ], spacing=2, expand=True),
                ], spacing=8),
                ft.Divider(height=1, color="#e2e8f0"),
                stats_row,
                ft.Container(height=4),
                actions_row,
                ft.Container(height=6),
                ft.Text("📂 Traveler folders:",
                        size=11, weight=ft.FontWeight.BOLD,
                        color="#0f172a"),
                self.docs_folders_container,
                ft.Container(height=6),
                ft.Text("💾 Recent backups:",
                        size=11, weight=ft.FontWeight.BOLD,
                        color="#0f172a"),
                self.docs_backups_container,
            ], spacing=8),
            padding=12,
            bgcolor=ft.Colors.WHITE,
            border_radius=12,
            border=ft.Border.all(1, "#e2e8f0"))

    # =============================================================================
    # §3.24  _documents_refresh
    # =============================================================================
    def _documents_refresh(self):
        try:
            self.documents_dir.mkdir(parents=True, exist_ok=True)

            # --- VERIFY FOLDERS AGAINST DB ---
            travelers = self.db.get_travelers()
            valid_folders = {}
            for t in travelers:
                tid = t.get("id", "")
                if tid:
                    clean_name = tid.replace('/', '_').replace('\\', '_')
                    valid_folders[clean_name] = f"{t.get('first_name', '')} {t.get('last_name', '')}".strip()

            folders = []
            try:
                for item in self.documents_dir.iterdir():
                    if not item.is_dir():
                        continue

                    is_linked = item.name in valid_folders
                    t_name = valid_folders.get(item.name, "")

                    size, count = _dir_size(item)

                    # Count subfolders
                    sub_count = sum(1 for d in item.iterdir() if d.is_dir())

                    folders.append({
                        "name": item.name,
                        "path": item,
                        "size": size,
                        "files": count,
                        "subfolders": sub_count,
                        "mtime": datetime.fromtimestamp(item.stat().st_mtime),
                        "is_linked": is_linked,
                        "traveler_name": t_name,
                        "has_folder": True
                    })
            except Exception as e:
                print(f"[DATA-ADMIN] documents iter failed: {e}")

            # Find travelers without folders
            for tid, name in valid_folders.items():
                if not (self.documents_dir / tid).exists():
                    folders.append({
                        "name": tid,
                        "path": self.documents_dir / tid,
                        "size": 0,
                        "files": 0,
                        "subfolders": 0,
                        "mtime": datetime.now(),
                        "is_linked": True,
                        "traveler_name": name,
                        "has_folder": False
                    })

            # SORT SO MISSING FOLDERS ARE MIXED IN ALPHABETICALLY
            folders.sort(key=lambda x: x["name"])

            total_size, total_files = _dir_size(self.documents_dir)

            try:
                self.docs_stats_labels["folders"].value = str(len([f for f in folders if f["has_folder"]]))
                self.docs_stats_labels["files"].value = str(total_files)
                self.docs_stats_labels["size"].value = _human_size(total_size)
            except Exception:
                pass

            if self.docs_folders_container is not None:
                self.docs_folders_container.controls.clear()

                if not folders:
                    self.docs_folders_container.controls.append(
                        ft.Text("No traveler folders yet.",
                                size=10, color=ft.Colors.GREY_600,
                                italic=True))
                else:
                    for f in folders:
                        self.docs_folders_container.controls.append(
                            self._documents_folder_row(f))

            if self.docs_backups_container is not None:
                self.docs_backups_container.controls.clear()

                backups = []
                try:
                    for b in self.data_dir.glob("documents_backup_*.tar.gz"):
                        backups.append((b.stat().st_mtime, b))
                    for b in self.data_dir.glob("documents_backup_*.zip"):
                        backups.append((b.stat().st_mtime, b))
                except Exception:
                    pass

                backups.sort(reverse=True)

                if not backups:
                    self.docs_backups_container.controls.append(
                        ft.Text("No backups yet.",
                                size=10, color=ft.Colors.GREY_600,
                                italic=True))
                else:
                    for mtime, b in backups[:10]: # Show up to 10 backups
                        size_str = _human_size(b.stat().st_size)

                        def _dl_backup(e, _p=b):
                            url = send_file_to_user(self.page_ref, str(_p), _p.name)
                            if url:
                                try:
                                    self.page_ref.launch_url(url)
                                except Exception:
                                    pass

                        def _del_backup(e, _p=b):
                            self._documents_delete_backup(_p)

                        self.docs_backups_container.controls.append(
                            ft.Row([
                                ft.Icon(ft.Icons.ARCHIVE, size=12,
                                        color="#0891b2"),
                                ft.Text(b.name, size=10,
                                        color="#0f172a",
                                        expand=True,
                                        max_lines=1,
                                        overflow=ft.TextOverflow.ELLIPSIS),
                                ft.Text(size_str, size=9,
                                        color=ft.Colors.GREY_600),
                                ft.Text(datetime.fromtimestamp(mtime)
                                        .strftime("%d-%m-%Y %H:%M"),
                                        size=9,
                                        color=ft.Colors.GREY_600),
                                ft.IconButton(
                                    icon=ft.Icons.DOWNLOAD,
                                    icon_color="#0891b2",
                                    icon_size=16,
                                    tooltip="Download Backup",
                                    on_click=_dl_backup),
                                ft.IconButton(
                                    icon=ft.Icons.DELETE_OUTLINE,
                                    icon_color="#dc2626",
                                    icon_size=16,
                                    tooltip="Delete Backup",
                                    on_click=_del_backup),
                            ], spacing=6))
        except Exception as ex:
            print(f"[DATA-ADMIN] documents refresh failed: {ex}")
            traceback.print_exc()

    # =============================================================================
    # §3.25  _documents_folder_row
    # =============================================================================
    def _documents_folder_row(self, folder):
        name = folder["name"]
        size = folder["size"]
        files = folder["files"]
        subfolders = folder.get("subfolders", 0)
        mtime = folder["mtime"]
        is_linked = folder.get("is_linked", True)
        has_folder = folder.get("has_folder", True)
        traveler_name = folder.get("traveler_name", "")

        upload_url = f"/upload-folder-page?traveler_id={urllib.parse.quote(name)}"

        def _view(e, _name=name): self._documents_view_folder(_name)
        def _dl(e, _name=name): self._documents_download_one(_name)
        def _del(e, _name=name): self._documents_delete_folder(_name)

        if not is_linked:
            name_control = ft.Row([
                ft.Icon(ft.Icons.FOLDER_OFF, size=14, color="#dc2626"),
                ft.Text(name, size=10, weight=ft.FontWeight.BOLD, color="#dc2626", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text("(Unlinked / Mismatch)", size=9, color="#dc2626", weight=ft.FontWeight.BOLD)
            ], spacing=4, expand=True)

            btn_upload = ft.IconButton(
                icon=ft.Icons.UPLOAD,
                icon_color="#d1d5db",
                icon_size=16,
                tooltip="Upload disabled (Unlinked folder)",
                disabled=True)
            btn_view = ft.IconButton(icon=ft.Icons.VISIBILITY, icon_color="#3498db", icon_size=16, on_click=_view)
            btn_dl = ft.IconButton(icon=ft.Icons.DOWNLOAD, icon_color="#0891b2", icon_size=16, on_click=_dl)
            btn_del = ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color="#dc2626", icon_size=16, on_click=_del)
            stat_text = ft.Text(f"{files} files", size=9, color=ft.Colors.GREY_600)
            bg_color = "#fef2f2"
        elif not has_folder:
            name_control = ft.Row([
                ft.Icon(ft.Icons.FOLDER_OPEN, size=14, color="#d1d5db"),
                ft.Text(name, size=10, weight=ft.FontWeight.BOLD, color="#0f172a", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text(f"({traveler_name})", size=9, color=ft.Colors.GREY_600, italic=True)
            ], spacing=4, expand=True)

            # Use ft.OpenUrl directly on the button
            btn_upload = ft.TextButton(
                content=ft.Row([
                    ft.Icon(ft.Icons.CREATE_NEW_FOLDER, size=14, color="#059669"),
                    ft.Text("Create", size=11, color="#059669", weight=ft.FontWeight.BOLD),
                ], spacing=4, tight=True),
                action=ft.OpenUrl(upload_url, target="_blank"))
            btn_view = ft.IconButton(icon=ft.Icons.VISIBILITY, icon_color="#d1d5db", disabled=True)
            btn_dl = ft.IconButton(icon=ft.Icons.DOWNLOAD, icon_color="#d1d5db", disabled=True)
            btn_del = ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color="#d1d5db", disabled=True)

            stat_text = ft.Text("❌ Document folder not created", size=9, color="#dc2626", weight=ft.FontWeight.BOLD)
            bg_color = "#f8fafc"
        else:
            name_control = ft.Row([
                ft.Icon(ft.Icons.FOLDER, size=14, color="#f59e0b"),
                ft.Text(name, size=10, weight=ft.FontWeight.BOLD, color="#0f172a", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text(f"({traveler_name})", size=9, color=ft.Colors.GREY_600, italic=True)
            ], spacing=4, expand=True)

            # Use ft.OpenUrl directly on the button
            btn_upload = ft.IconButton(
                icon=ft.Icons.UPLOAD,
                icon_color="#059669",
                icon_size=16,
                tooltip="Upload Folder",
                action=ft.OpenUrl(upload_url, target="_blank"))
            btn_view = ft.IconButton(icon=ft.Icons.VISIBILITY, icon_color="#3498db", icon_size=16, on_click=_view)
            btn_dl = ft.IconButton(icon=ft.Icons.DOWNLOAD, icon_color="#0891b2", icon_size=16, on_click=_dl)
            btn_del = ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color="#dc2626", icon_size=16, on_click=_del)

            stat_text = ft.Text(f"{subfolders} subfolders, {files} files", size=9, color=ft.Colors.GREY_600)
            bg_color = "#f8fafc"

        return ft.Container(
            content=ft.Row([
                name_control, stat_text,
                ft.Container(
                    content=ft.Text(_human_size(size), size=9, color=ft.Colors.GREY_700),
                    padding=ft.Padding.symmetric(horizontal=5, vertical=2),
                    bgcolor="#f1f5f9" if is_linked and has_folder else "#fee2e2",
                    border_radius=6),
                ft.Text(mtime.strftime("%d-%m-%Y"), size=9, color=ft.Colors.GREY_500),
                ft.Row([btn_view, btn_upload, btn_dl, btn_del], spacing=0)
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=6,
            bgcolor=bg_color,
            border=ft.Border.all(1, "#e2e8f0" if is_linked and has_folder else "#fecaca"),
            border_radius=8)

    # =============================================================================
    # §3.26  _documents_export_zip
    # =============================================================================
    def _documents_export_zip(self, e=None):
        try:
            if not self.documents_dir.exists():
                self._snack("⚠️ No documents directory found")
                return

            _, count = _dir_size(self.documents_dir)
            if count == 0:
                self._snack("⚠️ No documents to export",
                            ft.Colors.ORANGE_700)
                return

            out_dir = Path(tempfile.gettempdir()) / "alhudha_docs"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bundle = out_dir / f"traveler_documents_{stamp}.zip"

            with zipfile.ZipFile(bundle, "w",
                                 zipfile.ZIP_DEFLATED) as z:
                for f in self.documents_dir.rglob("*"):
                    if f.is_file():
                        arc = f.relative_to(self.documents_dir)
                        z.write(f, arcname=str(arc))

            url = send_file_to_user(self.page_ref, str(bundle),
                                    "Traveler documents")
            size_str = _human_size(bundle.stat().st_size)
            self._snack(
                f"✅ Exported {count} file(s) as {bundle.name} ({size_str})",
                ft.Colors.GREEN_700)
            if url:
                try:
                    self.page_ref.launch_url(url)
                except Exception:
                    pass
        except Exception as ex:
            print(f"[DATA-ADMIN] documents export error: {ex}")
            traceback.print_exc()
            self._snack(f"❌ Export failed: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.27  _documents_download_one
    # =============================================================================
    def _documents_download_one(self, folder_name):
        try:
            folder_path = self.documents_dir / folder_name
            if not folder_path.exists() or not folder_path.is_dir():
                self._snack(f"⚠️ '{folder_name}' not found",
                            ft.Colors.RED_500)
                return

            _, count = _dir_size(folder_path)
            if count == 0:
                self._snack(f"⚠️ '{folder_name}' is empty",
                            ft.Colors.ORANGE_700)
                return

            out_dir = Path(tempfile.gettempdir()) / "alhudha_docs"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bundle = out_dir / f"{folder_name}_{stamp}.zip"

            with zipfile.ZipFile(bundle, "w",
                                 zipfile.ZIP_DEFLATED) as z:
                for f in folder_path.rglob("*"):
                    if f.is_file():
                        arc = f.relative_to(folder_path)
                        z.write(f, arcname=str(arc))

            url = send_file_to_user(self.page_ref, str(bundle),
                                    f"{folder_name} documents")
            size_str = _human_size(bundle.stat().st_size)
            self._snack(
                f"✅ {folder_name}: {count} file(s) → "
                f"{bundle.name} ({size_str})",
                ft.Colors.GREEN_700)
            if url:
                try:
                    self.page_ref.launch_url(url)
                except Exception:
                    pass
        except Exception as ex:
            print(f"[DATA-ADMIN] documents download-one error: {ex}")
            traceback.print_exc()
            self._snack(f"❌ Download failed: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.28  _documents_import_zip
    # =============================================================================
    def _documents_import_zip(self, e=None):
        async def _pick():
            try:
                self._show_status("⏳ Reading ZIP file...", ft.Colors.BLUE_600)
                self._safe_update()

                files = await self.file_picker.pick_files(
                    allow_multiple=False,
                    with_data=True,
                    allowed_extensions=["zip"],
                )
                if not files:
                    self._show_status("Ready.", ft.Colors.GREY_700)
                    return
                await self._do_import_documents_zip(files[0])
            except Exception as ex:
                print(f"[DATA-ADMIN] documents picker error: {ex}")
                traceback.print_exc()
                self._show_status("Ready.", ft.Colors.GREY_700)
                self._snack(f"❌ Picker error: {ex}", ft.Colors.RED_500)

        try:
            self.page_ref.run_task(_pick)
        except Exception as ex:
            self._snack(f"⚠️ {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.29  _do_import_documents_zip
    # =============================================================================
    async def _do_import_documents_zip(self, file_obj):
        try:
            data = getattr(file_obj, "bytes", None)
            fname = getattr(file_obj, "name", "documents.zip")
            if not data:
                src = getattr(file_obj, "path", None)
                if src and os.path.exists(src):
                    with open(src, "rb") as fh:
                        data = fh.read()
            if not data:
                self._show_status("Ready.", ft.Colors.GREY_700)
                self._snack("⚠️ Empty ZIP", ft.Colors.RED_500)
                return

            try:
                zf = zipfile.ZipFile(io.BytesIO(data))
            except Exception as e:
                self._show_status("Ready.", ft.Colors.GREY_700)
                self._snack(f"❌ Not a valid ZIP: {e}",
                            ft.Colors.RED_500)
                return

            # --- SAFETY CHECK: reject path traversal / absolute paths ---
            names = zf.namelist()
            unsafe = [n for n in names
                      if n.startswith("/") or ".." in Path(n).parts]
            if unsafe:
                self._show_status("Ready.", ft.Colors.GREY_700)
                self._snack(
                    f"❌ ZIP contains unsafe paths "
                    f"({len(unsafe)} entries)", ft.Colors.RED_500)
                return

            # --- Enumerate top-level folders for selective restore ---
            top_folders = sorted(list(set(
                Path(n).parts[0] for n in names if Path(n).parts)))

            total_size = sum(
                (info.file_size for info in zf.infolist()
                 if not info.is_dir()), 0)
            file_count = sum(
                1 for info in zf.infolist() if not info.is_dir())

            folder_cbs = {}
            rows = []
            for tf in top_folders:
                cb = ft.Checkbox(label=tf, value=True)
                folder_cbs[tf] = cb
                rows.append(cb)

            def do_import(ev):
                try:
                    self.page_ref.pop_dialog()
                except Exception:
                    pass
                selected = [name for name, cb in folder_cbs.items()
                            if cb.value]
                if not selected:
                    self._snack("⚠️ No folders selected",
                                ft.Colors.ORANGE_700)
                    return
                try:
                    self.page_ref.run_task(
                        self._apply_documents_zip, data, selected)
                except Exception as ex:
                    self._snack(f"❌ Import start failed: {ex}",
                                ft.Colors.RED_500)

            def cancel(ev):
                try:
                    self.page_ref.pop_dialog()
                except Exception:
                    pass

            dlg = ft.AlertDialog(
                modal=True,
                title=ft.Row([
                    ft.Icon(ft.Icons.UPLOAD_FILE, size=22,
                            color="#7c3aed"),
                    ft.Text("Select Folders to Import",
                            weight=ft.FontWeight.BOLD, size=15),
                ], spacing=8),
                content=ft.Container(
                    content=ft.Column([
                        ft.Text(f"ZIP: {fname}", size=11,
                                weight=ft.FontWeight.BOLD),
                        ft.Text(f"Found {len(top_folders)} folder(s), "
                                f"{file_count} file(s), "
                                f"{_human_size(total_size)}",
                                size=11),
                        ft.Container(height=6),
                        ft.Container(
                            content=ft.Column([
                                ft.Text("Top-level folders to import:",
                                        size=10,
                                        weight=ft.FontWeight.BOLD,
                                        color="#7c3aed"),
                                *rows,
                            ], spacing=2, scroll=ft.ScrollMode.AUTO),
                            padding=8, bgcolor="#f3e8ff",
                            border_radius=6),
                        ft.Container(height=6),
                        ft.Text(
                            "Uncheck any folder you do NOT want to "
                            "restore. Files with matching paths will "
                            "be OVERWRITTEN; new files will be ADDED. "
                            "Nothing is deleted.",
                            size=10, color="#991b1b"),
                    ], spacing=6, tight=True),
                    width=440, height=460, padding=4),
                actions=[
                    ft.TextButton(content=ft.Text("Cancel"),
                                  on_click=cancel),
                    ft.Button(
                        content=ft.Row([
                            ft.Icon(ft.Icons.CLOUD_UPLOAD, size=16,
                                    color=ft.Colors.WHITE),
                            ft.Text("Import Selected",
                                    color=ft.Colors.WHITE,
                                    weight=ft.FontWeight.BOLD),
                        ], spacing=6, tight=True),
                        on_click=do_import,
                        bgcolor="#7c3aed"),
                ])
            self._show_status("Ready.", ft.Colors.GREY_700)
            self.page_ref.show_dialog(dlg)
        except Exception as ex:
            print(f"[DATA-ADMIN] documents import error: {ex}")
            traceback.print_exc()
            self._show_status("Ready.", ft.Colors.GREY_700)
            self._snack(f"❌ Invalid ZIP: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.30  _apply_documents_zip  (async, selective restore)
    # =============================================================================
    async def _apply_documents_zip(self, data: bytes, selected_folders: list):
        self._show_status("⏳ Importing selected folders...",
                          ft.Colors.BLUE_600)
        self._safe_update()
        await asyncio.sleep(0.1)

        try:
            # --- SAFETY: pre-import backup of the whole documents dir ---
            backup_name = None
            if self.documents_dir.exists():
                try:
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    backup_path = (self.data_dir /
                                   f"documents_backup_{stamp}.zip")
                    with zipfile.ZipFile(backup_path, "w",
                                         zipfile.ZIP_DEFLATED) as z:
                        for f in self.documents_dir.rglob("*"):
                            if f.is_file():
                                arc = f.relative_to(self.documents_dir)
                                z.write(f, arcname=str(arc))
                    backup_name = backup_path.name
                    print(f"[DATA-ADMIN] pre-import backup: "
                          f"{backup_path}")
                except Exception as e:
                    print(f"[DATA-ADMIN] pre-import backup failed: {e}")

            self.documents_dir.mkdir(parents=True, exist_ok=True)
            extracted = 0

            if len(data) > 500 * 1024 * 1024:
                raise ValueError("Document ZIP exceeds the 500 MB limit")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                members = z.infolist()
                if len(members) > 10000:
                    raise ValueError("Document ZIP contains too many files")
                total_uncompressed = sum(max(0, i.file_size) for i in members)
                if total_uncompressed > 2 * 1024 * 1024 * 1024:
                    raise ValueError("Document ZIP expands beyond the 2 GB limit")
                for info in members:
                    if info.is_dir():
                        continue

                    parts = Path(info.filename).parts
                    if not parts:
                        continue
                    # Skip anything outside a selected top-level folder
                    if parts[0] not in selected_folders:
                        continue
                    # Skip path traversal
                    if ".." in parts:
                        continue

                    dest = (self.documents_dir / Path(info.filename)).resolve()
                    if self.documents_dir not in dest.parents:
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted += 1

                    # Yield occasionally so the UI stays responsive
                    if extracted % 10 == 0:
                        await asyncio.sleep(0.01)

            self._documents_refresh()
            self._safe_update()

            msg = f"✅ Imported {extracted} file(s) into " \
                  f"{len(selected_folders)} folder(s)"
            if backup_name:
                msg += f"\n💾 Pre-import backup: {backup_name}"
            self._show_status(
                f"✅ Imported {extracted} file(s) into "
                f"{len(selected_folders)} folder(s).",
                ft.Colors.GREEN_700)
            self._snack(msg, ft.Colors.GREEN_700)
        except Exception as ex:
            print(f"[DATA-ADMIN] apply documents zip error: {ex}")
            traceback.print_exc()
            self._show_status(f"❌ Import failed: {ex}",
                              ft.Colors.RED_500)
            self._snack(f"❌ Import failed: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.31  _documents_create_backup
    # =============================================================================
    def _documents_create_backup(self, e=None):
        try:
            if not self.documents_dir.exists():
                self._snack("⚠️ No documents directory",
                            ft.Colors.ORANGE_700)
                return

            _, count = _dir_size(self.documents_dir)
            if count == 0:
                self._snack("⚠️ Nothing to backup",
                            ft.Colors.ORANGE_700)
                return

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = (self.data_dir /
                           f"documents_backup_{stamp}.zip")

            with zipfile.ZipFile(backup_path, "w",
                                 zipfile.ZIP_DEFLATED) as z:
                for f in self.documents_dir.rglob("*"):
                    if f.is_file():
                        arc = f.relative_to(self.documents_dir)
                        z.write(f, arcname=str(arc))

            size_str = _human_size(backup_path.stat().st_size)
            self._snack(
                f"✅ Backup created: {backup_path.name} "
                f"({count} files, {size_str})",
                ft.Colors.GREEN_700)
            self._documents_refresh()
            self._safe_update()
        except Exception as ex:
            print(f"[DATA-ADMIN] documents backup error: {ex}")
            traceback.print_exc()
            self._snack(f"❌ Backup failed: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.32  _documents_view_folder
    # =============================================================================
    def _documents_view_folder(self, folder_name):
        try:
            folder_path = self.documents_dir / folder_name
            if not folder_path.exists() or not folder_path.is_dir():
                self._snack(f"⚠️ '{folder_name}' not found", ft.Colors.RED_500)
                return

            files_list = []
            for f in folder_path.rglob("*"):
                if f.is_file():
                    rel_path = f.relative_to(folder_path)
                    files_list.append({
                        "rel": str(rel_path),
                        "abs": f,
                        "size": f.stat().st_size
                    })

            files_list.sort(key=lambda x: x["rel"])

            if not files_list:
                self._snack(f"📂 Folder '{folder_name}' is empty.", ft.Colors.BLUE_700)
                return

            rows = []
            for item in files_list:
                # Encode the path so it can be passed via URL safely
                encoded_path = urllib.parse.quote(str(item["abs"]))
                view_url = f"/api/admin/view-doc?path={encoded_path}"

                def _dl_file(e, _path=item["abs"]):
                    url = send_file_to_user(
                        self.page_ref, str(_path), _path.name)
                    if url:
                        try:
                            self.page_ref.launch_url(url)
                        except Exception:
                            pass

                rows.append(
                    ft.Row([
                        ft.Icon(ft.Icons.INSERT_DRIVE_FILE, size=16, color="#3498db"),
                        ft.Text(item["rel"], size=11, expand=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                        ft.Text(_human_size(item["size"]), size=10, color=ft.Colors.GREY_600),
                        ft.IconButton(
                            icon=ft.Icons.VISIBILITY,
                            icon_color="#3498db",
                            icon_size=16,
                            tooltip="View in Web",
                            # Use native client-side open to bypass popup blockers
                            action=ft.OpenUrl(view_url, target="_blank")
                        ),
                        ft.IconButton(
                            icon=ft.Icons.DOWNLOAD,
                            icon_color="#0891b2",
                            icon_size=16,
                            tooltip="Download File",
                            on_click=_dl_file
                        )
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)
                )

            dlg_w, dlg_h = responsive_dialog_size(self.page_ref, 600, 450)
            dlg = ft.AlertDialog(
                modal=True,
                title=ft.Row([
                    ft.Icon(ft.Icons.FOLDER_OPEN, color="#f59e0b"),
                    ft.Text(f"Files in {folder_name}", weight=ft.FontWeight.BOLD),
                ], spacing=8),
                content=ft.Container(
                    content=ft.Column(rows, spacing=4, scroll=ft.ScrollMode.AUTO),
                    width=dlg_w, height=dlg_h, padding=4
                ),
                actions=[
                    ft.TextButton(content=ft.Text("Close"), on_click=lambda e: self.page_ref.pop_dialog())
                ]
            )
            self.page_ref.show_dialog(dlg)

        except Exception as ex:
            print(f"[DATA-ADMIN] view folder error: {ex}")
            self._snack(f"❌ Could not view folder: {ex}", ft.Colors.RED_500)

    # =============================================================================
    # §3.33  _documents_delete_backup
    # =============================================================================
    def _documents_delete_backup(self, backup_path: Path):
        def do_delete(e):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass

            try:
                if backup_path.exists():
                    backup_path.unlink()
                    self._snack(f"🗑️ Deleted backup: {backup_path.name}", ft.Colors.GREEN_700)
                else:
                    self._snack("⚠️ Backup file not found", ft.Colors.ORANGE_700)
            except Exception as ex:
                print(f"[DATA-ADMIN] delete backup error: {ex}")
                self._snack(f"❌ Delete failed: {ex}", ft.Colors.RED_500)

            self._documents_refresh()
            self._safe_update()

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Row([
                ft.Icon(ft.Icons.WARNING_AMBER, color="#dc2626"),
                ft.Text("Delete Backup?", weight=ft.FontWeight.BOLD),
            ], spacing=8),
            content=ft.Text(f"Are you sure you want to delete {backup_path.name}?\n\nThis cannot be undone.", size=12),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=lambda e: self.page_ref.pop_dialog()),
                ft.Button(content=ft.Text("Delete"), on_click=do_delete, bgcolor=ft.Colors.RED_600, color=ft.Colors.WHITE)
            ]
        )
        self.page_ref.show_dialog(dlg)

    # =============================================================================
    # §3.34  _documents_delete_folder
    # =============================================================================
    def _documents_delete_folder(self, folder_name):
        def do_delete(e):
            try:
                self.page_ref.pop_dialog()
            except Exception:
                pass

            folder_path = self.documents_dir / folder_name
            try:
                if folder_path.exists() and folder_path.is_dir():
                    shutil.rmtree(folder_path)
                    self._snack(f"🗑️ Deleted folder: {folder_name}", ft.Colors.GREEN_700)
                else:
                    self._snack("⚠️ Folder not found", ft.Colors.ORANGE_700)
            except Exception as ex:
                print(f"[DATA-ADMIN] delete folder error: {ex}")
                self._snack(f"❌ Delete failed: {ex}", ft.Colors.RED_500)

            self._documents_refresh()
            self._safe_update()

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Row([
                ft.Icon(ft.Icons.WARNING_AMBER, color="#dc2626"),
                ft.Text("Delete Folder?", weight=ft.FontWeight.BOLD),
            ], spacing=8),
            content=ft.Text(f"Are you sure you want to delete the entire folder '{folder_name}'?\n\nAll files inside this folder will be permanently deleted. This action cannot be undone.", size=12),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=lambda e: self.page_ref.pop_dialog()),
                ft.Button(content=ft.Text("Delete"), on_click=do_delete, bgcolor=ft.Colors.RED_600, color=ft.Colors.WHITE)
            ]
        )
        self.page_ref.show_dialog(dlg)


# =================================================================================
# §4  ALIASES
# =================================================================================
DataAdminView = DataAdminTab


# =================================================================================
# SECTION END
# =================================================================================
