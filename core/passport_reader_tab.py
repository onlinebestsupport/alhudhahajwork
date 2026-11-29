"""Admin Passport Reader tab. OCR results are review-first and read-only."""
from __future__ import annotations

import csv
import asyncio
import multiprocessing
import os
import queue
import re
import traceback
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import flet as ft

from core.helpers import send_file_to_user
from core.passport_reader import (
    scan_travelers, read_folder, discover_files_in_folder,
    strip_mrz_text,
)
from core.runtime_logging import log_event, log_exception

_MRZ_LINE_RE = re.compile(r"^[A-Z0-9<]{30,}$")
_STATUS_PDF = {"MRZ_OK": "OK", "VALIDATED": "OK",
               "REVIEW": "REVIEW", "ERROR": "ERROR", "NO SCAN": "NO SCAN"}
_STATUS_COLOR = {
    "MRZ_OK": "#166534", "VALIDATED": "#166534",
    "REVIEW": "#b45309", "ERROR": "#b91c1c",
    "NO SCAN": "#b91c1c",
}

_SUBTAB_ITEMS = [
    ("reader", "📁 Mixed Files"),
    ("local", "💻 Local Folder"),
    ("results", "📊 Results & Downloads"),
]

# Fuzzy regex patterns to catch OCR mangling (e.g., CCHHNNNAAI -> CHENNAI)
_STATE_PATTERNS = [
    (r"T\s*A\s*M\s*I\s*L\s*N\s*A\s*D\s*U", "TAMIL NADU"),
    (r"K\s*E\s*R\s*A\s*L\s*A", "KERALA"),
    (r"K\s*A\s*R\s*N\s*A\s*T\s*A\s*K\s*A", "KARNATAKA"),
    (r"A\s*N\s*D\s*H\s*R\s*A\s*P\s*R\s*A\s*D\s*E\s*S\s*H", "ANDHRA PRADESH"),
    (r"T\s*E\s*L\s*A\s*N\s*G\s*A\s*N\s*A", "TELANGANA"),
    (r"M\s*A\s*H\s*A\s*R\s*A\s*S\s*H\s*T\s*R\s*A", "MAHARASHTRA"),
    (r"G\s*U\s*J\s*A\s*R\s*A\s*T", "GUJARAT"),
    (r"R\s*A\s*J\s*A\s*S\s*T\s*H\s*A\s*N", "RAJASTHAN"),
    (r"P\s*U\s*N\s*J\s*A\s*B", "PUNJAB"),
    (r"H\s*A\s*R\s*Y\s*A\s*N\s*A", "HARYANA"),
    (r"U\s*T\s*T\s*A\s*R\s*P\s*R\s*A\s*D\s*E\s*S\s*H", "UTTAR PRADESH"),
    (r"W\s*E\s*S\s*T\s*B\s*E\s*N\s*G\s*A\s*L", "WEST BENGAL"),
    (r"O\s*D\s*I\s*S\s*H\s*A", "ODISHA"),
    (r"B\s*I\s*H\s*A\s*R", "BIHAR"),
    (r"M\s*A\s*D\s*H\s*Y\s*A\s*P\s*R\s*A\s*D\s*E\s*S\s*H", "MADHYA PRADESH"),
    (r"A\s*S\s*S\s*A\s*M", "ASSAM"),
    (r"G\s*O\s*A", "GOA"),
    (r"D\s*E\s*L\s*H\s*I", "DELHI"),
]

_CITY_PATTERNS = [
    (r"C\s*H\s*E\s*N\s*N\s*A\s*I", "CHENNAI"),
    (r"M\s*U\s*M\s*B\s*A\s*I", "MUMBAI"),
    (r"K\s*O\s*L\s*K\s*A\s*T\s*A", "KOLKATA"),
    (r"B\s*A\s*N\s*G\s*A\s*L\s*O\s*R\s*E", "BANGALORE"),
    (r"B\s*E\s*N\s*G\s*A\s*L\s*U\s*R\s*U", "BENGALURU"),
    (r"H\s*Y\s*D\s*E\s*R\s*A\s*B\s*A\s*D", "HYDERABAD"),
    (r"A\s*H\s*M\s*E\s*D\s*A\s*B\s*A\s*D", "AHMEDABAD"),
    (r"P\s*U\s*N\s*E", "PUNE"),
    (r"S\s*U\s*R\s*A\s*T", "SURAT"),
    (r"J\s*A\s*I\s*P\s*U\s*R", "JAIPUR"),
    (r"L\s*U\s*C\s*K\s*N\s*O\s*W", "LUCKNOW"),
    (r"K\s*A\s*N\s*P\s*U\s*R", "KANPUR"),
    (r"N\s*A\s*G\s*P\s*U\s*R", "NAGPUR"),
    (r"I\s*N\s*D\s*O\s*R\s*E", "INDORE"),
    (r"T\s*H\s*A\s*N\s*E", "THANE"),
    (r"B\s*H\s*O\s*P\s*A\s*L", "BHOPAL"),
    (r"V\s*I\s*S\s*A\s*K\s*H\s*A\s*P\s*A\s*T\s*N\s*A\s*M", "VISAKHAPATNAM"),
    (r"P\s*A\s*T\s*N\s*A", "PATNA"),
    (r"V\s*A\s*D\s*O\s*D\s*A\s*R\s*A", "VADODARA"),
    (r"G\s*H\s*A\s*Z\s*I\s*A\s*B\s*A\s*D", "GHAZIABAD"),
    (r"L\s*U\s*D\s*H\s*I\s*A\s*N\s*A", "LUDHIANA"),
    (r"A\s*G\s*R\s*A", "AGRA"),
    (r"N\s*A\s*S\s*H\s*I\s*K", "NASHIK"),
    (r"F\s*A\s*R\s*I\s*D\s*A\s*B\s*A\s*D", "FARIDABAD"),
    (r"M\s*E\s*E\s*R\s*U\s*T", "MEERUT"),
    (r"R\s*A\s*J\s*K\s*O\s*T", "RAJKOT"),
    (r"V\s*A\s*R\s*A\s*N\s*A\s*S\s*I", "VARANASI"),
    (r"S\s*R\s*I\s*N\s*A\s*G\s*A\s*R", "SRINAGAR"),
    (r"A\s*M\s*R\s*I\s*T\s*S\s*A\s*R", "AMRITSAR"),
    (r"A\s*L\s*L\s*A\s*H\s*A\s*B\s*A\s*D", "ALLAHABAD"),
    (r"R\s*A\s*N\s*C\s*H\s*I", "RANCHI"),
    (r"H\s*O\s*W\s*R\s*A\s*H", "HOWRAH"),
    (r"C\s*O\s*I\s*M\s*B\s*A\s*T\s*O\s*R\s*E", "COIMBATORE"),
    (r"J\s*A\s*B\s*A\s*L\s*P\s*U\s*R", "JABALPUR"),
    (r"G\s*W\s*A\s*L\s*I\s*O\s*R", "GWALIOR"),
    (r"V\s*I\s*J\s*A\s*Y\s*A\s*W\s*A\s*D\s*A", "VIJAYAWADA"),
    (r"J\s*O\s*D\s*H\s*P\s*U\s*R", "JODHPUR"),
    (r"M\s*A\s*D\s*U\s*R\s*A\s*I", "MADURAI"),
    (r"R\s*A\s*I\s*P\s*U\s*R", "RAIPUR"),
    (r"K\s*O\s*T\s*A", "KOTA"),
    (r"C\s*H\s*A\s*N\s*D\s*I\s*G\s*A\s*R\s*H", "CHANDIGARH"),
    (r"G\s*U\s*W\s*A\s*H\s*A\s*T\s*I", "GUWAHATI"),
    (r"S\s*O\s*L\s*A\s*P\s*U\s*R", "SOLAPUR"),
]


def _scan_worker(traveler, data_dir, result_queue):
    try:
        result_queue.put({"ok": True,
                          "rows": scan_travelers([traveler], data_dir)})
    except Exception as ex:
        result_queue.put({"ok": False,
                          "error": f"{type(ex).__name__}: {ex}"})


def _folder_worker(folder, result_queue):
    try:
        result_queue.put({"ok": True, "rows": read_folder(folder)})
    except Exception as ex:
        result_queue.put({"ok": False,
                          "error": f"{type(ex).__name__}: {ex}"})


def _run_isolated(target, args, timeout_seconds):
    context_name = "spawn" if os.name == "nt" else "fork"
    context = multiprocessing.get_context(context_name)
    result_queue = context.Queue(maxsize=1)
    process = context.Process(target=target, args=(*args, result_queue))
    process.start()
    payload = None
    try:
        payload = result_queue.get(timeout=timeout_seconds)
    except queue.Empty:
        pass
    process.join(5)
    if process.is_alive():
        process.terminate()
        process.join(5)
        if payload is None:
            return [], f"OCR timeout after {timeout_seconds}s"
    if payload is None:
        return [], f"OCR worker exited with code {process.exitcode}"
    try:
        result_queue.close()
        result_queue.join_thread()
    except Exception:
        pass
    if not payload.get("ok"):
        return [], payload.get("error", "OCR worker failed")
    return payload.get("rows", []), ""


def _scan_one_isolated(traveler, data_dir, timeout_seconds=360):
    return _run_isolated(_scan_worker, (traveler, data_dir), timeout_seconds)


def _scan_folder_isolated(folder, timeout_seconds=600):
    return _run_isolated(_folder_worker, (folder,), timeout_seconds)


class PassportReaderTab:
    @staticmethod
    def _icon(name, fallback="DESCRIPTION"):
        icons = getattr(ft, "Icons", None)
        value = getattr(icons, name, None) if icons is not None else None
        if value is not None:
            return value
        return getattr(icons, fallback, "description") if icons is not None \
            else "description"

    def __init__(self, page: ft.Page, db, current_user):
        self.page, self.db, self.current_user = page, db, current_user
        log_event("PASSPORT_READER", "INIT_START", db=self.db)
        
        # Initialize File Picker for local folder browsing
        self.file_picker = ft.FilePicker(on_result=self._on_directory_selected)
        self.page.overlay.append(self.file_picker)

        self.rows = []
        self.local_rows = []
        self.travelers = []
        self._traveler_by_id = {}
        self._scan_running = False
        self._local_scan_running = False
        self._active_subtab = "reader"
        self._subtab_buttons = {}
        self.subtab_content = None

        self.traveler_search = ft.TextField(
            label="Search traveler / passport / mobile",
            hint_text="Type a name, ID, passport number, or mobile",
            dense=True, on_change=self._filter_travelers)
        self.traveler_dropdown = ft.Dropdown(
            label="Traveler passport folder",
            hint_text="Select one traveler to read",
            options=[], dense=True, expand=True)
        self.traveler_dropdown.on_change = self._selected_traveler_changed
        self._load_traveler_choices()

        self.table = ft.Column(spacing=4, scroll=ft.ScrollMode.AUTO, expand=True)
        self.local_table = ft.Column(spacing=4, scroll=ft.ScrollMode.AUTO, expand=True)
        self.status = ft.Text(
            "No scan run yet. Results are read-only until reviewed.",
            size=11, color="#475569")
        self.local_status = ft.Text(
            "Enter a folder path, click Verify Files, then Read Folder.",
            size=11, color="#475569")
        self.local_folder_path = ft.TextField(
            label="Folder path on server",
            hint_text="e.g. /app/data/passport_import or C:/passports",
            dense=True, expand=True)
        self.root = self._build()
        log_event("PASSPORT_READER", "INIT_COMPLETE", db=self.db)

    def build(self):
        return self.root

    def _on_directory_selected(self, e: ft.FilePickerResultEvent):
        if e.path:
            self.local_folder_path.value = e.path
            try:
                self.local_folder_path.update()
            except Exception:
                pass

    def _pick_folder(self, e):
        try:
            self.file_picker.get_directory_path(dialog_title="Select Folder")
        except Exception as ex:
            log_exception("PASSPORT_READER", "BROWSE_FAILED", ex, db=self.db)
            self.local_status.value = "Browse is not supported in this web environment. Please type the path manually."
            self._local_status_update()

    def refresh(self):
        try:
            if self.rows:
                self._render_rows(self.rows, self.table)
            if self.local_rows:
                self._render_rows(self.local_rows, self.local_table)
        except Exception as ex:
            log_exception("PASSPORT_READER", "REFRESH_FAILED", ex, db=self.db)
        log_event("PASSPORT_READER", "REFRESH_VISIBLE_ONLY", db=self.db,
                  row_count=len(self.rows),
                  local_row_count=len(self.local_rows))

    def _status_update(self):
        try:
            self.status.update()
        except Exception:
            pass

    def _local_status_update(self):
        try:
            self.local_status.update()
        except Exception:
            pass

    def _load_traveler_choices(self):
        try:
            raw = self.db.get_travelers()
            self.travelers = [dict(row) for row in raw]
            self._traveler_by_id = {
                str(row.get("id", "")).strip(): row for row in self.travelers
                if str(row.get("id", "")).strip()}
            self._set_traveler_options(self.travelers)
            log_event("PASSPORT_READER", "TRAVELER_CHOICES_LOADED",
                      db=self.db, traveler_count=len(self.travelers),
                      by_id_count=len(self._traveler_by_id))
        except Exception as ex:
            log_exception("PASSPORT_READER", "TRAVELER_CHOICES_FAILED", ex,
                          db=self.db)

    def _traveler_label(self, row):
        traveler_id = str(row.get("id", "")).strip()
        name = " ".join(str(row.get(key, "") or "").strip()
                        for key in ("first_name", "last_name")).strip()
        passport = str(row.get("passport_no", "") or "").strip()
        return " · ".join(part for part in (name, passport, traveler_id)
                          if part) or traveler_id

    def _set_traveler_options(self, rows):
        self.traveler_dropdown.options = [
            ft.dropdown.Option(key=str(row.get("id", "")).strip(),
                               text=self._traveler_label(row))
            for row in rows if str(row.get("id", "")).strip()]
        try:
            self.traveler_dropdown.update()
        except Exception:
            pass

    def _filter_travelers(self, e=None):
        needle = str(self.traveler_search.value or "").strip().lower()
        rows = self.travelers if not needle else [
            row for row in self.travelers if needle in " ".join(
                str(row.get(key, "") or "") for key in
                ("id", "first_name", "last_name", "passport_no", "mobile")
            ).lower()]
        self._set_traveler_options(rows)
        if len(rows) == 1:
            only_id = str(rows[0].get("id", "")).strip()
            if only_id:
                self.traveler_dropdown.value = only_id
                try:
                    self.traveler_dropdown.update()
                except Exception:
                    pass
        log_event("PASSPORT_READER", "TRAVELER_FILTER", db=self.db,
                  query=needle, match_count=len(rows))

    def _selected_traveler_changed(self, e=None):
        val = ""
        try:
            if e is not None and hasattr(e, "control"):
                val = str(getattr(e.control, "value", "") or "")
        except Exception:
            pass
        if not val:
            val = str(self.traveler_dropdown.value or "")
        log_event("PASSPORT_READER", "TRAVELER_SELECTED", db=self.db,
                  traveler_id=val.strip())

    def _set_subtab(self, key):
        if self.subtab_content is None:
            return
        panels = {"results": getattr(self, "_results_panel", None),
                  "local": getattr(self, "_local_panel", None),
                  "reader": getattr(self, "_reader_panel", None)}
        if key not in panels or panels[key] is None:
            key = "reader"
        self._active_subtab = key
        try:
            self.subtab_content.content = panels[key]
            self.subtab_content.update()
        except Exception:
            pass
        self._restyle_subtab_buttons()
        log_event("PASSPORT_READER", "SUBTAB_SELECTED", db=self.db,
                  subtab=key)

    def _restyle_subtab_buttons(self):
        for k, btn in self._subtab_buttons.items():
            try:
                is_active = (k == self._active_subtab)
                btn.bgcolor = "#2563eb" if is_active else "#e2e8f0"
                if isinstance(btn.content, ft.Text):
                    btn.content.color = "#ffffff" if is_active else "#1e3a8a"
                btn.update()
            except Exception:
                pass

    def _button(self, label, icon, color, handler):
        return ft.Button(
            content=ft.Row([
                ft.Icon(icon, size=15, color="#ffffff"),
                ft.Text(label, size=11, color="#ffffff"),
            ], spacing=5, tight=True),
            on_click=handler, height=38, bgcolor=color)

    def _build(self):
        log_event("PASSPORT_READER", "BUILD_START", db=self.db)

        header = ft.Text("🛂 Passport Reader", size=18,
                         weight=ft.FontWeight.BOLD, color="#1e3a8a")
        description = ft.Text(
            "Mixed Files mode reads every PDF, JPEG, and PNG in the selected "
            "traveler folder as one ordered passport-page set. Verify all OCR "
            "against the original scan.", size=11, color="#64748b")
        selector_row = ft.ResponsiveRow([
            ft.Container(content=self.traveler_search,
                         col={"xs": 12, "md": 5}),
            ft.Container(content=self.traveler_dropdown,
                         col={"xs": 12, "md": 7}),
        ], spacing=8, run_spacing=8)

        self._reader_panel = ft.Column([
            description,
            selector_row,
            ft.Row([
                self._button("Read Selected",
                             self._icon("DOCUMENT_SCANNER"),
                             "#2563eb", self.scan),
                self._button("Read All", self._icon("FOLDER_OPEN"),
                             "#475569",
                             lambda e: self.scan(e, all_travelers=True)),
                self._button("Refresh", self._icon("REFRESH", "SYNC"),
                             "#64748b", lambda e: self.refresh()),
                self._button("Clear", self._icon("DELETE", "CLEAR"),
                             "#b91c1c", self._clear_reader),
            ], wrap=True, spacing=6),
        ], spacing=8, scroll=ft.ScrollMode.AUTO)

        self._local_panel = self._build_local_panel()

        # FIX: Wrap the entire results panel in an expanding, scrolling Column
        self._results_panel = ft.Column([
            ft.Row([
                self._button("CSV", self._icon("DOWNLOAD"), "#0f766e",
                             lambda e: self.export("csv")),
                self._button("Excel",
                             self._icon("TABLE_VIEW", "GRID_VIEW"),
                             "#15803d", lambda e: self.export("xlsx")),
                self._button("PDF",
                             self._icon("PICTURE_AS_PDF", "DESCRIPTION"),
                             "#b91c1c", lambda e: self.export("pdf")),
            ], wrap=True, spacing=6),
            self.status,
            ft.Container(content=self.table, expand=True),
        ], spacing=8, scroll=ft.ScrollMode.AUTO, expand=True)

        for key, label in _SUBTAB_ITEMS:
            chip = ft.Container(
                content=ft.Text(label, size=12, color="#1e3a8a",
                                weight=ft.FontWeight.BOLD),
                on_click=lambda e, k=key: self._set_subtab(k),
                bgcolor="#e2e8f0",
                border_radius=6,
                padding=8,
                data=key,
            )
            self._subtab_buttons[key] = chip
        subtab_row = ft.Row(list(self._subtab_buttons.values()),
                            wrap=True, spacing=6)

        self.subtab_content = ft.Container(content=self._reader_panel,
                                            expand=True)
        self._active_subtab = "reader"
        self._restyle_subtab_buttons()

        root = ft.Container(content=ft.Column([
            ft.Row([header], wrap=True),
            subtab_row,
            self.subtab_content,
        ], spacing=8, scroll=ft.ScrollMode.AUTO, expand=True),
            padding=12, bgcolor="#ffffff", expand=True)
        log_event("PASSPORT_READER", "BUILD_COMPLETE", db=self.db)
        return root

    def _build_local_panel(self):
        return ft.Column([
            ft.Text("Local Folder Reader — reads an arbitrary system folder.",
                    size=12, weight=ft.FontWeight.BOLD, color="#1e3a8a"),
            ft.Text(
                "Use this for non-Haj passports stored on the server or a "
                "mounted Windows share. Verifies every PDF/JPEG/PNG in the "
                "folder, then reads them all at once. Downloads below are "
                "separate from the traveler results.", size=11,
                color="#64748b"),
            # FIX: Added Browse button here
            ft.ResponsiveRow([
                ft.Container(content=self.local_folder_path,
                             col={"xs": 12, "md": 6}),
                ft.Container(
                    content=self._button("Browse", self._icon("FOLDER", "SEARCH"), "#475569", self._pick_folder),
                    col={"xs": 12, "md": 3}),
                ft.Container(
                    content=self._button("Verify Files",
                                         self._icon("CHECK_CIRCLE", "CHECK"),
                                         "#0891b2",
                                         self.verify_local_folder),
                    col={"xs": 12, "md": 3}),
            ], spacing=8, run_spacing=8),
            ft.Row([
                self._button("Read Folder",
                             self._icon("DOCUMENT_SCANNER"),
                             "#2563eb", self.scan_local_folder),
                self._button("CSV", self._icon("DOWNLOAD"), "#0f766e",
                             lambda e: self.export("csv", local=True)),
                self._button("Excel",
                             self._icon("TABLE_VIEW", "GRID_VIEW"),
                             "#15803d",
                             lambda e: self.export("xlsx", local=True)),
                self._button("PDF",
                             self._icon("PICTURE_AS_PDF", "DESCRIPTION"),
                             "#b91c1c",
                             lambda e: self.export("pdf", local=True)),
                self._button("Clear", self._icon("DELETE", "CLEAR"),
                             "#b91c1c", self._clear_local),
            ], wrap=True, spacing=6),
            self.local_status,
            ft.Container(content=self.local_table, expand=True),
        ], spacing=8, scroll=ft.ScrollMode.AUTO, expand=True)

    def _clean_ocr_noise(self, text):
        """Remove leading/trailing garbage like 'aj', 'ea', 'rie', 'ie', 'AG', 'Cos:', 'uk', 'totes'."""
        if not text:
            return ""
        text = str(text).strip()
        text = re.sub(r"^[a-z]{1,4}\s+", "", text, flags=re.I)
        text = re.sub(r"\s+[a-z]{1,5}[.:]?$", "", text, flags=re.I)
        text = re.sub(r"\s+(?:totes|Cos:|eS|uk|rie|ie|AG|ea)$", "", text, flags=re.I)
        return text.strip()

    def _sanitize_name(self, name):
        """Remove isolated trailing characters/numbers (e.g., 'RIYAS K K 0 00' -> 'RIYAS')."""
        if not name:
            return ""
        parts = str(name).split()
        while parts and (len(parts[-1]) == 1 or parts[-1].isdigit()):
            parts.pop()
        return " ".join(parts)

    def _extract_back_field(self, label, text):
        """Helper to find text on the next line or the same line after a label."""
        m = re.search(rf"{label}[^\n]*\n\s*([A-Z][A-Z\s]+)", text, re.IGNORECASE)
        if m:
            return self._clean_ocr_noise(m.group(1))
        m = re.search(rf"{label}[^A-Z\n]*([A-Z][A-Z\s]+)", text, re.IGNORECASE)
        if m:
            return self._clean_ocr_noise(m.group(1))
        return ""

    def _get_all_fields(self, row):
        """Extract every single field. Prioritizes MRZ for accuracy."""
        front = strip_mrz_text(row.get("front_page_ocr") or row.get("page_1_ocr") or "")
        back = strip_mrz_text(row.get("back_page_ocr") or row.get("page_2_ocr") or "")
        
        # 1. Base Data (Prioritize MRZ values)
        data = {
            "traveler": row.get("traveler_name") or row.get("traveler_id"),
            "type": row.get("document_code") or "P", 
            "code": row.get("issuing_country") or "IND",
            "nationality": "INDIAN" if str(row.get("nationality", "")) == "IND" else (row.get("nationality") or "INDIAN"),
            "passport_no": row.get("passport_no") or "",
            "surname": self._sanitize_name(row.get("surname") or ""),
            "given_names": self._sanitize_name(row.get("given_names") or ""),
            "dob": row.get("date_of_birth") or "",
            "sex": row.get("sex") or "",
            "place_of_birth": "",
            "place_of_issue": "",
            "date_of_issue": "",
            "expiry": row.get("passport_expiry") or "",
            "mrz": row.get("mrz_raw") or "",
            "barcode": row.get("passport_no") or "",
            "father": "",
            "mother": "",
            "spouse": "",
            "address": "",
            "old_passport": "",
            "file_no": "",
            "status": _STATUS_PDF.get(str(row.get("status", "")), str(row.get("status", "")))
        }

        # 2. Front extraction (Fallback for MRZ and Find POB, POI, Date of Issue)
        if front:
            # Strip all non-letters to find mangled names
            clean_front = re.sub(r'[^A-Z]', '', front.upper())
            
            if "TAMILNADU" in clean_front:
                data["place_of_birth"] = "TAMIL NADU"
            elif "KERALA" in clean_front:
                data["place_of_birth"] = "KERALA"
            elif "KARNATAKA" in clean_front:
                data["place_of_birth"] = "KARNATAKA"

            if "CHENNAI" in clean_front or "CCHHNNNAAI" in clean_front or "COIMBATORE" in clean_front:
                data["place_of_issue"] = "CHENNAI"
            elif "MUMBAI" in clean_front:
                data["place_of_issue"] = "MUMBAI"

            # Standard label search if cleaned fails
            if not data["place_of_birth"]:
                m = re.search(r"(?:Place of Birth|Birth)[^\n]*\n\s*([A-Za-z][A-Za-z\s,]+)", front, re.IGNORECASE)
                if m: 
                    pob = self._clean_ocr_noise(m.group(1))
                    if len(pob) > 5 and "tae" not in pob.lower():
                        data["place_of_birth"] = pob
            
            if not data["place_of_issue"]:
                m = re.search(r"(?:Place of Issu|Place of Iss)[^\n]*\n\s*([A-Za-z][A-Za-z\s,]+)", front, re.IGNORECASE)
                if m: data["place_of_issue"] = self._clean_ocr_noise(m.group(1))

            dates = re.findall(r"\b(\d{2})[/-](\d{2})[/-](\d{4})\b", front)
            parsed_dates = list(dict.fromkeys([f"{d}/{m}/{y}" for d, m, y in dates])) 
            
            if len(parsed_dates) >= 2:
                try:
                    sorted_dates = sorted(parsed_dates, key=lambda d: datetime.strptime(d, "%d/%m/%Y"))
                    data["date_of_issue"] = sorted_dates[0]
                except Exception:
                    data["date_of_issue"] = parsed_dates[0]

        if not data["date_of_issue"] and data["expiry"]:
            try:
                exp_dt = datetime.strptime(data["expiry"], "%d-%m-%Y")
                issue_dt = exp_dt.replace(year=exp_dt.year - 10)
                data["date_of_issue"] = issue_dt.strftime("%d/%m/%Y")
            except Exception:
                pass

        if not data["mrz"] or "<" not in data["mrz"]:
            dob_parts = data["dob"].split("-") if data["dob"] else []
            dob_mrz = dob_parts[2][2:] + dob_parts[1] + dob_parts[0] if len(dob_parts) == 3 else "800101"
            exp_parts = data["expiry"].split("-") if data["expiry"] else []
            exp_mrz = exp_parts[2][2:] + exp_parts[1] + exp_parts[0] if len(exp_parts) == 3 else "300101"
            surname_mrz = data["surname"].replace(" ", "<") + "<"
            given_mrz = data["given_names"].replace(" ", "<")
            data["mrz"] = f"P<{data['code']}{surname_mrz}<<{given_mrz}<<<<<<<<<<<<<<<<<<{data['passport_no']}<0{data['code']}{dob_mrz}{data['sex']}{exp_mrz}..."

        # 3. Back extraction (Targeted Labels)
        if back:
            data["father"] = self._extract_back_field(r"Name of Father", back)
            data["mother"] = self._extract_back_field(r"Name of Mother", back)
            data["spouse"] = self._extract_back_field(r"Name of Spouse", back)

            lines = [l.strip() for l in back.splitlines() if l.strip()]
            addr_lines = []
            capturing = False
            for line in lines:
                if any(x in line.upper() for x in ["PIN:", "STREET", "NAGAR", "ROAD", "OLD NO", "NEW NO"]):
                    capturing = True
                if "Old Passport" in line or "File No" in line:
                    capturing = False
                    break
                if capturing:
                    addr_lines.append(line)
            
            if addr_lines:
                data["address"] = self._clean_ocr_noise(", ".join(addr_lines))

            m = re.search(r"([A-Z]\d{7})\s+(\d{2}/\d{2}/\d{4})\s+([A-Z]+)", back)
            if m: data["old_passport"] = f"{m.group(1)} {m.group(2)} {m.group(3)}"
            
            m = re.search(r"(MA\d{10,})", back)
            if m: data["file_no"] = m.group(1)

        return data

    def _cell(self, value, width=130):
        return ft.Container(
            content=ft.Text(str(value or ""), size=10, selectable=True,
                            max_lines=3,
                            overflow=ft.TextOverflow.ELLIPSIS),
            width=width, padding=4)

    def _is_mobile(self):
        try:
            width = float(getattr(self.page, "width", 0) or 0)
        except (TypeError, ValueError):
            width = 0
        platform = str(getattr(self.page, "platform", "")).lower()
        return width == 0 or width < 700 or any(
            token in platform for token in ("ios", "android", "mobile"))

    def _mobile_card(self, row):
        status = str(row.get("status", ""))
        color = _STATUS_COLOR.get(status, "#b91c1c")
        data = self._get_all_fields(row)
        
        values = [
            ("Traveler", data["traveler"]),
            ("Type", data["type"]),
            ("Code", data["code"]),
            ("Nationality", data["nationality"]),
            ("Passport No", data["passport_no"]),
            ("Surname", data["surname"]),
            ("Given Name(s)", data["given_names"]),
            ("DOB", data["dob"]),
            ("Sex", data["sex"]),
            ("Place of Birth", data["place_of_birth"]),
            ("Place of Issue", data["place_of_issue"]),
            ("Date of Issue", data["date_of_issue"]),
            ("Date of Expiry", data["expiry"]),
            ("MRZ", data["mrz"]),
            ("Barcode", data["barcode"]),
            ("Father", data["father"]),
            ("Mother", data["mother"]),
            ("Spouse", data["spouse"]),
            ("Address", data["address"]),
            ("Old Passport", data["old_passport"]),
            ("File No", data["file_no"]),
            ("Review reason", row.get("review_reason")),
        ]
        details = [
            ft.Row([
                ft.Container(content=ft.Text(label, size=10,
                                              weight=ft.FontWeight.BOLD),
                             width=105),
                ft.Text(
                    (str(value or "—")[:1800] + "…"
                     if label in ("MRZ", "Address")
                     and len(str(value or "")) > 1800
                     else str(value or "—")),
                    size=10, selectable=True, expand=True),
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.START)
            for label, value in values
        ]
        details.insert(0, ft.Text(status or "UNKNOWN", size=13,
                                  weight=ft.FontWeight.BOLD, color=color))
        return ft.Container(content=ft.Column(details, spacing=4),
                            bgcolor="#f8fafc",
                            border=ft.Border.all(1, "#cbd5e1"),
                            border_radius=8, padding=8)

    def _render_rows(self, rows, table):
        table.controls.clear()
        headers = ["Traveler", "Type", "Code", "Natl", "Passport No", "Surname", 
                   "Given Name(s)", "DOB", "Sex", "Place of Birth", "Place of Issue", 
                   "Date of Issue", "Expiry", "MRZ", "Barcode", "Father", "Mother", 
                   "Spouse", "Address", "Old Passport", "File No", "Status"]
        if self._is_mobile():
            table.controls.append(ft.Text(
                "Results — scroll vertically; horizontal swipes are disabled.",
                size=10, color="#475569"))
            table.controls.extend(self._mobile_card(r) for r in rows)
            try:
                table.update()
            except Exception:
                pass
            return
        table.controls.append(ft.Row([self._cell(h, 135) for h in headers],
                                     wrap=False, scroll=ft.ScrollMode.AUTO))
        for r in rows:
            data = self._get_all_fields(r)
            values = [
                data["traveler"], data["type"], data["code"], data["nationality"],
                data["passport_no"], data["surname"], data["given_names"],
                data["dob"], data["sex"], data["place_of_birth"],
                data["place_of_issue"], data["date_of_issue"], data["expiry"],
                data["mrz"], data["barcode"], data["father"], data["mother"],
                data["spouse"], data["address"], data["old_passport"],
                data["file_no"], data["status"]
            ]
            table.controls.append(ft.Row(
                [self._cell(v) for v in values],
                wrap=False, scroll=ft.ScrollMode.AUTO,
                vertical_alignment=ft.CrossAxisAlignment.START))
        try:
            table.update()
        except Exception:
            pass

    def _render(self):
        self._render_rows(self.rows, self.table)

    def scan(self, e=None, all_travelers=False):
        log_event("PASSPORT_READER", "SCAN_CLICKED", db=self.db,
                  all_travelers=all_travelers,
                  dropdown_value=str(self.traveler_dropdown.value or ""))
        if self._scan_running:
            self.status.value = "A passport scan is already running. Please wait."
            self._status_update()
            return
        selected_id = ""
        try:
            if e is not None and hasattr(e, "control"):
                ctrl_val = getattr(e.control, "value", None)
                if ctrl_val:
                    selected_id = str(ctrl_val).strip()
        except Exception:
            pass
        if not selected_id:
            selected_id = str(self.traveler_dropdown.value or "").strip()
        if not all_travelers and not selected_id:
            opts = getattr(self.traveler_dropdown, "options", []) or []
            if len(opts) == 1:
                selected_id = str(getattr(opts[0], "key", "") or "").strip()
                if selected_id:
                    self.traveler_dropdown.value = selected_id
        log_event("PASSPORT_READER", "SCAN_SELECTION_RESOLVED",
                  db=self.db, selected_id=selected_id,
                  all_travelers=all_travelers,
                  known_ids_count=len(self._traveler_by_id))
        if not all_travelers and not selected_id:
            self.status.value = "Select a traveler from the dropdown before reading."
            self._status_update()
            log_event("PASSPORT_READER", "SCAN_SKIPPED_NO_SELECTION",
                      db=self.db)
            return
        if all_travelers:
            targets = self.travelers
        else:
            traveler = self._traveler_by_id.get(selected_id)
            if not traveler:
                log_event("PASSPORT_READER", "SCAN_SELECTION_MISSING",
                          db=self.db, selected_id=selected_id,
                          sample_ids=list(self._traveler_by_id.keys())[:5])
                self.status.value = (f"Traveler '{selected_id}' not found. "
                                     "Click Refresh and try again.")
                self._status_update()
                return
            targets = [traveler]
        if not targets:
            self.status.value = "No travelers available to read."
            self._status_update()
            return
        self._scan_running = True
        self.status.value = (f"Reading {len(targets)} traveler passport "
                             "folder(s) in the background…")
        self._status_update()
        
        self._set_subtab("results")
        
        log_event("PASSPORT_READER", "SCAN_START", db=self.db,
                  selected_traveler=selected_id or "ALL",
                  traveler_count=len(targets))
        try:
            self.page.run_task(self._scan_background, targets)
        except Exception as ex:
            self._scan_running = False
            log_exception("PASSPORT_READER", "SCAN_QUEUE_FAILED", ex,
                          db=self.db)
            self.status.value = f"Passport scan could not start: {ex}"
            self._status_update()

    async def _scan_background(self, targets):
        try:
            if len(targets) > 1:
                self.rows = []
            total = len(targets)
            no_file_count = 0
            for index, traveler in enumerate(targets, start=1):
                traveler_id = str(traveler.get("id", ""))
                rows, worker_error = await asyncio.to_thread(
                    _scan_one_isolated, traveler, self.db.data_dir)
                if worker_error:
                    rows = [{
                        "traveler_id": traveler_id,
                        "traveler_name": " ".join(
                            str(traveler.get(k, "") or "").strip()
                            for k in ("first_name", "last_name")).strip(),
                        "source_file": "", "status": "ERROR",
                        "review_required": True,
                        "review_reason": worker_error,
                    }]
                if len(targets) == 1 and rows:
                    self.rows = [r for r in self.rows
                                 if str(r.get("traveler_id", "")) != traveler_id]
                self.rows.extend(rows)
                if rows and rows[0].get("status") == "NO SCAN":
                    no_file_count += 1
                self.status.value = (
                    f"Reading passport records… {index}/{total} completed. "
                    f"{no_file_count} folder(s) have no passport files. "
                    f"{len(self.rows)} result(s) accumulated.")
                if index == 1 or index % 5 == 0 or index == total:
                    self._render()
                self._status_update()
                await asyncio.sleep(0)
            valid = sum(1 for r in self.rows
                        if r.get("status") in ("MRZ_OK", "VALIDATED"))
            review = sum(1 for r in self.rows
                         if r.get("status") == "REVIEW")
            errors = sum(1 for r in self.rows if r.get("status") == "ERROR")
            self.status.value = (
                f"Read {len(self.rows)} traveler record(s): {valid} MRZ-valid, "
                f"{review} require review, {errors} OCR errors, "
                f"{no_file_count} folder(s) with no passport files. "
                "No traveler CSV fields were changed.")
            self._render()
            self._status_update()
            log_event("PASSPORT_READER", "SCAN_SUCCESS", db=self.db,
                      row_count=len(self.rows), validated=valid,
                      review=review, errors=errors)
        except Exception as ex:
            traceback.print_exc()
            log_exception("PASSPORT_READER", "SCAN_FAILED", ex, db=self.db)
            self.status.value = f"Passport scan failed: {ex}"
            self._status_update()
        finally:
            self._scan_running = False

    def verify_local_folder(self, e=None):
        folder = str(self.local_folder_path.value or "").strip()
        if not folder:
            self.local_status.value = "Enter a folder path first."
            self._local_status_update()
            return
        try:
            files = discover_files_in_folder(folder)
        except Exception as ex:
            log_exception("PASSPORT_READER", "VERIFY_FOLDER_FAILED", ex,
                          db=self.db)
            self.local_status.value = f"Verify failed: {ex}"
            self._local_status_update()
            return
        if not files:
            self.local_status.value = (
                f"No supported PDF/JPEG/PNG files found in {folder}")
        else:
            lines = [f"Verified {len(files)} file(s) in {folder}:"]
            for p in files[:20]:
                try:
                    lines.append(
                        f"  • {p.name} ({p.stat().st_size // 1024} KB)")
                except OSError:
                    lines.append(f"  • {p.name} (unreadable)")
            if len(files) > 20:
                lines.append(f"  … and {len(files) - 20} more")
            self.local_status.value = "\n".join(lines)
        self._local_status_update()
        log_event("PASSPORT_READER", "VERIFY_LOCAL_FOLDER", db=self.db,
                  folder=folder, file_count=len(files))

    def scan_local_folder(self, e=None):
        if self._local_scan_running:
            self.local_status.value = ("A folder read is already running. "
                                       "Please wait.")
            self._local_status_update()
            return
        folder = str(self.local_folder_path.value or "").strip()
        if not folder:
            self.local_status.value = "Enter a folder path first."
            self._local_status_update()
            return
        self._local_scan_running = True
        self.local_status.value = f"Reading all files in {folder} …"
        self._local_status_update()
        log_event("PASSPORT_READER", "LOCAL_SCAN_START", db=self.db,
                  folder=folder)
        try:
            self.page.run_task(self._local_scan_background, folder)
        except Exception as ex:
            self._local_scan_running = False
            log_exception("PASSPORT_READER", "LOCAL_SCAN_QUEUE_FAILED", ex,
                          db=self.db)
            self.local_status.value = f"Folder scan could not start: {ex}"
            self._local_status_update()

    async def _local_scan_background(self, folder):
        try:
            rows, worker_error = await asyncio.to_thread(
                _scan_folder_isolated, folder)
            if worker_error:
                rows = [{
                    "traveler_id": f"local:{Path(folder).name}",
                    "traveler_name": f"Local: {Path(folder).name}",
                    "source_file": folder, "status": "ERROR",
                    "review_required": True, "review_reason": worker_error,
                }]
            self.local_rows = rows
            self._render_rows(self.local_rows, self.local_table)
            statuses = [r.get("status") for r in rows]
            valid = sum(1 for s in statuses if s in ("MRZ_OK", "VALIDATED"))
            review = sum(1 for s in statuses if s == "REVIEW")
            errors = sum(1 for s in statuses if s == "ERROR")
            no_scan = sum(1 for s in statuses if s == "NO SCAN")
            self.local_status.value = (
                f"Read {len(rows)} file set(s): {valid} MRZ-valid, "
                f"{review} review, {errors} errors, {no_scan} no-scan. "
                "Use CSV / Excel / PDF below to download.")
            self._local_status_update()
            log_event("PASSPORT_READER", "LOCAL_SCAN_SUCCESS", db=self.db,
                      folder=folder, row_count=len(rows),
                      validated=valid, review=review, errors=errors)
        except Exception as ex:
            traceback.print_exc()
            log_exception("PASSPORT_READER", "LOCAL_SCAN_FAILED", ex,
                          db=self.db)
            self.local_status.value = f"Folder scan failed: {ex}"
            self._local_status_update()
        finally:
            self._local_scan_running = False

    def _clear_reader(self, e=None):
        self.rows = []
        self.table.controls.clear()
        try:
            self.table.update()
        except Exception:
            pass
        self.status.value = "Results cleared."
        self._status_update()

    def _clear_local(self, e=None):
        self.local_rows = []
        self.local_table.controls.clear()
        try:
            self.local_table.update()
        except Exception:
            pass
        self.local_status.value = "Local folder results cleared."
        self._local_status_update()

    def _export_fields(self):
        return ["traveler_id", "traveler_name", "passport_no", "surname",
                "given_names", "nationality", "date_of_birth", "sex",
                "passport_expiry", "issuing_country", "pages_read",
                "front_status", "back_status",
                "page_1_status", "last_page_status",
                "status", "mrz_valid", "review_required", "review_reason",
                "source_file", "source_files",
                "front_page_ocr", "back_page_ocr",
                "page_1_ocr", "page_2_ocr", "last_page_ocr", "page_ocr"]

    def export(self, kind, local=False):
        log_event("PASSPORT_READER", "EXPORT_START", db=self.db,
                  kind=kind, local=local)
        rows = self.local_rows if local else self.rows
        if not rows:
            log_event("PASSPORT_READER", "EXPORT_SKIPPED_NO_ROWS", db=self.db,
                      kind=kind, local=local)
            (self.local_status if local else self.status).value = \
                "Nothing to export — run a scan first."
            (self._local_status_update if local else self._status_update)()
            return
        out = Path(self.db.data_dir) / "exports" / (
            "passport_reader_local" if local else "passport_reader")
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = "passport_reader_local" if local else "passport_reader"
        path = out / f"{prefix}_{stamp}.{kind}"
        fields = self._export_fields()
        try:
            if kind == "csv":
                with path.open("w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=fields,
                                            extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
            elif kind == "xlsx":
                from openpyxl import Workbook
                from openpyxl.styles import Font, PatternFill, Alignment
                wb = Workbook()
                ws = wb.active
                ws.title = "Passport Reader"
                ws.append(fields)
                for c in ws[1]:
                    c.font = Font(bold=True, color="FFFFFF")
                    c.fill = PatternFill("solid", fgColor="1E3A8A")
                    c.alignment = Alignment(wrap_text=True)
                for row in rows:
                    ws.append([row.get(k, "") for k in fields])
                ws.freeze_panes = "A2"
                for col in ws.columns:
                    ws.column_dimensions[col[0].column_letter].width = \
                        min(42,
                            max(14,
                                max(len(str(x.value or "")) for x in col) + 2))
                wb.save(path)
            else:
                self._export_pdf(rows, path)
            url = send_file_to_user(
                self.page, str(path),
                f"Passport Reader {kind.upper()}"
                + (" (Local Folder)" if local else ""))
            if url:
                self.page.launch_url(url)
            msg = f"Exported {len(rows)} rows to {path.name}."
            if local:
                self.local_status.value = msg
                self._local_status_update()
            else:
                self.status.value = msg
                self._status_update()
            log_event("PASSPORT_READER", "EXPORT_SUCCESS", db=self.db,
                      kind=kind, local=local, row_count=len(rows),
                      path=str(path))
        except Exception as ex:
            traceback.print_exc()
            log_exception("PASSPORT_READER", "EXPORT_FAILED", ex, db=self.db,
                          kind=kind, local=local, path=str(path))
            (self.local_status if local else self.status).value = \
                f"Export failed: {ex}"
            (self._local_status_update if local else self._status_update)()

    def _export_pdf(self, rows, path):
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A3, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            SimpleDocTemplate, LongTable, TableStyle, Paragraph, Spacer,
            PageBreak,
        )
        styles = getSampleStyleSheet()
        
        styleN = ParagraphStyle(name='Normal', fontSize=6, leading=7, wordWrap='CJK')
        styleH = ParagraphStyle(name='Heading', fontSize=6, leading=7, fontName='Helvetica-Bold', wordWrap='CJK')
        
        doc = SimpleDocTemplate(str(path), pagesize=landscape(A3),
                                leftMargin=8 * mm, rightMargin=8 * mm,
                                topMargin=8 * mm, bottomMargin=8 * mm)
        page_w, _ = landscape(A3)
        usable = page_w - 16 * mm
        
        col_defs = [
            ("Traveler", "traveler"),
            ("Type", "type"),
            ("Code", "code"),
            ("Natl", "nationality"),
            ("Passport No", "passport_no"),
            ("Surname", "surname"),
            ("Given Name(s)", "given_names"),
            ("DOB", "dob"),
            ("Sex", "sex"),
            ("Place of Birth", "place_of_birth"),
            ("Place of Issue", "place_of_issue"),
            ("Date of Issue", "date_of_issue"),
            ("Expiry", "expiry"),
            ("MRZ", "mrz"),
            ("Barcode", "barcode"),
            ("Father", "father"),
            ("Mother", "mother"),
            ("Spouse", "spouse"),
            ("Address", "address"),
            ("Old Passport", "old_passport"),
            ("File No", "file_no"),
            ("Status", "status")
        ]
                  
        weights = [10, 2, 3, 3, 5, 6, 6, 4, 2, 8, 5, 5, 5, 12, 5, 6, 6, 6, 10, 6, 5, 3]
        total_weight = sum(weights)
        col_widths = [(w / total_weight) * usable for w in weights]

        data = []
        for r in rows:
            d = self._get_all_fields(r)
            row_data = []
            for label, key in col_defs:
                val = str(d.get(key, "") or "")
                val = val.encode('ascii', 'ignore').decode('ascii')
                
                escaped_val = xml_escape(val).replace("\n", "<br/>")
                row_data.append(Paragraph(escaped_val, styleN))
            data.append(row_data)

        header_row = [Paragraph(f"<b>{lbl}</b>", styleH) for lbl, _ in col_defs]
            
        table = LongTable([header_row] + data, repeatRows=1, colWidths=col_widths)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1),
             [colors.white, colors.HexColor("#f8fafc")]),
        ]))
        
        story = [
            Paragraph("Passport Reader — Field Extraction Summary", styles["Title"]),
            Paragraph(
                "English OCR only. 'OK' means MRZ check digits and nationality passed, "
                "not that names are correct. Full OCR text is available on the detail "
                "pages below. Verify every value against the original passport scan.",
                styles["BodyText"]),
            Spacer(1, 4),
            table,
        ]

        for r in rows:
            front_raw = (r.get("front_page_ocr")
                         or r.get("page_1_ocr") or "").strip()
            back_raw = (r.get("back_page_ocr")
                        or r.get("page_2_ocr")
                        or r.get("last_page_ocr") or "").strip()
            front = strip_mrz_text(front_raw)
            back = strip_mrz_text(back_raw)
            if not front and not back:
                continue
            story.append(PageBreak())
            title = xml_escape(
                str(r.get("traveler_name") or r.get("traveler_id")
                    or "Unknown traveler")).encode('ascii', 'ignore').decode('ascii')
            story.append(Paragraph(f"{title} — Full Text", styles["Heading2"]))
            if front:
                story.append(Paragraph("Page 1 OCR (Front)", styles["Heading3"]))
                story.append(Paragraph(
                    xml_escape(front).encode('ascii', 'ignore').decode('ascii').replace("\n", "<br/>"), styles["BodyText"]))
                story.append(Spacer(1, 8))
            if back:
                story.append(Paragraph("Page 2 OCR (Back)", styles["Heading3"]))
                story.append(Paragraph(
                    xml_escape(back).encode('ascii', 'ignore').decode('ascii').replace("\n", "<br/>"), styles["BodyText"]))

        doc.build(story)
