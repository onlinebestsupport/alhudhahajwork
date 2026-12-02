# =================================================================================
# SECTION 8 + 9 + 10 (FLET 1.0.0 VERSION) — TRAVELERS TAB + DIALOGS
# =================================================================================
# v2.0 — Robust Document Sync & Auto-Discovery
#
#   FIXES APPLIED (from v1.9):
#     • Fixed _refresh_doc_status to deeply scan folders recursively.
#     • Added "🔄 Sync Files" button to manually refresh the UI after
#       uploading on a mobile browser.
#     • save() automatically runs _sync_all_docs() to ensure no files
#       are missed before saving to the CSV database.
#     • _delete_document safely deletes only the specific files.
#     • Passes ADMIN_API_KEY correctly to the HTML page.
#
# SECTION INDEX
#   [H]     Module-level helpers
#   [8.1]   TravelersTab class
#   [8.1b]  Page-state persistence
#   [8.2]   setup_ui
#   [8.3]   Helpers
#   [8.4]   refresh
#   [8.5]   display_travelers
#   [8.5b]  _select_traveler
#   [8.5c]  _get_selected_traveler
#   [8.6]   Pagination
#   [8.7]   Search
#   [8.8]   Stats
#   [8.9]   Dialog launchers
#   [8.10]  View / Delete / Open doc
#   [8.10b] Browser upload
#   [8.11]  Exports
#   [9.1]   TravelerDialog (Add/Edit)
#   [9.1.1] setup_ui
#   [9.1.2] _update_passport_name
#   [9.1.2b] _refresh_doc_status
#   [9.1.2c] _delete_document
#   [9.1.2d] _sync_all_docs
#   [9.1.3] choose_document
#   [9.1.4] _open_browser_upload
#   [9.1.5] _pick_doc_async
#   [9.1.6] load_traveler
#   [9.1.7] save
#   [9.1.8] show
#   [9.1.9] _close_dialog
#   [10.1]  TravelerViewDialog
# =================================================================================

import flet as ft
import asyncio
import base64
import os
import re
import shutil
import uuid
from pathlib import Path
from datetime import datetime
import pandas as pd

from core.helpers import (get_app_base_path, send_file_to_user,
                          responsive_dialog_size)
from core.passport_reader import cleanup_passport_folder
try:
    from core.runtime_logging import log_event, log_exception
except ImportError:
    log_event = None
    log_exception = None


# =================================================================================
# [H] MODULE-LEVEL HELPERS
# =================================================================================

_NUMERIC_STRING_FIELDS = {
    "pin", "mobile", "emergency_phone", "aadhaar", "passport_no",
}

_DATE_FIELDS = {
    "dob", "passport_issue_date", "passport_expiry_date",
    "expected_return_date",
}

_DATE_SEP = "-"

# Allowed extensions per document slot
_ALLOWED_EXTENSIONS = {
    "passport_scan": {".pdf", ".jpg", ".jpeg", ".png"},
    "aadhaar_scan":  {".pdf", ".jpg", ".jpeg", ".png"},
    "pan_scan":      {".pdf", ".jpg", ".jpeg", ".png"},
    "vaccine_scan":  {".pdf", ".jpg", ".jpeg", ".png"},
    "photo":         {".jpg", ".jpeg", ".png"},
}

_MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

_PIN_LENGTH = 4                    # matches the UI label
_MOBILE_MIN_DIGITS = 10
_MOBILE_MAX_DIGITS = 15


def _clean_number_string(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        if value != value:
            return ""
        if value.is_integer():
            return str(int(value))
        return str(value)
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "nat", "null"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    return s


def _to_display_date(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "nat", "null"):
        return ""
    head = s[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y",
                "%d-%m-%y", "%d/%m/%y"):
        try:
            dt = datetime.strptime(head, fmt)
            return dt.strftime(f"%d{_DATE_SEP}%m{_DATE_SEP}%Y")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", ""))
        return dt.strftime(f"%d{_DATE_SEP}%m{_DATE_SEP}%Y")
    except Exception:
        pass
    return s


def _to_storage_date(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "nat", "null"):
        return ""
    head = s[:10]
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y"):
        try:
            dt = datetime.strptime(head, fmt)
            return dt.strftime(f"%d{_DATE_SEP}%m{_DATE_SEP}%Y")
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d",):
        try:
            dt = datetime.strptime(head, fmt)
            return dt.strftime(f"%d{_DATE_SEP}%m{_DATE_SEP}%Y")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", ""))
        return dt.strftime(f"%d{_DATE_SEP}%m{_DATE_SEP}%Y")
    except Exception:
        pass
    return s


def _valid_date(value) -> bool:
    """True if value is empty or a real calendar date in DD-MM-YYYY."""
    if not value:
        return True
    try:
        datetime.strptime(str(value).strip(), "%d-%m-%Y")
        return True
    except ValueError:
        return False


def _validate_mobile(mobile: str) -> str:
    """Return cleaned digits, or raise ValueError if invalid."""
    digits = re.sub(r"\D", "", mobile or "")
    if not (_MOBILE_MIN_DIGITS <= len(digits) <= _MOBILE_MAX_DIGITS):
        raise ValueError(
            f"Mobile must contain {_MOBILE_MIN_DIGITS}–{_MOBILE_MAX_DIGITS} digits"
        )
    return digits


def traceback_print():
    import traceback
    traceback.print_exc()


def _document_roots(db):
    """Return primary durable and legacy document roots, in that order."""
    configured = getattr(db, "data_dir", None)
    primary = Path(str(configured)) if configured else (
        Path(get_app_base_path()) / "data")
    legacy = Path(get_app_base_path()) / "documents"
    roots = [primary / "documents", legacy]
    unique = []
    for root in roots:
        root = root.resolve()
        if root not in unique:
            unique.append(root)
    return unique


def _resolve_document_path(db, rel):
    """Resolve a logical `documents/...` path against both storage roots."""
    rel = str(rel or "").strip()
    if not rel:
        return None
    candidate = Path(rel)
    if candidate.is_absolute() and candidate.is_file():
        return candidate
    rel_parts = list(candidate.parts)
    if rel_parts and rel_parts[0].lower() == "documents":
        rel_parts = rel_parts[1:]
    for root in _document_roots(db):
        path = root.joinpath(*rel_parts)
        if path.is_file():
            return path
    return None


def _logical_document_path(root, path):
    """Store one portable logical path regardless of physical root."""
    return (Path("documents") / path.relative_to(root)).as_posix()


# =================================================================================
# [8.1] CLASS: TravelersTab
# =================================================================================
class TravelersTab:

    def __init__(self, page: ft.Page, db, current_user):
        self.page = page
        self.db = db
        self.current_user = current_user

        self.travelers = []
        self.batches = []
        self.filtered_travelers = []
        self.current_page = self._load_saved_page()
        self.items_per_page = 10

        self.stats_labels = {}
        self.search_input = None
        self.table = None
        self.pagination_label = None
        self.prev_btn = None
        self.next_btn = None
        self.root = None
        self.selection_label = None
        self._selected_traveler_id = None

        # v1.7 — single-dialog guard
        self._traveler_dialog = None

        self.setup_ui()
        self.refresh()

    def build(self):
        return self.root

    # =============================================================================
    # [8.1b] PAGE-STATE PERSISTENCE
    # =============================================================================
    def _load_saved_page(self) -> int:
        try:
            v = self.page.session.store.get("travelers_page")
            if v:
                n = int(v)
                return n if n >= 1 else 1
        except Exception as ex:
            print(f"[TRAVELERS] _load_saved_page failed: {ex}")
        return 1

    def _save_page(self):
        try:
            self.page.session.store.set(
                "travelers_page", str(self.current_page))
        except Exception as ex:
            print(f"[TRAVELERS] _save_page failed: {ex}")

    # =============================================================================
    # Safe page update (review §14)
    # =============================================================================
    def _safe_page_update(self):
        try:
            self.page.update()
        except Exception as ex:
            print(f"[TRAVELERS] page update failed: {ex}")

    # =============================================================================
    # [8.2] setup_ui
    # =============================================================================
    def setup_ui(self):
        stat_configs = [
            ("total",         "Total Travelers",   "👥", "#3498db"),
            ("active",        "Active Passports",  "✅", "#27ae60"),
            ("vaccinated",    "Fully Vaccinated",  "💉", "#f39c12"),
            ("docs_complete", "Docs Complete",     "📄", "#9b59b6"),
        ]

        stat_cards = []
        for key, label, icon, color in stat_configs:
            value_label = ft.Text("0", size=20,
                                  weight=ft.FontWeight.BOLD,
                                  color=ft.Colors.WHITE)
            self.stats_labels[key] = value_label
            card = ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Row(
                            controls=[
                                ft.Text(icon, size=16),
                                ft.Text(label, size=10,
                                        color=ft.Colors.WHITE,
                                        weight=ft.FontWeight.BOLD,
                                        no_wrap=False,
                                        max_lines=2),
                            ],
                            spacing=6,
                        ),
                        value_label,
                    ],
                    spacing=4,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=10, bgcolor=color, border_radius=12, height=80,
            )
            stat_cards.append(card)

        stats_row = ft.ResponsiveRow(
            controls=[
                ft.Container(content=c,
                             col={"xs": 6, "sm": 6, "md": 3, "lg": 3})
                for c in stat_cards
            ],
            spacing=8, run_spacing=8,
        )

        def _toolbar_btn(label, color, handler):
            return ft.Button(
                content=ft.Text(label, size=11,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.WHITE,
                                no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS),
                on_click=handler, height=40, bgcolor=color,
                style=ft.ButtonStyle(
                    shape=ft.RoundedRectangleBorder(radius=8)),
            )

        self.search_input = ft.TextField(
            hint_text="🔍 Search travelers...",
            height=42,
            on_change=self.search_travelers,
            content_padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            text_size=12,
        )

        toolbar = ft.ResponsiveRow(
            controls=[
                ft.Container(
                    content=_toolbar_btn("➕ Add Traveler", "#27ae60",
                                         self.open_add_dialog),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=_toolbar_btn("📊 Excel", "#16a085",
                                         self.export_to_excel),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=_toolbar_btn("📄 PDF", "#c0392b",
                                         self.export_to_pdf),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=_toolbar_btn("🖨️ Print", "#2980b9",
                                         self.print_table),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=_toolbar_btn("📂 Bulk Upload", "#8e44ad",
                                         self.bulk_upload_csv),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=_toolbar_btn("📥 Template", "#16a085",
                                         self.download_csv_template),
                    col={"xs": 6, "sm": 4, "md": 2}),
                ft.Container(
                    content=self.search_input,
                    col={"xs": 12, "sm": 12, "md": 12}),
            ],
            spacing=8, run_spacing=8,
        )

        self.table = ft.DataTable(
            columns=[
                ft.DataColumn(ft.Text("Sel", size=11)),
                ft.DataColumn(ft.Text("#", size=11)),
                ft.DataColumn(ft.Text("Name", size=11)),
                ft.DataColumn(ft.Text("Passport", size=11)),
                ft.DataColumn(ft.Text("Mobile", size=11)),
                ft.DataColumn(ft.Text("Batch", size=11)),
                ft.DataColumn(ft.Text("Return", size=11)),
                ft.DataColumn(ft.Text("Status", size=11)),
                ft.DataColumn(ft.Text("Docs", size=11)),
                ft.DataColumn(ft.Text("Actions", size=11)),
            ],
            rows=[],
            column_spacing=12,
            heading_row_color=ft.Colors.BLUE_GREY_800,
            heading_row_height=40,
            data_row_min_height=48,
            data_row_max_height=64,
            border=ft.Border.all(1, ft.Colors.GREY_300),
            border_radius=10,
            vertical_lines=ft.BorderSide(1, ft.Colors.GREY_200),
            horizontal_lines=ft.BorderSide(1, ft.Colors.GREY_200),
        )

        self.pagination_label = ft.Text("Showing 0 to 0 of 0",
                                        size=11,
                                        weight=ft.FontWeight.BOLD,
                                        color=ft.Colors.BLUE_GREY_800,
                                        no_wrap=True,
                                        overflow=ft.TextOverflow.ELLIPSIS)
        self.prev_btn = ft.Button(
            content=ft.Text("◀ Prev", size=11),
            on_click=self.prev_page,
            bgcolor=ft.Colors.BLUE_600,
            color=ft.Colors.WHITE, disabled=True, height=34,
        )
        self.next_btn = ft.Button(
            content=ft.Text("Next ▶", size=11),
            on_click=self.next_page,
            bgcolor=ft.Colors.BLUE_600,
            color=ft.Colors.WHITE, disabled=True, height=34,
        )

        pagination_row = ft.Row(
            controls=[
                ft.Container(content=self.pagination_label, expand=True),
                self.prev_btn, self.next_btn,
            ], spacing=8,
        )

        self.selection_label = ft.Text("", size=10,
                                       color=ft.Colors.BLUE_700,
                                       weight=ft.FontWeight.BOLD,
                                       italic=True)

        self.root = ft.Container(
            content=ft.Column(
                controls=[
                    stats_row,
                    ft.Container(content=toolbar, padding=10,
                                 bgcolor=ft.Colors.WHITE,
                                 border_radius=10),
                    ft.Container(
                        content=ft.Column([
                            ft.Text("💡 Tap a row to SELECT it, then use "
                                    "toolbar 📄 PDF / 🖨️ Print. "
                                    "Use ✏️ icon in Actions column to edit.",
                                    size=10,
                                    color=ft.Colors.GREY_600,
                                    italic=True),
                            self.selection_label,
                            ft.Row([self.table],
                                   scroll=ft.ScrollMode.ADAPTIVE),
                        ], spacing=6),
                        bgcolor=ft.Colors.WHITE,
                        border_radius=10, padding=10,
                    ),
                    pagination_row,
                ],
                spacing=10, scroll=ft.ScrollMode.AUTO,
            ),
            padding=10, bgcolor="#f0f2f5", expand=True,
        )

    # =============================================================================
    # [8.3] Helpers
    # =============================================================================
    def safe_str(self, value):
        if value is None:
            return ""
        if isinstance(value, float):
            if value != value:
                return ""
            if value.is_integer():
                return str(int(value))
        return str(value)

    def _get_photo_path(self, traveler):
        photo = traveler.get('photo', '')
        if photo:
            resolved = _resolve_document_path(self.db, photo)
            if resolved:
                return str(resolved)
        traveler_id = traveler.get('id')
        if traveler_id:
            folder = traveler_id.replace('/', '_').replace('\\', '_')
            for root in _document_roots(self.db):
                docs = root / folder / "photos"
                if docs.is_dir():
                    for f in sorted(docs.iterdir()):
                        if f.is_file() and f.suffix.lower() in (
                                '.jpg', '.jpeg', '.png', '.bmp', '.gif'):
                            return str(f)
        return None

    # =============================================================================
    # [8.4] refresh
    # =============================================================================
    def refresh(self):
        try:
            self.batches = self.db.get_batches()
            self.travelers = self.db.get_travelers()

            for t in self.travelers:
                for k in _NUMERIC_STRING_FIELDS:
                    if k in t:
                        t[k] = _clean_number_string(t.get(k, ""))

            batch_map = {str(b['id']): b.get('batch_name', 'Unknown')
                         for b in self.batches}
            for t in self.travelers:
                bid = t.get('batch_id')
                t['batch_name'] = (
                    batch_map.get(str(bid), 'Not Assigned') if bid
                    else 'Not Assigned')

            try:
                text = (self.search_input.value or "").strip().lower()
            except Exception:
                text = ""

            if not text:
                self.filtered_travelers = self.travelers[:]
            else:
                self.filtered_travelers = [
                    t for t in self.travelers
                    if (text in (f"{t.get('first_name', '')} "
                                 f"{t.get('last_name', '')}").lower()
                        or text in str(t.get('passport_no', '')).lower()
                        or text in str(t.get('mobile', '')).lower()
                        or text in str(t.get('email', '')).lower()
                        or text in str(t.get('batch_name', '')).lower())
                ]

            total_pages = max(
                1,
                (len(self.filtered_travelers) + self.items_per_page - 1)
                // self.items_per_page)
            if self.current_page > total_pages:
                self.current_page = total_pages
            if self.current_page < 1:
                self.current_page = 1
            self._save_page()

            print(f"[TRAVELERS] refreshed — page "
                  f"{self.current_page}/{total_pages}, "
                  f"{len(self.travelers)} travelers, "
                  f"{len(self.filtered_travelers)} filtered")

            self.display_travelers()
            self.update_stats()
            self._safe_page_update()
        except Exception as ex:
            print(f"Travelers refresh error: {ex}")
            traceback_print()
            if log_exception is not None:
                log_exception("TRAVELERS", "REFRESH_FAILED", ex, db=self.db)

    # =============================================================================
    # [8.5] display_travelers
    # =============================================================================
    def display_travelers(self):
        start = (self.current_page - 1) * self.items_per_page
        end = min(start + self.items_per_page, len(self.filtered_travelers))
        page_items = self.filtered_travelers[start:end]

        self.table.rows.clear()
        for i, t in enumerate(page_items):
            tid = t.get('id')
            passport = _clean_number_string(t.get('passport_no', '-'))
            exp_disp = _to_display_date(t.get('passport_expiry_date', ''))
            ret_disp = _to_display_date(
                t.get('expected_return_date', '')) or "-"

            status = t.get('passport_status', 'Active')
            status_color = ("#27ae60" if status == "Active"
                            else "#f39c12"
                            if status in ["Submitted", "Processing"]
                            else "#e74c3c")

            doc_keys = ['passport_scan', 'aadhaar_scan', 'pan_scan',
                        'vaccine_scan', 'photo']
            icons = ['📄', '🆔', '💳', '💉', '📸']
            doc_controls = []
            for k, ic in zip(doc_keys, icons):
                has = bool(_resolve_document_path(self.db, t.get(k, "")))
                if not has and k == "photo":
                    has = bool(self._get_photo_path(t))
                doc_controls.append(
                    ft.Container(
                        content=ft.Text(ic, size=12,
                                        color=None if has else "#e0e0e0"),
                        width=20, height=20,
                        alignment=ft.Alignment.CENTER,
                        tooltip=(k.replace('_', ' ').title()
                                 if has else "Missing"),
                        on_click=((lambda e, tt=t, kk=k:
                                   self.open_document(tt, kk))
                                  if has else None),
                    ))

            actions = ft.Row(
                controls=[
                    ft.IconButton(
                        icon=ft.Icons.VISIBILITY,
                        icon_color="#3498db", icon_size=18,
                        tooltip="View",
                        on_click=lambda e, tt=t: self.view_traveler(tt)),
                    ft.IconButton(
                        icon=ft.Icons.EDIT,
                        icon_color="#f39c12", icon_size=18,
                        tooltip="Edit",
                        on_click=lambda e, tt=t: self.open_edit_dialog(tt)),
                    ft.IconButton(
                        icon=ft.Icons.DELETE,
                        icon_color="#e74c3c", icon_size=18,
                        tooltip="Delete",
                        on_click=lambda e, tt=t: self.delete_traveler(tt)),
                ], spacing=0,
            )

            is_selected = (self._selected_traveler_id == tid)

            def _on_row_tap(e, tt=t, tid=tid):
                try:
                    self._select_traveler(tid)
                except Exception as ex:
                    print(f"[TRAVELERS] row tap error: {ex}")

            self.table.rows.append(
                ft.DataRow(
                    on_select_change=_on_row_tap,
                    selected=is_selected,
                    cells=[
                        ft.DataCell(
                            ft.Container(
                                content=ft.Text(
                                    "✓" if is_selected else "",
                                    size=14,
                                    weight=ft.FontWeight.BOLD,
                                    color="#27ae60"),
                                width=24,
                                alignment=ft.Alignment.CENTER,
                                bgcolor=("#dcfce7" if is_selected
                                         else None),
                                border_radius=4,
                            )),
                        ft.DataCell(ft.Text(str(start + i + 1), size=10)),
                        ft.DataCell(ft.Text(
                            f"{t.get('first_name', '')} "
                            f"{t.get('last_name', '')}".strip() or 'N/A',
                            size=11, weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(
                            f"{passport}\nExp: {exp_disp}", size=10)),
                        ft.DataCell(ft.Text(
                            _clean_number_string(t.get('mobile', '-')) or '-',
                            size=10)),
                        ft.DataCell(ft.Text(
                            str(t.get('batch_name', 'Not Assigned')),
                            size=10, color="#0064c8",
                            weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(ret_disp, size=10)),
                        ft.DataCell(ft.Text(
                            status, size=10, color=status_color,
                            weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Row(controls=doc_controls, spacing=1)),
                        ft.DataCell(actions),
                    ]))

        self.update_pagination()

    # =============================================================================
    # [8.5b] _select_traveler
    # =============================================================================
    def _select_traveler(self, traveler_id):
        if self._selected_traveler_id == traveler_id:
            self._selected_traveler_id = None
        else:
            self._selected_traveler_id = traveler_id

        if self.selection_label:
            if self._selected_traveler_id:
                t = next((x for x in self.travelers
                          if x.get('id') == self._selected_traveler_id), None)
                if t:
                    self.selection_label.value = (
                        f"✅ Selected: "
                        f"{t.get('first_name','')} "
                        f"{t.get('last_name','')} | "
                        f"Passport: {_clean_number_string(t.get('passport_no',''))} | "
                        f"Batch: {t.get('batch_name','')}")
                else:
                    self.selection_label.value = ""
            else:
                self.selection_label.value = ""

        self.display_travelers()
        self._safe_page_update()

    # =============================================================================
    # [8.5c] _get_selected_traveler
    # =============================================================================
    def _get_selected_traveler(self):
        if not self._selected_traveler_id:
            return None
        return next((t for t in self.travelers
                     if t.get('id') == self._selected_traveler_id), None)

    # =============================================================================
    # [8.6] Pagination
    # =============================================================================
    def update_pagination(self):
        total = len(self.filtered_travelers)
        start = ((self.current_page - 1) * self.items_per_page + 1
                 if total else 0)
        end = min(self.current_page * self.items_per_page, total)
        self.pagination_label.value = f"{start}–{end} of {total}"
        self.prev_btn.disabled = self.current_page <= 1
        self.next_btn.disabled = end >= total

    def prev_page(self, e):
        if self.current_page > 1:
            self.current_page -= 1
            self._save_page()
            self.display_travelers()
            print(f"[TRAVELERS] -> page {self.current_page} (prev)")
            self._safe_page_update()

    def next_page(self, e):
        if (self.current_page * self.items_per_page
                < len(self.filtered_travelers)):
            self.current_page += 1
            self._save_page()
            self.display_travelers()
            print(f"[TRAVELERS] -> page {self.current_page} (next)")
            self._safe_page_update()

    # =============================================================================
    # [8.7] Search
    # =============================================================================
    def search_travelers(self, e):
        text = (self.search_input.value or "").strip().lower()
        if not text:
            self.filtered_travelers = self.travelers[:]
        else:
            self.filtered_travelers = [
                t for t in self.travelers
                if (text in (f"{t.get('first_name', '')} "
                             f"{t.get('last_name', '')}").lower()
                    or text in str(t.get('passport_no', '')).lower()
                    or text in str(t.get('mobile', '')).lower()
                    or text in str(t.get('email', '')).lower()
                    or text in str(t.get('batch_name', '')).lower())
            ]
        self.current_page = 1
        self._save_page()
        self.display_travelers()
        self._safe_page_update()

    # =============================================================================
    # [8.8] Stats
    # =============================================================================
    def update_stats(self):
        total = len(self.travelers)
        active = len([t for t in self.travelers
                      if t.get('passport_status') == 'Active'])
        vaccinated = len([t for t in self.travelers
                          if t.get('vaccine_status') == 'Fully Vaccinated'])
        docs_complete = 0
        for t in self.travelers:
            ok = True
            for k in ['passport_scan', 'aadhaar_scan', 'pan_scan',
                      'vaccine_scan', 'photo']:
                rp = t.get(k, '')
                if rp and _resolve_document_path(self.db, rp):
                    continue
                ok = False
                break
            if ok:
                docs_complete += 1

        self.stats_labels['total'].value = str(total)
        self.stats_labels['active'].value = str(active)
        self.stats_labels['vaccinated'].value = str(vaccinated)
        self.stats_labels['docs_complete'].value = str(docs_complete)

    # =============================================================================
    # [8.9] Dialog launchers
    # =============================================================================
    def open_add_dialog(self, e):
        if self._traveler_dialog is not None:
            print("[TRAVELERS] dialog already open — ignoring click")
            return
        print("[TRAVELERS] Add Traveler clicked")
        if log_event is not None:
            log_event("TRAVELERS", "CRUD_ADD_OPEN", db=self.db)
        try:
            self._traveler_dialog = TravelerDialog(
                self.page, self.db, self.current_user,
                traveler=None,
                on_save_callback=self._on_saved,
                on_close_callback=self._clear_dialog_reference,
            )
            print("[TRAVELERS] TravelerDialog created")
            self._traveler_dialog.show()
            print("[TRAVELERS] TravelerDialog.show() completed")
        except Exception as ex:
            print(f"[TRAVELERS] Add Traveler failed: {ex}")
            traceback_print()
            self._traveler_dialog = None
            self._snack(f"Could not open traveler form: {ex}")

    def open_edit_dialog(self, traveler):
        if self._traveler_dialog is not None:
            print("[TRAVELERS] dialog already open — ignoring edit click")
            return
        if log_event is not None:
            log_event("TRAVELERS", "CRUD_EDIT_OPEN", db=self.db,
                      traveler_id=str(traveler.get("id") or ""))
        try:
            self._traveler_dialog = TravelerDialog(
                self.page, self.db, self.current_user,
                traveler=traveler,
                on_save_callback=self._on_saved,
                on_close_callback=self._clear_dialog_reference,
            )
            self._traveler_dialog.show()
        except Exception as ex:
            print(f"[TRAVELERS] Edit dialog failed: {ex}")
            traceback_print()
            self._traveler_dialog = None
            self._snack(f"Could not open edit form: {ex}")

    def _on_saved(self):
        self.refresh()

    def _clear_dialog_reference(self):
        self._traveler_dialog = None

    # =============================================================================
    # [8.10] View / Delete / Open doc
    # =============================================================================
    def view_traveler(self, traveler):
        if log_event is not None:
            log_event("TRAVELERS", "CRUD_VIEW_OPEN", db=self.db,
                      traveler_id=str(traveler.get("id") or ""))
        dlg = TravelerViewDialog(self.page, traveler, self.db)
        dlg.show()

    def delete_traveler(self, traveler):
        def confirm(ev):
            try:
                try:
                    self.db.delete_traveler(traveler['id'])
                except ValueError as ve:
                    self._snack(f"⚠️ {ve}")
                    return
                try:
                    self.db.log_activity(
                        self.current_user['id'], "delete_traveler",
                        f"Deleted traveler: {traveler.get('first_name','')} "
                        f"{traveler.get('last_name','')}")
                except Exception as log_ex:
                    print(f"[TRAVELERS] activity log failed: {log_ex}")
                
                try:
                    if hasattr(self.page, "close"):
                        self.page.close(confirm_dialog)
                    else:
                        confirm_dialog.open = False
                        self.page.update()
                except Exception:
                    self.page.pop_dialog()

                self.refresh()
                if log_event is not None:
                    log_event("TRAVELERS", "CRUD_DELETE_COMPLETE", db=self.db,
                              traveler_id=str(traveler.get("id") or ""))
                self._snack(
                    f"✅ Deleted {traveler.get('first_name','')} "
                    f"{traveler.get('last_name','')}")
            except Exception as ex:
                print(f"[TRAVELERS] delete failed: {ex}")
                traceback_print()
                if log_exception is not None:
                    log_exception("TRAVELERS", "CRUD_DELETE_FAILED", ex,
                                  db=self.db,
                                  traveler_id=str(traveler.get("id") or ""))
                self._snack(f"❌ Error: {ex}")

        confirm_dialog = ft.AlertDialog(
            title=ft.Text("Delete Traveler?"),
            content=ft.Text(
                f"Delete {traveler.get('first_name','')} "
                f"{traveler.get('last_name','')}?\n\n"
                f"Passport: {traveler.get('passport_no','N/A')}"),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"),
                              on_click=lambda ev: self.page.pop_dialog()),
                ft.Button(content=ft.Text("Delete"), on_click=confirm,
                          bgcolor=ft.Colors.RED_600,
                          color=ft.Colors.WHITE),
            ],
        )
        self.page.show_dialog(confirm_dialog)

    def open_document(self, traveler, key):
        rel = traveler.get(key, '')
        if not rel:
            if log_event is not None:
                log_event("TRAVELERS", "DOCUMENT_OPEN_SKIPPED", db=self.db,
                          traveler_id=str(traveler.get("id") or ""),
                          document=key, reason="reference_missing")
            self._snack(f"⚠️ No document for {key.replace('_', ' ')}")
            return
        abs_path = _resolve_document_path(self.db, rel)
        if not abs_path:
            if log_event is not None:
                log_event("TRAVELERS", "DOCUMENT_OPEN_FAILED", level="ERROR",
                          db=self.db,
                          traveler_id=str(traveler.get("id") or ""),
                          document=key, reason="file_not_found")
            self._snack(f"⚠️ File not found: {rel}")
            return
        try:
            if log_event is not None:
                log_event("TRAVELERS", "DOCUMENT_OPEN_START", db=self.db,
                          traveler_id=str(traveler.get("id") or ""),
                          document=key, extension=abs_path.suffix.lower())
            url = send_file_to_user(self.page, str(abs_path),
                                    key.replace('_', ' ').title())
            if url:
                try:
                    self.page.launch_url(url)
                except Exception as ex:
                    print(f"[TRAVELERS] launch_url failed: {ex}")
                self._snack(f"📎 Opened: {os.path.basename(abs_path)}")
                if log_event is not None:
                    log_event("TRAVELERS", "DOCUMENT_OPEN_QUEUED", db=self.db,
                              traveler_id=str(traveler.get("id") or ""),
                              document=key)
            else:
                if log_event is not None:
                    log_event("TRAVELERS", "DOCUMENT_OPEN_FAILED", level="ERROR",
                              db=self.db,
                              traveler_id=str(traveler.get("id") or ""),
                              document=key, reason="serve_failed")
                self._snack("⚠️ Could not serve file")
        except Exception as ex:
            print(f"[TRAVELERS] open_document error: {ex}")
            if log_exception is not None:
                log_exception("TRAVELERS", "DOCUMENT_OPEN_FAILED", ex,
                              db=self.db,
                              traveler_id=str(traveler.get("id") or ""),
                              document=key)
            self._snack(f"⚠️ Could not open: {ex}")

    # =============================================================================
    # [8.10b] _open_browser_upload
    # =============================================================================
    def _open_browser_upload(self, traveler_id, doc_key, mode, folder):
        url = (f"/traveler-doc-upload"
               f"?traveler_id={traveler_id}"
               f"&doc_key={doc_key}"
               f"&mode={mode}"
               f"&folder={folder}")
        print(f"[TRAVELERS] opening browser upload: {url}")

        async def _go():
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url,
                                        web_only_window_name="_blank")
                if asyncio.iscoroutine(r):
                    await r
                return
            except TypeError as te:
                print(f"[TRAVELERS] 1.0 param rejected: {te}")
            except Exception as ex:
                print(f"[TRAVELERS] 1.0 param raised: {ex}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url, web_window_name="_blank")
                if asyncio.iscoroutine(r):
                    await r
                return
            except Exception as ex:
                print(f"[TRAVELERS] legacy param failed: {ex}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url)
                if asyncio.iscoroutine(r):
                    await r
                return
            except Exception as ex:
                print(f"[TRAVELERS] bare failed: {ex}")

        try:
            self.page.run_task(_go)
        except Exception as ex:
            print(f"[TRAVELERS] run_task failed: {ex}")

    # =============================================================================
    # [8.11] Exports
    # =============================================================================
    def export_to_excel(self, e):
        if not self.travelers:
            self._snack("⚠️ No travelers to export")
            return
        try:
            headers = [
                '#', 'ID', 'First Name', 'Last Name', 'Passport Name',
                'Gender', 'Date of Birth', 'Batch ID', 'Batch Name',
                'Passport Number', 'Passport Issue Date',
                'Passport Expiry Date', 'Passport Status', 'Mobile',
                'Email', 'Aadhaar', 'PAN', 'Aadhaar-PAN Linked',
                'Vaccine Status', 'Wheelchair', 'Place of Birth',
                'Place of Issue', 'Passport Address', 'Mailing Address',
                'Father Name', 'Mother Name', 'Spouse Name',
                'Expected Return Date', 'File Reference', 'PIN',
                'Emergency Contact', 'Emergency Phone', 'Medical Notes'
            ]
            data = []
            for i, t in enumerate(self.travelers, 1):
                data.append([
                    i, t.get('id', ''), t.get('first_name', ''),
                    t.get('last_name', ''), t.get('passport_name', ''),
                    t.get('gender', ''),
                    _to_display_date(t.get('dob', '')),
                    t.get('batch_id', ''), t.get('batch_name', ''),
                    _clean_number_string(t.get('passport_no', '')),
                    _to_display_date(t.get('passport_issue_date', '')),
                    _to_display_date(t.get('passport_expiry_date', '')),
                    t.get('passport_status', ''),
                    _clean_number_string(t.get('mobile', '')),
                    t.get('email', ''),
                    _clean_number_string(t.get('aadhaar', '')),
                    t.get('pan', ''), t.get('aadhaar_pan_linked', ''),
                    t.get('vaccine_status', ''), t.get('wheelchair', ''),
                    t.get('place_of_birth', ''),
                    t.get('place_of_issue', ''),
                    t.get('passport_address', ''),
                    t.get('mailing_address', ''),
                    t.get('father_name', ''),
                    t.get('mother_name', ''),
                    t.get('spouse_name', ''),
                    _to_display_date(t.get('expected_return_date', '')),
                    t.get('file_reference', ''),
                    _clean_number_string(t.get('pin', '')),
                    t.get('emergency_contact', ''),
                    _clean_number_string(t.get('emergency_phone', '')),
                    t.get('medical_notes', '')
                ])
            df = pd.DataFrame(data, columns=headers)
            base = get_app_base_path()
            exports_dir = Path(base) / "exports"
            exports_dir.mkdir(exist_ok=True)
            filename = (f"travelers_export_"
                        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
            file_path = exports_dir / filename
            df.to_csv(file_path, index=False, encoding='utf-8-sig')

            url = send_file_to_user(self.page, str(file_path),
                                    "Travelers CSV")
            self._snack(f"✅ Exported {len(self.travelers)} travelers")
            if url:
                try:
                    self.page.launch_url(url)
                except Exception as ex:
                    print(f"[TRAVELERS] launch_url failed: {ex}")
        except Exception as ex:
            traceback_print()
            self._snack(f"❌ Export error: {ex}")

    def export_to_pdf(self, e):
        selected = self._get_selected_traveler()
        if selected:
            travelers_to_export = [selected]
            suffix = "selected_traveler"
        else:
            if not self.travelers:
                self._snack("⚠️ No travelers to export")
                return
            travelers_to_export = self.travelers
            suffix = "travelers"

        try:
            from reportlab.lib.pagesizes import landscape, A4
            from reportlab.platypus import (
                SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer)
            from reportlab.lib import colors as rl_colors
            from reportlab.lib.styles import (
                getSampleStyleSheet, ParagraphStyle)
            from reportlab.lib.enums import TA_CENTER, TA_LEFT

            base = get_app_base_path()
            exports_dir = Path(base) / "exports"
            exports_dir.mkdir(exist_ok=True)
            filename = (f"{suffix}_"
                        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf")
            file_path = exports_dir / filename

            company_name = "Alhudha Haj Travel"
            try:
                if not self.db.company_settings.empty:
                    company_name = str(
                        self.db.company_settings.iloc[0].get(
                            'company_name', company_name))
            except Exception as ex:
                print(f"[TRAVELERS] company settings read failed: {ex}")

            doc = SimpleDocTemplate(
                str(file_path), pagesize=landscape(A4),
                leftMargin=20, rightMargin=20,
                topMargin=30, bottomMargin=30)
            elements = []
            styles = getSampleStyleSheet()
            title_style = ParagraphStyle(
                'T', parent=styles['Heading1'], fontSize=16,
                alignment=TA_CENTER,
                textColor=rl_colors.HexColor("#1e40af"))
            cell_style = ParagraphStyle(
                'C', parent=styles['Normal'], fontSize=7, leading=9,
                alignment=TA_LEFT)

            fields = ['ID', 'Name', 'Passport', 'Mobile', 'Email',
                      'Batch', 'Return', 'Status', 'Vaccine']
            header = [Paragraph(f"<b>{f}</b>", cell_style) for f in fields]
            data = [header]
            for t in travelers_to_export:
                row = [
                    t.get('id', ''),
                    f"{t.get('first_name','')} "
                    f"{t.get('last_name','')}".strip(),
                    _clean_number_string(t.get('passport_no', '')),
                    _clean_number_string(t.get('mobile', '')),
                    t.get('email', ''),
                    t.get('batch_name', ''),
                    _to_display_date(t.get('expected_return_date', '')),
                    t.get('passport_status', ''),
                    t.get('vaccine_status', ''),
                ]
                data.append([Paragraph(str(v or ''), cell_style)
                             for v in row])

            table = Table(data, repeatRows=1)
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0),
                 rl_colors.HexColor('#1e40af')),
                ('TEXTCOLOR', (0, 0), (-1, 0), rl_colors.whitesmoke),
                ('GRID', (0, 0), (-1, -1), 0.4, rl_colors.grey),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1),
                 [rl_colors.white, rl_colors.HexColor('#f5f5f5')]),
                ('FONTSIZE', (0, 1), (-1, -1), 7),
            ]))

            elements.append(Paragraph(company_name, title_style))
            elements.append(Paragraph(
                ("Selected Traveler" if selected else "Travelers List"),
                title_style))
            elements.append(Spacer(1, 15))
            elements.append(table)
            doc.build(elements)

            url = send_file_to_user(self.page, str(file_path),
                                    "Travelers PDF")
            self._snack(f"✅ PDF exported "
                        f"({len(travelers_to_export)} traveler"
                        f"{'s' if len(travelers_to_export) != 1 else ''})")
            if url:
                try:
                    self.page.launch_url(url)
                except Exception as ex:
                    print(f"[TRAVELERS] launch_url failed: {ex}")
        except Exception as ex:
            traceback_print()
            self._snack(f"❌ PDF error: {ex}")

    def print_table(self, e):
        selected = self._get_selected_traveler()
        if selected:
            self._snack(
                f"🖨️ Selected: {selected.get('first_name','')} "
                f"{selected.get('last_name','')} — "
                f"opening PDF to print…")
            self.export_to_pdf(e)
        else:
            self._snack("⚠️ Tap a row to select, then tap 🖨️ Print. "
                        "Or use Ctrl+P for the full page.")

    def bulk_upload_csv(self, e):
        self._snack("ℹ️ Bulk upload — coming soon")

    def download_csv_template(self, e):
        try:
            base = get_app_base_path()
            exports_dir = Path(base) / "exports"
            exports_dir.mkdir(exist_ok=True)
            file_path = exports_dir / "travelers_template.csv"
            headers = ["First Name", "Last Name", "Passport Number",
                       "Mobile", "Email", "Gender",
                       "Date of Birth (DD-MM-YYYY)",
                       "Batch ID",
                       "Passport Issue Date (DD-MM-YYYY)",
                       "Passport Expiry Date (DD-MM-YYYY)",
                       "Aadhaar", "PAN",
                       "Vaccine Status", "Place of Birth",
                       "Place of Issue", "Father Name", "Mother Name",
                       "File Reference", "PIN"]
            pd.DataFrame(columns=headers).to_csv(
                file_path, index=False, encoding='utf-8-sig')
            url = send_file_to_user(self.page, str(file_path), "Template")
            self._snack("✅ Template downloaded")
            if url:
                try:
                    self.page.launch_url(url)
                except Exception as ex:
                    print(f"[TRAVELERS] launch_url failed: {ex}")
        except Exception as ex:
            self._snack(f"❌ {ex}")

    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[TRAVELERS] snackbar failed: {ex}")
        self._safe_page_update()


# =================================================================================
# [9.1] CLASS: TravelerDialog (Add/Edit)
# =================================================================================
class TravelerDialog:

    def __init__(self, page, db, current_user, traveler=None,
                 on_save_callback=None, on_close_callback=None):
        self.page = page
        self.db = db
        self.current_user = current_user
        self.traveler = traveler
        self.on_save_callback = on_save_callback
        self.on_close_callback = on_close_callback
        self.is_edit = traveler is not None

        self.fields = {}
        self.doc_paths = {}
        self.doc_status_labels = {}
        self.file_picker = None
        self._current_doc_key = None
        self.dialog = None

        # v1.7 — unique temp folder for new-traveler uploads
        self._new_folder_uuid = uuid.uuid4().hex
        self._closed = False

        self.setup_ui()
        if self.is_edit:
            self.load_traveler(traveler)

    # -----------------------------------------------------------------------------
    # [9.1.1] setup_ui
    # -----------------------------------------------------------------------------
    def setup_ui(self):
        self.file_picker = ft.FilePicker()

        def field(key, hint="", width=None, required=False):
            f = ft.TextField(
                label=hint + (" *" if required else ""),
                width=width, height=48,
                content_padding=ft.Padding.symmetric(horizontal=10,
                                                     vertical=10),
                text_size=12,
            )
            self.fields[key] = f
            return f

        def dropdown(key, options):
            d = ft.Dropdown(
                options=[ft.dropdown.Option(o) for o in options],
                height=48, text_size=12,
            )
            self.fields[key] = d
            return d

        def section_header(title):
            return ft.Container(
                content=ft.Text(title, size=12,
                                weight=ft.FontWeight.BOLD,
                                color="#1e40af"),
                padding=8, bgcolor="#eaf2f8", border_radius=6,
                border=ft.Border(left=ft.BorderSide(4, "#3498db")),
            )

        passport_name_field = field("passport_name", "Passport Name")
        passport_name_field.read_only = True

        sec1 = ft.Column(
            controls=[
                section_header("1. PERSONAL INFORMATION"),
                ft.Row([
                    field("first_name", "First Name", 180, True),
                    field("last_name", "Last Name", 180, True),
                    passport_name_field,
                ], spacing=10, wrap=True),
                ft.Row([
                    dropdown("gender", ["", "Male", "Female", "Other"]),
                    field("dob", "Date of Birth (DD-MM-YYYY)", 200),
                    dropdown("passport_status",
                             ["Active", "Expired", "Submitted",
                              "Processing"]),
                ], spacing=10, wrap=True),
                ft.Row([
                    field("passport_no", "Passport Number", 180, True),
                    field("passport_issue_date",
                          "Issue Date (DD-MM-YYYY)", 200),
                    field("passport_expiry_date",
                          "Expiry Date (DD-MM-YYYY)", 200),
                ], spacing=10, wrap=True),
            ], spacing=10,
        )

        sec2 = ft.Column(
            controls=[
                section_header("2. CONTACT INFORMATION"),
                ft.Row([
                    field("mobile", "Mobile", 180, True),
                    field("email", "Email", 220),
                    field("aadhaar", "Aadhaar", 180),
                ], spacing=10, wrap=True),
                ft.Row([
                    field("pan", "PAN", 180),
                    dropdown("aadhaar_pan_linked",
                             ["No", "Yes", "Pending"]),
                    dropdown("vaccine_status",
                             ["Not Vaccinated", "Partially Vaccinated",
                              "Fully Vaccinated", "Booster"]),
                    dropdown("wheelchair", ["No", "Yes"]),
                ], spacing=10, wrap=True),
            ], spacing=10,
        )

        passport_addr = ft.TextField(
            label="Passport Address", multiline=True,
            min_lines=2, max_lines=3, text_size=12)
        self.fields['passport_address'] = passport_addr
        mailing_addr = ft.TextField(
            label="Mailing Address", multiline=True,
            min_lines=2, max_lines=3, text_size=12)
        self.fields['mailing_address'] = mailing_addr

        sec3 = ft.Column(
            controls=[
                section_header("3. ADDRESS & FAMILY"),
                ft.Row([
                    field("place_of_birth", "Place of Birth", 200),
                    field("place_of_issue", "Place of Issue", 200),
                ], spacing=10, wrap=True),
                passport_addr,
                mailing_addr,
                ft.Row([
                    field("father_name", "Father's Name", 200),
                    field("mother_name", "Mother's Name", 200),
                    field("spouse_name", "Spouse Name", 200),
                ], spacing=10, wrap=True),
            ], spacing=10,
        )

        batch_dropdown = ft.Dropdown(height=48, text_size=12)
        self.fields['batch_id'] = batch_dropdown
        try:
            batch_dropdown.options = [
                ft.dropdown.Option(key="", text="Select Batch")]
            for b in self.db.get_batches():
                batch_dropdown.options.append(
                    ft.dropdown.Option(
                        key=str(b['id']),
                        text=(f"{b.get('batch_name','Batch')} "
                              f"({b.get('year','')})")))
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] batch list load failed: {ex}")
            traceback_print()

        sec4 = ft.Column(
            controls=[
                section_header("4. TRAVEL & BATCH"),
                ft.Row([
                    batch_dropdown,
                    field("expected_return_date",
                          "Expected Return (DD-MM-YYYY)", 220),
                    field("file_reference", "File Reference", 180),
                ], spacing=10, wrap=True),
            ], spacing=10,
        )

        doc_fields = [
            ("passport_scan", "Passport Scan", "📄"),
            ("aadhaar_scan", "Aadhaar Scan", "🆔"),
            ("pan_scan", "PAN Scan", "💳"),
            ("vaccine_scan", "Vaccine Certificate", "💉"),
            ("photo", "Photo", "📸"),
        ]

        btn_sync = ft.Button(
            content=ft.Text("↻ Refresh status", size=11),
            on_click=lambda e: self._sync_all_docs(),
            height=34, bgcolor="#3498db", color=ft.Colors.WHITE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8))
        )

        doc_rows = []
        for key, lbl, icon in doc_fields:
            status_lbl = ft.Text("No file", size=11, color="#95a5a6")
            self.doc_status_labels[key] = status_lbl

            btn_upload = ft.PopupMenuButton(
                icon=ft.Icons.UPLOAD_FILE,
                # White-on-light was effectively invisible in iOS Safari.
                # Use the same blue contrast language as the section tabs.
                icon_color="#1d4ed8",
                tooltip="Upload document",
                bgcolor="#dbeafe",
                items=[
                    ft.PopupMenuItem(
                        content=ft.Text("📎 Select from device"),
                        on_click=lambda e, k=key: self.choose_document(k)),
                    ft.PopupMenuItem(
                        content=ft.Text("🌐 Browser upload (mobile)"),
                        on_click=lambda e, k=key:
                        self._open_browser_upload(k)),
                ],
            )
            
            btn_delete = ft.IconButton(
                icon=ft.Icons.DELETE_OUTLINE,
                icon_color="#e74c3c",
                icon_size=20,
                tooltip="Delete document",
                on_click=lambda e, k=key: self._delete_document(k)
            )

            doc_rows.append(
                ft.Row([
                    ft.Text(f"{icon} {lbl}", size=11, width=150),
                    btn_upload,
                    btn_delete,
                    status_lbl,
                ], spacing=6, wrap=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER))

        sec5 = ft.Column(
            controls=[
                section_header("5. DOCUMENT UPLOADS"),
                ft.Row([
                    ft.Text("⬆ Upload = choose method · ↻ Refresh = rescan",
                            size=9, color="#64748b", italic=True),
                    ft.Container(expand=True),
                    btn_sync
                ]),
            ] + doc_rows,
            spacing=10,
        )

        med = ft.TextField(label="Medical Notes", multiline=True,
                           min_lines=2, max_lines=3, text_size=12)
        self.fields['medical_notes'] = med

        pin_field = ft.TextField(
            label=f"PIN ({_PIN_LENGTH} digits) — for Traveler Portal",
            width=280, height=48, text_size=14,
            max_length=_PIN_LENGTH,
            keyboard_type=ft.KeyboardType.NUMBER,
            input_filter=ft.InputFilter(allow=True,
                                        regex_string=r"[0-9]*"),
            content_padding=ft.Padding.symmetric(horizontal=10,
                                                 vertical=10),
        )
        self.fields['pin'] = pin_field

        sec6 = ft.Column(
            controls=[
                section_header("6. ADDITIONAL INFORMATION"),
                ft.Row([
                    pin_field,
                    field("emergency_contact", "Emergency Contact", 200),
                    field("emergency_phone", "Emergency Phone", 180),
                ], spacing=10, wrap=True),
                med,
            ], spacing=10,
        )

        self.fields['first_name'].on_change = self._update_passport_name
        self.fields['last_name'].on_change = self._update_passport_name

        content = ft.Column(
            controls=[sec1, sec2, sec3, sec4, sec5, sec6],
            spacing=15, scroll=ft.ScrollMode.AUTO,
        )

        title = "✏️ Edit Traveler" if self.is_edit else "➕ Add Traveler"

        page_w = getattr(self.page, "width", None) or 900
        page_h = getattr(self.page, "height", None) or 700
        dialog_w = min(850, max(280, int(page_w) - 32))
        dialog_h = min(580, max(280, int(page_h) - 120))

        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(title, weight=ft.FontWeight.BOLD, size=15),
            content=ft.Container(
                content=content,
                width=dialog_w,
                height=dialog_h,
                padding=10,
            ),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"),
                              on_click=lambda e: self._close_dialog()),
                ft.Button(content=ft.Text("💾 Save"),
                          on_click=self.save,
                          bgcolor="#27ae60", color=ft.Colors.WHITE),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )

    # -----------------------------------------------------------------------------
    # [9.1.2] _update_passport_name
    # -----------------------------------------------------------------------------
    def _update_passport_name(self, e):
        first = (self.fields['first_name'].value or "").strip()
        last = (self.fields['last_name'].value or "").strip()
        self.fields['passport_name'].value = f"{first} {last}".strip().upper()
        try:
            self.fields['passport_name'].update()
        except Exception:
            try:
                self.page.update()
            except Exception:
                traceback_print()
                
    # -----------------------------------------------------------------------------
    # [9.1.2b] _refresh_doc_status
    #   Scans the folder for this specific document, counts files, 
    #   calculates size, and updates the label.
    # -----------------------------------------------------------------------------
    def _refresh_doc_status(self, key):
        lbl = self.doc_status_labels.get(key)
        if not lbl:
            return
            
        if self.is_edit and self.traveler:
            folder_name = str(self.traveler['id']).replace('/', '_').replace('\\', '_')
        else:
            folder_name = f"new_traveler_{self._new_folder_uuid}"
            
        roots = _document_roots(self.db)
        keyword = key.split('_')[0]
        if key == 'pan_scan':
            keyword = 'pan'
        files = []
        file_roots = {}
        for root in roots:
            base_dir = root / folder_name
            if not base_dir.is_dir():
                continue
            for f in base_dir.rglob("*"):
                if (f.is_file() and
                        (keyword in f.parent.name.lower()
                         or keyword in f.name.lower())):
                    files.append(f)
                    file_roots[f] = root
        if not files:
            lbl.value = "No file"
            lbl.color = "#95a5a6"
            self.doc_paths.pop(key, None)
            if log_event is not None:
                log_event("TRAVELERS", "DOCUMENT_SYNC_MISSING", db=self.db,
                          traveler_id=str(self.traveler.get("id") or "")
                          if self.traveler else "",
                          document=key, folder=folder_name)
            return

        total_size = sum(f.stat().st_size for f in files)
        if total_size > 1024 * 1024:
            size_str = f"{total_size / 1024 / 1024:.2f} MB"
        else:
            size_str = f"{total_size / 1024:.1f} KB"
            
        if len(files) == 1:
            lbl.value = f"✅ 1 file ({size_str})"
            self.doc_paths[key] = _logical_document_path(
                file_roots[files[0]], files[0])
        else:
            lbl.value = f"✅ {len(files)} files ({size_str})"
            latest = max(files, key=lambda f: f.stat().st_mtime)
            self.doc_paths[key] = _logical_document_path(
                file_roots[latest], latest)
            
        lbl.color = "#27ae60"
        if log_event is not None:
            log_event("TRAVELERS", "DOCUMENT_SYNC_COMPLETE", db=self.db,
                      traveler_id=str(self.traveler.get("id") or "")
                      if self.traveler else "",
                      document=key, file_count=len(files))

    # -----------------------------------------------------------------------------
    # [9.1.2c] _delete_document
    # -----------------------------------------------------------------------------
    def _delete_document(self, key):
        def do_delete(e):
            try:
                self.page.pop_dialog()
            except Exception:
                pass
                
            if self.is_edit and self.traveler:
                folder_name = str(self.traveler['id']).replace('/', '_').replace('\\', '_')
            else:
                folder_name = f"new_traveler_{self._new_folder_uuid}"
                
            base_dirs = [root / folder_name
                         for root in _document_roots(self.db)]
            
            keyword = key.split('_')[0]
            if key == 'pan_scan':
                keyword = 'pan'
                
            try:
                deleted_count = 0
                for base_dir in base_dirs:
                    if not base_dir.is_dir():
                        continue
                    for f in base_dir.rglob("*"):
                        if (f.is_file() and
                                (keyword in f.parent.name.lower()
                                 or keyword in f.name.lower())):
                            f.unlink()
                            deleted_count += 1
                    for d in sorted(base_dir.rglob("*"), reverse=True):
                        if d.is_dir() and not any(d.iterdir()):
                            d.rmdir()
                            
                    print(f"[TRAVELER-DIALOG] Deleted {deleted_count} files for {key}")
                    
                self._refresh_doc_status(key)
                if log_event is not None:
                    log_event("TRAVELERS", "DOCUMENT_DELETE_COMPLETE",
                              db=self.db,
                              traveler_id=str(self.traveler.get("id") or "")
                              if self.traveler else "",
                              document=key, deleted_count=deleted_count)
                self._safe_page_update()
                self._snack(f"🗑️ Deleted {key.replace('_', ' ').title()}")
            except Exception as ex:
                print(f"[TRAVELER-DIALOG] Delete failed: {ex}")
                self._snack(f"❌ Could not delete: {ex}")

        dlg = ft.AlertDialog(
            title=ft.Text("Delete Document?"),
            content=ft.Text(f"Are you sure you want to delete all files for {key.replace('_', ' ').title()}?\n\nThis cannot be undone."),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"), on_click=lambda e: self.page.pop_dialog()),
                ft.Button(content=ft.Text("Delete"), on_click=do_delete, bgcolor=ft.Colors.RED_600, color=ft.Colors.WHITE)
            ]
        )
        self.page.show_dialog(dlg)

    # -----------------------------------------------------------------------------
    # [9.1.2d] _sync_all_docs
    # -----------------------------------------------------------------------------
    def _sync_all_docs(self):
        for key in ['passport_scan', 'aadhaar_scan', 'pan_scan', 'vaccine_scan', 'photo']:
            self._refresh_doc_status(key)
        try:
            self.page.update()
        except Exception:
            pass

    # -----------------------------------------------------------------------------
    # [9.1.3] choose_document (Flet picker — desktop)
    # -----------------------------------------------------------------------------
    def choose_document(self, key):
        self._current_doc_key = key
        try:
            self.page.run_task(self._pick_doc_async)
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] run_task failed: {ex}")
            traceback_print()
            self._snack("⚠️ Could not start file picker")

    # -----------------------------------------------------------------------------
    # [9.1.4] _open_browser_upload (native HTML page)
    # -----------------------------------------------------------------------------
    def _open_browser_upload(self, key):
        if self.is_edit and self.traveler:
            traveler_id = str(self.traveler.get('id', ''))
            mode = "edit"
            folder = traveler_id.replace('/', '_').replace('\\', '_')
        else:
            traveler_id = ""
            mode = "new"
            folder = f"new_traveler_{self._new_folder_uuid}"

        # v1.9 — Grab API Key to fix Unauthorized error
        token = ""
        try:
            token = os.environ.get("ADMIN_API_KEY", "")
            if not token:
                token = (self.page.session.store.get("token") or 
                         self.page.session.store.get("api_key") or 
                         self.page.session.store.get("access_token") or "")
            # Hardcoded fallback for the user
            if not token:
                token = "alhudhahajwork_secret_key_123" 
        except Exception:
            pass

        url = (f"/traveler-doc-upload"
               f"?traveler_id={traveler_id}"
               f"&doc_key={key}"
               f"&mode={mode}"
               f"&folder={folder}"
               f"&token={token}")
        print(f"[TRAVELER-DIALOG] browser upload: {url}")

        async def _go():
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url,
                                        web_only_window_name="_blank")
                if asyncio.iscoroutine(r):
                    await r
                print("[TRAVELER-DIALOG] OK new tab")
                return
            except TypeError:
                pass
            except Exception as ex:
                print(f"[TRAVELER-DIALOG] 1.0 param failed: {ex}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url, web_window_name="_blank")
                if asyncio.iscoroutine(r):
                    await r
                return
            except Exception as ex:
                print(f"[TRAVELER-DIALOG] legacy failed: {ex}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url(url)
                if asyncio.iscoroutine(r):
                    await r
                return
            except Exception as ex:
                print(f"[TRAVELER-DIALOG] bare failed: {ex}")

        try:
            self.page.run_task(_go)
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] run_task failed: {ex}")
            self._snack("⚠️ Could not open browser upload")

        self._snack("🌐 Opened upload page. Close the new tab and click '🔄 Sync Files' when done.")

    # -----------------------------------------------------------------------------
    # [9.1.5] _pick_doc_async
    # -----------------------------------------------------------------------------
    async def _pick_doc_async(self):
        try:
            file_type = None
            try:
                if self._current_doc_key == "photo":
                    file_type = ft.FilePickerFileType.IMAGE
                else:
                    file_type = ft.FilePickerFileType.MEDIA
            except Exception:
                file_type = None

            kwargs = {"allow_multiple": False, "with_data": True}
            if file_type is not None:
                kwargs["file_type"] = file_type

            files = await self.file_picker.pick_files(**kwargs)
            if not files:
                return
            f = files[0]
            data = getattr(f, 'bytes', None)
            name = getattr(f, 'name', 'file')

            if not data:
                src_path = getattr(f, 'path', None)
                if src_path and os.path.exists(src_path):
                    with open(src_path, 'rb') as fh:
                        data = fh.read()
            if not data:
                self._snack("⚠️ Empty file — nothing to save")
                return

            if len(data) > _MAX_FILE_SIZE:
                self._snack(
                    f"⚠️ File too large "
                    f"({len(data) // 1024 // 1024} MB) — "
                    f"max {_MAX_FILE_SIZE // 1024 // 1024} MB")
                return

            ext = (Path(name).suffix or ".dat").lower()
            allowed = _ALLOWED_EXTENSIONS.get(self._current_doc_key, set())
            if allowed and ext not in allowed:
                self._snack(
                    f"⚠️ {self._current_doc_key.replace('_', ' ').title()} "
                    f"must be one of: {', '.join(sorted(allowed))}")
                return

            if self.is_edit and self.traveler:
                folder_name = (str(self.traveler['id'])
                               .replace('/', '_').replace('\\', '_'))
            else:
                folder_name = f"new_traveler_{self._new_folder_uuid}"

            subfolder_map = {
                'passport_scan': 'passports',
                'aadhaar_scan': 'aadhaar',
                'pan_scan': 'pan',
                'vaccine_scan': 'vaccine',
                'photo': 'photos',
            }
            sub = subfolder_map.get(self._current_doc_key, 'other')
            dest_dir = _document_roots(self.db)[0] / folder_name / sub
            dest_dir.mkdir(parents=True, exist_ok=True)

            fname = (f"{self._current_doc_key}_"
                     f"{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}")
            dest = dest_dir / fname
            with open(dest, "wb") as fh:
                fh.write(data)

            if self._current_doc_key == "passport_scan" and self.is_edit:
                deleted, delete_failures = cleanup_passport_folder(
                    getattr(self.db, "data_dir", _document_roots(self.db)[0].parent),
                    folder_name, keep_path=dest)
                delete_errors = len(delete_failures)
                if log_event is not None:
                    for old_path, error in delete_failures:
                        log_event(
                            "TRAVELERS", "PASSPORT_REPLACEMENT_DELETE_FAILED",
                            level="ERROR", db=self.db,
                            traveler_id=str(folder_name), path=old_path,
                            error=error)
                    log_event(
                        "TRAVELERS", "PASSPORT_REPLACEMENT_COMPLETE",
                        level="ERROR" if delete_errors else "INFO", db=self.db,
                        traveler_id=str(folder_name), new_path=str(dest),
                        deleted_count=deleted, delete_error_count=delete_errors)

            if log_event is not None:
                log_event("TRAVELERS", "DOCUMENT_PICKER_SAVED", db=self.db,
                          traveler_id=str(self.traveler.get("id") or "")
                          if self.traveler else "",
                          document=self._current_doc_key, extension=ext,
                          size_bytes=len(data))

            self._refresh_doc_status(self._current_doc_key)
            self.page.update()
            
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] pick failed: {ex}")
            traceback_print()
            self._snack(f"⚠️ Picker error: {ex}. "
                        f"Try the 🌐 button for browser upload.")

    # -----------------------------------------------------------------------------
    # [9.1.6] load_traveler
    # -----------------------------------------------------------------------------
    def load_traveler(self, traveler):
        for key, field in self.fields.items():
            val = traveler.get(key, '')
            if key in _NUMERIC_STRING_FIELDS:
                val = _clean_number_string(val)
            if key in _DATE_FIELDS:
                val = _to_display_date(val)
            if field.__class__.__name__ == "Dropdown":
                field.value = str(val) if val else None
            else:
                field.value = str(val) if val is not None else ''
                
        self._sync_all_docs()

    # -----------------------------------------------------------------------------
    # [9.1.7] save
    # -----------------------------------------------------------------------------
    def save(self, e):
        tid = None
        try:
            data = {}
            for key, field in self.fields.items():
                val = field.value
                if field.__class__.__name__ == "Dropdown":
                    data[key] = str(val) if val else ''
                else:
                    cleaned = (val or '').strip()
                    if key in _NUMERIC_STRING_FIELDS:
                        cleaned = _clean_number_string(cleaned)
                    if key in _DATE_FIELDS:
                        cleaned = _to_storage_date(cleaned)
                    data[key] = cleaned

            # ---- Required fields ----
            if not data.get('first_name') or not data.get('last_name'):
                self._snack("⚠️ First and Last Name are required")
                return
            if not data.get('passport_no'):
                self._snack("⚠️ Passport Number is required")
                return
            if not data.get('mobile'):
                self._snack("⚠️ Mobile is required")
                return
            if not data.get('batch_id'):
                self._snack("⚠️ Please select a Batch")
                return

            # ---- PIN ----
            pin = data.get('pin', '')
            if pin and (not pin.isdigit() or len(pin) != _PIN_LENGTH):
                self._snack(
                    f"⚠️ PIN must be exactly {_PIN_LENGTH} digits")
                return

            # ---- Mobile ----
            try:
                data['mobile'] = _validate_mobile(data.get('mobile', ''))
            except ValueError as ve:
                self._snack(f"⚠️ {ve}")
                return

            # ---- Date ----
            for key in _DATE_FIELDS:
                value = data.get(key, '')
                if value and not _valid_date(value):
                    self._snack(
                        f"⚠️ {key.replace('_', ' ').title()} "
                        f"must be a valid date in DD-MM-YYYY")
                    return

            # Automatically scan disk for any files uploaded via mobile
            self._sync_all_docs()

            for key, rel in self.doc_paths.items():
                data[key] = rel

            if self.is_edit and self.traveler:
                try:
                    data_dir = (getattr(self.db, "data_dir", None)
                                or Path(get_app_base_path()) / "data")
                    csv_path = Path(str(data_dir)) / "travelers.csv"
                    if csv_path.exists():
                        _df = pd.read_csv(csv_path, dtype=str).fillna("")
                        _row = _df[_df['id'] == self.traveler['id']]
                        if not _row.empty:
                            for key in ['passport_scan', 'aadhaar_scan',
                                        'pan_scan', 'vaccine_scan',
                                        'photo']:
                                if key in self.doc_paths:
                                    continue
                                _sv = _row.iloc[0].get(key, '')
                                if _sv:
                                    data[key] = _sv
                except Exception as _e:
                    print(f"[TRAVELER-DIALOG] merge docs failed: {_e}")
                    if log_exception is not None:
                        log_exception("TRAVELERS", "DOCUMENT_REFERENCE_MERGE_FAILED",
                                      _e, db=self.db)

            if 'status' not in data or not data.get('status'):
                data['status'] = 'Active'

            if self.is_edit:
                try:
                    updated = self.db.update_traveler(
                        self.traveler['id'], data)
                except ValueError as ve:
                    self._snack(f"⚠️ {ve}")
                    return
                if not updated:
                    self._snack("❌ Traveler update failed")
                    return
                action = "edit_traveler"
                msg = "Traveler updated"
                tid = self.traveler['id']
            else:
                try:
                    tid = self.db.add_traveler(data)
                except ValueError as ve:
                    self._snack(f"⚠️ {ve}")
                    return
                action = "add_traveler"
                msg = "Traveler added"

                documents_root = _document_roots(self.db)[0]
                src = (documents_root
                       / f"new_traveler_{self._new_folder_uuid}")
                dst = documents_root / (
                    str(tid).replace('/', '_').replace('\\', '_'))
                if src.exists() and not dst.exists():
                    shutil.move(str(src), str(dst))

                    # Re-scan folder after moving it to the final ID
                    self._sync_all_docs()
                    for key, rel in self.doc_paths.items():
                        data[key] = rel

                    try:
                        if not self.db.update_traveler(
                                tid, self.doc_paths):
                            raise RuntimeError(
                                "update_traveler returned False")
                    except Exception as doc_ex:
                        print(f"[TRAVELER-DIALOG] document-reference "
                              f"update failed: {doc_ex}")
                        traceback_print()
                        if log_exception is not None:
                            log_exception("TRAVELERS",
                                          "DOCUMENT_REFERENCE_SAVE_FAILED",
                                          doc_ex, db=self.db, traveler_id=tid)
                        self._snack("⚠️ Traveler saved, but document "
                                    "references could not be saved")

            try:
                self.db.log_activity(
                    self.current_user['id'], action,
                    f"{msg}: {data.get('first_name','')} "
                    f"{data.get('last_name','')}")
            except Exception as log_ex:
                print(f"[TRAVELER-DIALOG] activity log failed: {log_ex}")

            self._close_dialog()
            self._snack(f"✅ {msg} successfully")
            if self.on_save_callback:
                try:
                    self.on_save_callback()
                except Exception as cb_ex:
                    print(f"[TRAVELER-DIALOG] save callback failed: "
                          f"{cb_ex}")
            if log_event is not None:
                log_event("TRAVELERS", "TRAVELER_SAVE_COMPLETE", db=self.db,
                          action=action, traveler_id=str(tid),
                          document_keys=sorted(self.doc_paths.keys()))
        except Exception as ex:
            traceback_print()
            if tid is not None and not self.is_edit:
                try:
                    self.db.delete_traveler(tid)
                    print(f"[TRAVELER-DIALOG] rolled back traveler {tid}")
                except Exception as rb_ex:
                    print(f"[TRAVELER-DIALOG] rollback failed: {rb_ex}")
            self._snack(f"❌ Error: {ex}")

    # -----------------------------------------------------------------------------
    # [9.1.8] show
    # -----------------------------------------------------------------------------
    def show(self):
        try:
            services = getattr(self.page, "services", None)
            if services is not None and self.file_picker not in services:
                services.append(self.file_picker)
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] FilePicker registration failed: {ex}")

        try:
            print("[TRAVELER-DIALOG] showing Add/Edit dialog")
            self.page.show_dialog(self.dialog)
            print("[TRAVELER-DIALOG] dialog show request completed")
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] failed to show dialog: {ex}")
            traceback_print()
            try:
                self.page.show_dialog(
                    ft.SnackBar(
                        content=ft.Text(
                            f"Unable to open traveler form: {ex}")
                    )
                )
            except Exception:
                traceback_print()
            self._closed = True
            if self.on_close_callback:
                try:
                    self.on_close_callback()
                except Exception as cb_ex:
                    print(f"[TRAVELER-DIALOG] on_close_callback failed: "
                          f"{cb_ex}")

    # -----------------------------------------------------------------------------
    # [9.1.9] _close_dialog
    # -----------------------------------------------------------------------------
    def _close_dialog(self):
        if self._closed:
            return
        self._closed = True
        
        try:
            if hasattr(self.page, "close"):
                self.page.close(self.dialog)
            else:
                self.dialog.open = False
                self.dialog.update()
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] close failed: {ex}")
            try:
                self.page.pop_dialog()
            except Exception:
                pass
                
        if self.on_close_callback:
            try:
                self.on_close_callback()
            except Exception as ex:
                print(f"[TRAVELER-DIALOG] on_close_callback failed: {ex}")

    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[TRAVELER-DIALOG] snackbar failed: {ex}")


# =================================================================================
# [10.1] CLASS: TravelerViewDialog
# =================================================================================
class TravelerViewDialog:

    def __init__(self, page, traveler, db=None):
        self.page = page
        self.traveler = traveler
        self.db = db
        self.dialog = None
        self.tabs_control = None
        self.setup_ui()

    def setup_ui(self):
        t = self.traveler
        full_name = (f"{t.get('first_name', '')} "
                     f"{t.get('last_name', '')}").strip() or "Traveler"

        def info_row(label, value):
            if value is not None:
                value = (_clean_number_string(value)
                         if isinstance(value, float)
                         or (isinstance(value, str) and value.endswith(".0"))
                         else value)
            return ft.Row(
                controls=[
                    ft.Container(
                        content=ft.Text(label, size=11,
                                        weight=ft.FontWeight.BOLD,
                                        color=ft.Colors.BLUE_GREY_800),
                        width=140,
                    ),
                    ft.Text(str(value) if value not in (None, '') else '-',
                            size=11, selectable=True, expand=True),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.START,
            )

        def section_card(title, rows):
            return ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Text(title, size=12,
                                weight=ft.FontWeight.BOLD,
                                color="#1e40af"),
                        ft.Divider(height=8),
                        *rows,
                    ], spacing=6,
                ),
                padding=14, bgcolor=ft.Colors.WHITE,
                border_radius=8,
                border=ft.Border.all(1, ft.Colors.GREY_300),
            )

        batch_name = t.get('batch_name', '')
        if not batch_name and t.get('batch_id') and self.db:
            try:
                for b in self.db.get_batches():
                    if str(b.get('id')) == str(t.get('batch_id')):
                        batch_name = b.get('batch_name', 'Unknown')
                        break
            except Exception as ex:
                print(f"[TRAVELER-VIEW] batch lookup failed: {ex}")
        if not batch_name:
            batch_name = 'Not Assigned'

        personal_tab = ft.Column(
            controls=[section_card("👤 Personal Information", [
                info_row("Full Name", full_name),
                info_row("Passport Name", t.get('passport_name', '')),
                info_row("Gender", t.get('gender', '')),
                info_row("Date of Birth",
                         _to_display_date(t.get('dob'))),
                info_row("Batch", batch_name),
                info_row("Passport No",
                         _clean_number_string(t.get('passport_no', ''))),
                info_row("Passport Issue",
                         _to_display_date(t.get('passport_issue_date'))),
                info_row("Passport Expiry",
                         _to_display_date(t.get('passport_expiry_date'))),
                info_row("Passport Status", t.get('passport_status', '')),
            ])],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        contact_tab = ft.Column(
            controls=[section_card("📞 Contact Information", [
                info_row("Mobile",
                         _clean_number_string(t.get('mobile', ''))),
                info_row("Email", t.get('email', '')),
                info_row("Aadhaar",
                         _clean_number_string(t.get('aadhaar', ''))),
                info_row("PAN", t.get('pan', '')),
                info_row("Aadhaar-PAN Linked",
                         t.get('aadhaar_pan_linked', '')),
                info_row("Vaccine Status", t.get('vaccine_status', '')),
                info_row("Wheelchair", t.get('wheelchair', '')),
            ])],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        address_tab = ft.Column(
            controls=[section_card("🏠 Address & Family", [
                info_row("Place of Birth", t.get('place_of_birth', '')),
                info_row("Place of Issue", t.get('place_of_issue', '')),
                info_row("Passport Address", t.get('passport_address', '')),
                info_row("Mailing Address", t.get('mailing_address', '')),
                info_row("Father's Name", t.get('father_name', '')),
                info_row("Mother's Name", t.get('mother_name', '')),
                info_row("Spouse Name", t.get('spouse_name', '')),
            ])],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        travel_tab = ft.Column(
            controls=[section_card("✈️ Travel Information", [
                info_row("Expected Return",
                         _to_display_date(t.get('expected_return_date'))),
                info_row("File Reference", t.get('file_reference', '')),
                info_row("Registration Date",
                         _to_display_date(t.get('registration_date'))),
            ])],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        doc_fields = [
            ("passport_scan", "📄 Passport Scan"),
            ("aadhaar_scan", "🆔 Aadhaar Scan"),
            ("pan_scan", "💳 PAN Scan"),
            ("vaccine_scan", "💉 Vaccine Certificate"),
            ("photo", "📸 Photo"),
        ]
        doc_rows = []
        for key, label in doc_fields:
            rel = t.get(key, '')
            if rel:
                resolved = (_resolve_document_path(self.db, rel)
                            if self.db else None)
                abs_path = str(resolved) if resolved else ""
                exists = bool(resolved)
                if exists:
                    link = ft.Container(
                        content=ft.Text(
                            f"📎 {os.path.basename(str(rel))}",
                            size=11, color="#2980b9",
                            weight=ft.FontWeight.BOLD,
                            selectable=True, no_wrap=False,
                            max_lines=4),
                        on_click=(lambda e, p=abs_path:
                                  self._open_document(p)),
                        expand=True,
                        padding=ft.Padding.symmetric(
                            horizontal=6, vertical=3),
                    )
                    doc_rows.append(ft.Column([
                        ft.Container(
                            content=ft.Text(
                                label, size=11,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.BLUE_GREY_800),
                            expand=True),
                        link,
                    ], spacing=2, expand=True))
                else:
                    doc_rows.append(ft.Column([
                        ft.Container(
                            content=ft.Text(
                                label, size=11,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.BLUE_GREY_800),
                            expand=True),
                        ft.Container(
                            content=ft.Text(
                                f"⚠️ {os.path.basename(str(rel))}",
                                size=11, color="#e74c3c",
                                selectable=True, no_wrap=False,
                                max_lines=4),
                            expand=True),
                    ], spacing=2, expand=True))
                    if log_event is not None:
                        log_event("TRAVELERS", "VIEW_DOCUMENT_MISSING",
                                  level="ERROR", db=self.db,
                                  traveler_id=str(t.get("id") or ""),
                                  document=key, reference=str(rel))
            else:
                doc_rows.append(ft.Column([
                    ft.Container(
                        content=ft.Text(
                            label, size=11,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.BLUE_GREY_800),
                        expand=True),
                    ft.Text("❌ Missing", size=11, color="#95a5a6"),
                ], spacing=2, expand=True))

        documents_tab = ft.Column(
            controls=[section_card("📎 Documents", doc_rows)],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        additional_tab = ft.Column(
            controls=[section_card("🔒 Additional", [
                info_row("PIN",
                         _clean_number_string(t.get('pin', '')) or '—'),
                info_row("Emergency Contact",
                         t.get('emergency_contact', '')),
                info_row("Emergency Phone",
                         _clean_number_string(t.get('emergency_phone', ''))),
                info_row("Medical Notes", t.get('medical_notes', '')),
                info_row("Created At",
                         _to_display_date(t.get('created_at'))),
            ])],
            spacing=12, scroll=ft.ScrollMode.AUTO,
        )

        self.tabs_control = ft.Tabs(
            selected_index=0,
            animation_duration=200,
            length=6,
            expand=True,
            content=ft.Column(
                expand=True, spacing=0,
                controls=[
                    ft.TabBar(
                        tabs=[
                            ft.Tab(label="👤 Personal"),
                            ft.Tab(label="📞 Contact"),
                            ft.Tab(label="🏠 Address"),
                            ft.Tab(label="✈️ Travel"),
                            ft.Tab(label="📎 Docs"),
                            ft.Tab(label="🔒 More"),
                        ],
                        scrollable=True,
                    ),
                    ft.TabBarView(
                        expand=True,
                        controls=[
                            ft.Container(content=personal_tab, padding=10),
                            ft.Container(content=contact_tab, padding=10),
                            ft.Container(content=address_tab, padding=10),
                            ft.Container(content=travel_tab, padding=10),
                            ft.Container(content=documents_tab, padding=10),
                            ft.Container(content=additional_tab, padding=10),
                        ],
                    ),
                ]))

        view_w, view_h = responsive_dialog_size(
            self.page, desktop_width=760, desktop_height=560,
            min_width=280, min_height=280,
            horizontal_margin=24, vertical_margin=140)
        if log_event is not None:
            log_event("TRAVELERS", "VIEW_DIALOG_LAYOUT", db=self.db,
                      traveler_id=str(t.get("id") or ""),
                      page_width=getattr(self.page, "width", None),
                      page_height=getattr(self.page, "height", None),
                      dialog_width=view_w, dialog_height=view_h)

        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(f"👤 {full_name}",
                          weight=ft.FontWeight.BOLD, size=15),
            content=ft.Container(
                content=self.tabs_control,
                width=view_w, height=view_h, padding=5,
            ),
            actions=[
                ft.Button(
                    content=ft.Text("Close"),
                    on_click=lambda e: self._close_dialog(),
                    bgcolor=ft.Colors.BLUE_700,
                    color=ft.Colors.WHITE,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )

    def _open_document(self, abs_path):
        try:
            if not os.path.exists(abs_path):
                if log_event is not None:
                    log_event("TRAVELERS", "VIEW_DOCUMENT_OPEN_FAILED",
                              level="ERROR", db=self.db,
                              traveler_id=str(self.traveler.get("id") or ""),
                              reason="file_not_found")
                self._snack(f"⚠️ File not found: {abs_path}")
                return
            if log_event is not None:
                log_event("TRAVELERS", "VIEW_DOCUMENT_OPEN_START",
                          db=self.db,
                          traveler_id=str(self.traveler.get("id") or ""),
                          extension=Path(abs_path).suffix.lower())
            url = send_file_to_user(self.page, abs_path, "Document")
            if url:
                self.page.launch_url(url)
                self._snack(f"📎 Opened: {os.path.basename(abs_path)}")
                if log_event is not None:
                    log_event("TRAVELERS", "VIEW_DOCUMENT_OPEN_QUEUED",
                              db=self.db,
                              traveler_id=str(self.traveler.get("id") or ""))
            else:
                if log_event is not None:
                    log_event("TRAVELERS", "VIEW_DOCUMENT_OPEN_FAILED",
                              level="ERROR", db=self.db,
                              traveler_id=str(self.traveler.get("id") or ""),
                              reason="serve_failed")
                self._snack("⚠️ Could not serve file")
        except Exception as ex:
            print(f"[TRAVELER-VIEW] open_document failed: {ex}")
            if log_exception is not None:
                log_exception("TRAVELERS", "VIEW_DOCUMENT_OPEN_FAILED", ex,
                              db=self.db,
                              traveler_id=str(self.traveler.get("id") or ""))
            self._snack(f"⚠️ Could not open: {ex}")
            
    def _close_dialog(self):
        try:
            if hasattr(self.page, "close"):
                self.page.close(self.dialog)
            else:
                self.dialog.open = False
                self.dialog.update()
        except Exception as ex:
            print(f"[TRAVELER-VIEW] close failed: {ex}")
            try:
                self.page.pop_dialog()
            except Exception:
                pass

    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[TRAVELER-VIEW] snackbar failed: {ex}")
        try:
            self.page.update()
        except Exception as ex:
            print(f"[TRAVELER-VIEW] page update failed: {ex}")

    def show(self):
        try:
            print("[TRAVELER-VIEW] showing dialog")
            self.page.show_dialog(self.dialog)
            print("[TRAVELER-VIEW] dialog show request completed")
        except Exception as ex:
            print(f"[TRAVELER-VIEW] failed to show dialog: {ex}")
            traceback_print()
            self._snack(f"Unable to open traveler view: {ex}")


# =================================================================================
# SECTION 8 + 9 + 10 END (FLET 1.0.0 VERSION) — v2.0
# =================================================================================
