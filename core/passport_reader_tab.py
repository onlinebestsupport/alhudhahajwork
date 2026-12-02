"""Admin Passport Reader tab. OCR results are review-first and read-only."""
from __future__ import annotations

import csv
import asyncio
import multiprocessing
import os
import queue
import re
import textwrap
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import flet as ft

from core.helpers import send_file_to_user
from core.passport_reader import (
    scan_travelers, read_folder, discover_files_in_folder,
    strip_mrz_text, cleanup_passport_folder,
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
    ("local", "💻 Local Folder (Server)"),
    ("results", "📊 Results & Downloads"),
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

        # Removed fixed height and ensured expand=True for vertical scrolling
        self.table = ft.Column(spacing=4, scroll=ft.ScrollMode.AUTO, expand=True)
        self.local_table = ft.Column(spacing=4, scroll=ft.ScrollMode.AUTO, expand=True)
        
        self.status = ft.Text(
            "No scan run yet. Results are read-only until reviewed.",
            size=11, color="#475569")
        self.local_status = ft.Text(
            "Enter a folder path on the server, click Verify Files, then Read Folder.",
            size=11, color="#475569")
        self.local_folder_path = ft.TextField(
            label="Folder path on server",
            hint_text="e.g. /app/data/passport_import",
            dense=True, expand=True)
        self.file_picker = ft.FilePicker(on_result=self._device_files_selected)
        self._picker_registered = False
        self.root = self._build()
        self._register_picker()
        log_event("PASSPORT_READER", "INIT_COMPLETE", db=self.db)

    def build(self):
        return self.root

    def refresh(self):
        try:
            selected_id = str(self.traveler_dropdown.value or "").strip()
            self._load_traveler_choices()
            if selected_id in self._traveler_by_id:
                self.traveler_dropdown.value = selected_id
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

    def _source_files(self, row):
        """Return existing scanned files represented by a result row."""
        values = str(row.get("source_files") or row.get("source_file") or "")
        files = []
        for raw in values.splitlines():
            candidate = str(raw or "").strip()
            if not candidate or candidate in files:
                continue
            try:
                path = Path(candidate).resolve()
                data_root = Path(self.db.data_dir).resolve()
                path.relative_to(data_root)
                supported = {".pdf", ".jpg", ".jpeg", ".png"}
                if path.is_file() and path.suffix.lower() in supported:
                    files.append(str(path))
                elif path.is_dir():
                    for nested in sorted(path.rglob("*")):
                        if (nested.is_file()
                                and nested.suffix.lower() in supported
                                and str(nested) not in files):
                            files.append(str(nested))
            except (OSError, ValueError):
                continue
        return files

    def _open_source_file(self, path):
        """Serve one scanned passport file through the authenticated download helper."""
        try:
            path = Path(str(path)).resolve()
            data_root = Path(self.db.data_dir).resolve()
            path.relative_to(data_root)
            if not path.is_file():
                raise FileNotFoundError(str(path))
            log_event("PASSPORT_READER", "SOURCE_FILE_OPEN_START", db=self.db,
                      path=str(path))
            url = send_file_to_user(self.page, str(path),
                                    f"Passport scan — {path.name}")
            if url:
                self.page.launch_url(url)
                log_event("PASSPORT_READER", "SOURCE_FILE_OPEN_QUEUED",
                          db=self.db, path=str(path))
            else:
                log_event("PASSPORT_READER", "SOURCE_FILE_OPEN_FAILED",
                          level="ERROR", db=self.db, path=str(path),
                          reason="serve_failed")
        except Exception as ex:
            log_exception("PASSPORT_READER", "SOURCE_FILE_OPEN_FAILED", ex,
                          db=self.db, path=str(path))

    def _source_file_controls(self, row):
        files = self._source_files(row)
        if not files:
            return ft.Text("No readable passport file link found for this result.",
                           size=10, color="#92400e")
        buttons = []
        for path in files[:20]:
            filename = Path(path).name
            buttons.append(ft.TextButton(
                content=ft.Text(f"Open scanned passport: {filename}",
                                size=10, color="#1d4ed8"),
                on_click=lambda e, source=path:
                    self._open_source_file(source)))
        if len(files) > 20:
            buttons.append(ft.Text(
                f"… and {len(files) - 20} more files", size=10,
                color="#64748b"))
        return ft.Column([
            ft.Text("Scanned passport files — click to verify the original:",
                    size=10, weight=ft.FontWeight.BOLD, color="#334155"),
            *buttons,
        ], spacing=0)

    def _register_picker(self):
        """Register the picker for Flet desktop and browser clients."""
        if self._picker_registered:
            return
        try:
            target = getattr(self.page, "services", None)
            if target is None:
                target = getattr(self.page, "overlay", None)
            if target is not None and self.file_picker not in target:
                target.append(self.file_picker)
            self._picker_registered = True
            try:
                self.page.update()
            except Exception:
                pass
            log_event("PASSPORT_READER", "FILE_PICKER_REGISTERED", db=self.db)
        except Exception as ex:
            log_exception("PASSPORT_READER", "FILE_PICKER_REGISTER_FAILED", ex,
                          db=self.db)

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

    def _device_picker_button(self):
        """Use a client action so Safari opens the chooser in the original tap."""
        try:
            action = ft.PickFiles(
                self.file_picker, allow_multiple=True, with_data=True,
                allowed_extensions=["pdf", "jpg", "jpeg", "png"])
            return ft.Button(
                content=ft.Row([
                    ft.Icon(self._icon("UPLOAD_FILE", "UPLOAD"),
                            size=15, color="#ffffff"),
                    ft.Text("Select Files from Device", size=11,
                            color="#ffffff"),
                ], spacing=5, tight=True),
                action=action, height=38, bgcolor="#7c3aed")
        except Exception as ex:
            log_exception("PASSPORT_READER", "DEVICE_PICKER_ACTION_BUILD_FAILED",
                          ex, db=self.db)
            return self._button("Select Files from Device",
                                self._icon("UPLOAD_FILE", "UPLOAD"),
                                "#7c3aed", self.select_device_files)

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
            ft.Container(
                content=ft.Column([
                    ft.Text("How to scan passports correctly", size=11,
                            weight=ft.FontWeight.BOLD, color="#1e3a8a"),
                    ft.Text(
                        "1. Each traveler folder must contain the complete "
                        "passport: Page 1 (photo/details) and Page 2 (back page).\n"
                        "2. For phone files, use Select Files from Device and "
                        "select both pages together; PDF, JPG, JPEG, and PNG are supported.\n"
                        "3. Keep the whole page visible, in focus, without glare, "
                        "cropping, or heavy compression. Any page orientation is supported.\n"
                        "4. Read All scans folders one by one. Keep this page open and "
                        "wait for the folder progress to finish.\n"
                        "5. Always compare Father/Mother/Spouse, address, old passport, "
                        "and File No. with the original scan. REVIEW means manual checking is required.",
                        size=10, color="#475569"),
                ], spacing=3),
                padding=8, bgcolor="#eff6ff",
                border=ft.Border.all(1, "#bfdbfe"), border_radius=8),
        ], spacing=8, scroll=ft.ScrollMode.AUTO, expand=True)
        log_event("PASSPORT_READER", "SCAN_INSTRUCTIONS_VISIBLE", db=self.db,
                  instruction_version="v1", supports_orientation=True,
                  supports_mixed_files=True)

        self._local_panel = self._build_local_panel()

        # FIX: Ensure this section expands and scrolls vertically together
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
            self.table, # Now expanding inside the scrollable column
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
            ft.Text("Local Folder Reader — reads a folder on the server.",
                    size=12, weight=ft.FontWeight.BOLD, color="#1e3a8a"),
            ft.Text(
                "Use this for non-Haj passports stored on the server. "
                "Verifies every PDF/JPEG/PNG in the folder, then reads them all at once. "
                "Downloads below are separate from the traveler results.", size=11,
                color="#64748b"),
            ft.ResponsiveRow([
                ft.Container(content=self.local_folder_path,
                             col={"xs": 12, "md": 9}),
                ft.Container(
                    content=self._button("Verify Files",
                                         self._icon("CHECK_CIRCLE", "CHECK"),
                                         "#0891b2",
                                         self.verify_local_folder),
                             col={"xs": 12, "md": 3}),
            ], spacing=8, run_spacing=8),
            ft.Text(
                "On a phone/browser, the server cannot read a client path. "
                "Use Select Files from Device and choose all passport PDF/JPEG/PNG pages together.",
                size=10, color="#92400e"),
            ft.ResponsiveRow([
                ft.Container(content=self._device_picker_button(),
                             col={"xs": 6, "sm": 6, "md": 4}),
                ft.Container(content=self._button(
                    "Read Folder", self._icon("DOCUMENT_SCANNER"),
                    "#2563eb", self.scan_local_folder),
                    col={"xs": 6, "sm": 6, "md": 2}),
                ft.Container(content=self._button(
                    "CSV", self._icon("DOWNLOAD"), "#0f766e",
                    lambda e: self.export("csv", local=True)),
                    col={"xs": 4, "sm": 4, "md": 2}),
                ft.Container(content=self._button(
                    "Excel", self._icon("TABLE_VIEW", "GRID_VIEW"),
                    "#15803d", lambda e: self.export("xlsx", local=True)),
                    col={"xs": 4, "sm": 4, "md": 2}),
                ft.Container(content=self._button(
                    "PDF", self._icon("PICTURE_AS_PDF", "DESCRIPTION"),
                    "#b91c1c", lambda e: self.export("pdf", local=True)),
                    col={"xs": 4, "sm": 4, "md": 2}),
                ft.Container(content=self._button(
                    "Clear", self._icon("DELETE", "CLEAR"), "#b91c1c",
                    self._clear_local), col={"xs": 4, "sm": 4, "md": 2}),
            ], spacing=6, run_spacing=6),
            self.local_status,
            self.local_table,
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

    def _device_files_selected(self, e=None):
        """Receive files from the PickFiles client action and process them server-side."""
        files = list(getattr(e, "files", None) or [])
        log_event("PASSPORT_READER", "DEVICE_PICKER_RESULT", db=self.db,
                  file_count=len(files),
                  file_names=[str(getattr(item, "name", ""))[:120]
                              for item in files])
        try:
            self.page.run_task(self._save_device_files, files)
        except Exception as ex:
            log_exception("PASSPORT_READER", "DEVICE_PICKER_RESULT_QUEUE_FAILED",
                          ex, db=self.db)
            self.local_status.value = f"Could not process selected files: {ex}"
            self._local_status_update()

    async def _save_device_files(self, files):
        """Persist selected browser files below the durable application data directory."""
        try:
            if not files:
                self.local_status.value = "No files selected."
                self._local_status_update()
                return
            batch = (Path(self.db.data_dir) / "uploads" /
                     "passport_reader" /
                     (datetime.now().strftime("%Y%m%d_%H%M%S_") +
                      uuid.uuid4().hex[:8]))
            batch.mkdir(parents=True, exist_ok=True)
            saved = []
            for item in files:
                name = Path(str(getattr(item, "name", "passport"))).name
                if Path(name).suffix.lower() not in {".pdf", ".jpg", ".jpeg", ".png"}:
                    log_event("PASSPORT_READER", "DEVICE_FILE_SKIPPED",
                              db=self.db, reason="unsupported_extension",
                              name=name[:120])
                    continue
                data = getattr(item, "bytes", None)
                if not (isinstance(data, bytes) and data):
                    file_id = getattr(item, "id", None)
                    getter = getattr(self.file_picker, "get_file_bytes", None)
                    if file_id is not None and getter:
                        data = getter(file_id)
                        if hasattr(data, "__await__"):
                            data = await data
                src_path = getattr(item, "path", None)
                target = batch / name
                if isinstance(data, bytes) and data:
                    target.write_bytes(data)
                elif isinstance(src_path, str) and Path(src_path).is_file():
                    target.write_bytes(Path(src_path).read_bytes())
                else:
                    log_event("PASSPORT_READER", "DEVICE_FILE_SKIPPED",
                              db=self.db, reason="no_bytes_or_local_path",
                              name=name[:120])
                    continue
                saved.append(target)
            if not saved:
                raise RuntimeError("The browser returned no readable file bytes")

            # When a traveler is explicitly selected, make this device scan
            # the canonical replacement passport.  With no selection, retain
            # the independent local/mixed-file workflow above.
            selected_id = str(self.traveler_dropdown.value or "").strip()
            selected = self._traveler_by_id.get(selected_id)
            if selected_id and selected:
                safe_id = "".join(c for c in selected_id
                                  if c.isalnum() or c in "-_")
                if not safe_id:
                    raise ValueError("Selected traveler ID is invalid")
                canonical_dir = (Path(self.db.data_dir) / "documents" /
                                 safe_id / "passports")
                canonical_dir.mkdir(parents=True, exist_ok=True)
                canonical_files = []
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                for index, source in enumerate(saved, start=1):
                    destination = canonical_dir / (
                        f"passport_scan_{stamp}_{index}{source.suffix.lower()}")
                    destination.write_bytes(source.read_bytes())
                    canonical_files.append(destination)
                rel = (f"documents/{safe_id}/passports/"
                       f"{canonical_files[0].name}")
                if not self.db.update_traveler_document_path(
                        selected_id, "passport_scan", rel):
                    raise RuntimeError("Traveler passport reference update failed")
                deleted, delete_failures = cleanup_passport_folder(
                    self.db.data_dir, selected_id, keep_paths=canonical_files)
                log_event(
                    "PASSPORT_READER", "DEVICE_SCAN_REPLACEMENT_COMPLETE",
                    db=self.db, traveler_id=selected_id,
                    new_file_count=len(canonical_files), deleted_count=deleted,
                    delete_error_count=len(delete_failures),
                    files=[str(path) for path in canonical_files])
                if delete_failures:
                    log_event("PASSPORT_READER",
                              "DEVICE_SCAN_REPLACEMENT_DELETE_FAILED",
                              level="ERROR", db=self.db,
                              traveler_id=selected_id,
                              failures=delete_failures)
                self.local_folder_path.value = str(canonical_dir)
                self.local_status.value = (
                    f"Replaced {len(canonical_files)} canonical passport page(s) "
                    f"for traveler {selected_id}. Click Read Folder to OCR.")
            else:
                self.local_folder_path.value = str(batch)
                self.local_status.value = (
                    f"Uploaded {len(saved)} file(s) to durable storage. "
                    "Click Read Folder to start OCR.")
            self._local_status_update()
            log_event("PASSPORT_READER", "DEVICE_FILES_SAVED", db=self.db,
                      folder=str(batch), file_count=len(saved),
                      files=[p.name for p in saved])
        except Exception as ex:
            traceback.print_exc()
            log_exception("PASSPORT_READER", "DEVICE_FILE_SAVE_FAILED", ex,
                          db=self.db)
            self.local_status.value = f"Device file selection failed: {ex}"
            self._local_status_update()

    def select_device_files(self, e=None):
        """Upload mixed passport files selected on the current device."""
        log_event("PASSPORT_READER", "DEVICE_PICKER_OPEN_REQUESTED", db=self.db)
        async def _pick():
            try:
                try:
                    files = await self.file_picker.pick_files(
                        allow_multiple=True, with_data=True,
                        allowed_extensions=["pdf", "jpg", "jpeg", "png"])
                except TypeError:
                    # Older Flet web clients reject with_data. The second
                    # call still opens the native Safari/Chrome chooser.
                    files = await self.file_picker.pick_files(
                        allow_multiple=True,
                        allowed_extensions=["pdf", "jpg", "jpeg", "png"])
                if not files:
                    self.local_status.value = "No files selected."
                    self._local_status_update()
                    return
                await self._save_device_files(files)
            except Exception as ex:
                traceback.print_exc()
                log_exception("PASSPORT_READER", "DEVICE_FILE_PICKER_FAILED", ex,
                              db=self.db)
                self.local_status.value = f"Device file selection failed: {ex}"
                self._local_status_update()

        try:
            self.page.run_task(_pick)
        except Exception as ex:
            log_exception("PASSPORT_READER", "DEVICE_FILE_PICKER_QUEUE_FAILED", ex,
                          db=self.db)
            self.local_status.value = f"Could not open device picker: {ex}"
            self._local_status_update()

    def _sanitize_name(self, name):
        """Remove isolated trailing characters/numbers (e.g., 'RIYAS K K 0 00' -> 'RIYAS')."""
        if not name:
            return ""
        parts = str(name).split()
        while parts and (len(parts[-1]) == 1 or parts[-1].isdigit()):
            parts.pop()
        return " ".join(parts)

    def _extract_back_field(self, label, text):
        """Read a back-page field without swallowing the next label line."""
        lines = [re.sub(r"\s+", " ", str(line or "")).strip()
                 for line in str(text or "").splitlines()]
        lines = [line for line in lines if line]
        for index, line in enumerate(lines):
            match = re.search(label, line, re.IGNORECASE)
            if not match:
                continue
            # Some scans place the value after ':' or '-' on the same line.
            remainder = re.sub(r"^[\s:;,.\-/]+", "", line[match.end():]).strip()
            remainder = re.sub(r"^legal\s+guardian\s*[:\-/]*\s*", "",
                               remainder, flags=re.IGNORECASE)
            if remainder and not re.search(
                    r"\b(?:name\s+of|address|pin|old\s+passport|file\s+no|"
                    r"legal\s+guardian|emigration\s+check)\b",
                    remainder, re.IGNORECASE):
                value = remainder
            else:
                value = ""
                for candidate in lines[index + 1:index + 4]:
                    if re.search(
                            r"\b(?:name\s+of\s+(?:father|mother|spouse)|"
                            r"address|pin|old\s+passport|file\s+no|"
                            r"legal\s+guardian|emigration\s+check|"
                            r"check\s+required)\b", candidate,
                            re.IGNORECASE):
                        break
                    candidate = re.sub(r"[^A-Za-z .'-]", " ", candidate)
                    candidate = self._clean_back_name_value(candidate)
                    if not candidate or len(candidate.replace(" ", "")) < 2:
                        continue
                    value = candidate
                    break
            value = re.sub(r"[^A-Za-z .'-]", " ", value)
            value = self._clean_back_name_value(value)
            if len(value.replace(" ", "")) >= 2:
                log_event("PASSPORT_READER", "BACK_FIELD_EXTRACTED", db=self.db,
                          field=label[:80], source_line=index + 1,
                          value_length=len(value))
                return value
            log_event("PASSPORT_READER", "BACK_FIELD_SKIPPED", db=self.db,
                      field=label[:80], reason="label_or_invalid_candidate",
                      source_line=index + 1)
        log_event("PASSPORT_READER", "BACK_FIELD_SKIPPED", db=self.db,
                  field=label[:80], reason="label_not_found")
        return ""

    def _clean_back_name_value(self, text):
        """Clean known OCR debris without deleting legitimate short name tokens."""
        value = re.sub(r"\s+", " ", str(text or "")).strip()
        value = re.sub(r"^(?:aj|ea|rie|ie|ag|uk|totes|cos)\s+", "",
                       value, flags=re.IGNORECASE)
        value = re.sub(r"\s+(?:aj|ea|rie|ie|ag|uk|totes|cos|eee)[.:]?$", "",
                       value, flags=re.IGNORECASE)
        return value.strip()

    def _select_back_ocr_segment(self, text):
        """Select one back-page OCR segment before extracting labeled fields.

        OCR can retain a sparse pass and a second ``[PAGE OCR BLOCK]`` pass in
        the same page. Reading both passes together causes repeated names and
        address lines to be assigned to the wrong field. Prefer the segment
        with the strongest label/address evidence and keep only that segment
        for user-facing passport values. The discarded OCR remains in the
        original runtime diagnostics.
        """
        raw = str(text or "")
        segments = re.split(r"\[PAGE\s+OCR\s+BLOCK\]", raw,
                            flags=re.IGNORECASE)
        if len(segments) == 1:
            return re.sub(r"\[PAGE\s+OCR\s+SPARSE\]", "", raw,
                          flags=re.IGNORECASE).strip()
        label_patterns = (
            r"father", r"mother", r"spouse", r"address", r"old\s+passport",
            r"old\s*(?:passport\s*)?(?:no|number)",
            r"file\s*(?:no|number|ref(?:erence)?)", r"pin\s*[:.]?",
        )
        scored = []
        for index, segment in enumerate(segments):
            upper = segment.upper()
            label_hits = sum(len(re.findall(pattern, upper, re.IGNORECASE))
                             for pattern in label_patterns)
            country_hits = len(re.findall(r"\bINDIA\b", upper))
            # Prefer the first segment when evidence ties; later duplicate
            # blocks are normally noisier OCR repeats.
            score = label_hits * 10 + min(country_hits, 1) - index * 0.01
            scored.append((score, index, segment))
        selected = max(scored, key=lambda item: item[0])[2]
        selected = re.sub(r"\[PAGE\s+OCR\s+(?:SPARSE|BLOCK)\]", "",
                          selected, flags=re.IGNORECASE)
        log_event("PASSPORT_READER", "BACK_OCR_SEGMENT_SELECTED",
                  db=self.db, segment_count=len(segments),
                  selected_index=max(scored, key=lambda item: item[0])[1],
                  selected_score=max(scored, key=lambda item: item[0])[0])
        return selected.strip()

    def _extract_back_address(self, text):
        """Extract only the labeled address through the first country ending."""
        lines = [re.sub(r"\s+", " ", str(line or "")).strip()
                 for line in str(text or "").splitlines()]
        lines = [line for line in lines if line]
        start = None
        labeled = False
        for index, line in enumerate(lines):
            if re.search(r"\baddress\b", line, re.IGNORECASE):
                start = index
                labeled = True
                break
        if start is None:
            address_markers = re.compile(
                r"\b(?:street|st|road|rd|nagar|dharga|colony|layout|"
                r"triplicane|chennai|pin)\b", re.IGNORECASE)
            for index, line in enumerate(lines):
                if re.search(r"\d", line) and address_markers.search(line):
                    start = index
                    break
            if start is None:
                log_event("PASSPORT_READER", "BACK_ADDRESS_SKIPPED", db=self.db,
                          reason="label_and_bounded_fallback_not_found")
                return ""
            log_event("PASSPORT_READER", "BACK_ADDRESS_FALLBACK", db=self.db,
                      source_line=start + 1, reason="address_label_not_detected")
        remainder = (re.sub(r"^.*?\baddress\b\s*[:;,-]*\s*", "",
                            lines[start], flags=re.IGNORECASE).strip()
                     if labeled else lines[start])
        address_lines = ([remainder] if remainder else [])
        for line in lines[start + 1:]:
            if re.search(r"old\s+passport|file\s+no|file\s+number",
                         line, re.IGNORECASE):
                break
            if re.search(r"\[PAGE\s+OCR|emigration\s+check",
                         line, re.IGNORECASE):
                break
            address_lines.append(line)
            if re.search(r"\bINDIA\b", line, re.IGNORECASE):
                break
        raw_address = ", ".join(address_lines)
        india_match = re.search(r"\bINDIA\b", raw_address, re.IGNORECASE)
        had_country_suffix = bool(india_match)
        if india_match:
            raw_address = raw_address[:india_match.end()]
        address = self._clean_ocr_noise(raw_address)
        # _clean_ocr_noise removes short trailing OCR tokens; INDIA is a
        # legitimate five-letter country token and must be restored after
        # generic noise cleanup when it was present in the bounded source.
        if had_country_suffix and not re.search(r"\bINDIA\s*$", address,
                                                re.IGNORECASE):
            address = address.rstrip(" ,.-") + ", INDIA"
        address = re.sub(r"\s*,\s*", ", ", address)
        return address.strip(" ,.-")

    def _append_review_reason(self, row, note):
        """Add a diagnostic once; repeated rendering must not mutate the row."""
        note = re.sub(r"\s+", " ", str(note or "")).strip()
        if not note:
            return
        existing = re.sub(r"\s+", " ",
                          str(row.get("review_reason") or "")).strip()
        if note not in existing:
            row["review_reason"] = f"{existing}; {note}" if existing else note

    def _unlabeled_back_name_candidates(self, text, traveler_name=""):
        """Find separated name-like lines when OCR drops back-page labels.

        The first family value can legitimately equal the passport holder's
        surname (for example, Father/Legal Guardian = MEERA SAHIB). Do not
        discard that value merely because it also occurs on Page 1; doing so
        shifts Mother and Spouse into the wrong columns.
        """
        excluded = re.compile(
            r"(?:emigration|check|required|address|passport|file|pin|india|"
            r"tamil|nadu|street|road|nagar|chennai|old|name|father|mother|"
            r"spouse|guardian|amend|amended|remark|remarks|observation|"
            r"observations|cancel|cancelled|void|signature|stamp)",
            re.IGNORECASE)
        candidates = []
        seen = set()
        for raw in str(text or "").splitlines():
            line = re.sub(r"\s+", " ", str(raw or "")).strip()
            line = re.sub(r"^\[.*?\]$", "", line).strip()
            words = re.findall(r"[A-Za-z]+", line)
            if not (1 <= len(words) <= 4):
                continue
            # Two-letter fragments are common sparse-OCR debris (for example
            # "ET EE"), not reliable passport names. Do not shift valid
            # Father/Mother values into the Spouse column because of them.
            if any(len(word) < 3 for word in words):
                continue
            if excluded.search(line) or re.search(r"\d", line):
                continue
            normalized = " ".join(words).upper()
            if normalized in seen or len(normalized) < 5:
                continue
            seen.add(normalized)
            candidates.append(" ".join(words).upper())
        return candidates[:3]

    def _get_all_fields(self, row):
        """Extract every single field. Prioritizes MRZ for accuracy."""
        front = strip_mrz_text(row.get("front_page_ocr") or row.get("page_1_ocr") or "")
        back = strip_mrz_text(row.get("back_page_ocr") or row.get("page_2_ocr") or "")
        back = self._select_back_ocr_segment(back)
        source_files = [str(value).strip() for value in
                        str(row.get("source_files") or row.get("source_file") or "").splitlines()
                        if str(value).strip()]
        folder = ""
        if source_files:
            try:
                folder = str(Path(source_files[0]).parent)
            except Exception:
                folder = ""
        
        data = {
            "traveler": row.get("traveler_name") or row.get("traveler_id"),
            "traveler_folder": folder,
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
            "emigration_check": "",
            "father": "",
            "mother": "",
            "spouse": "",
            "address": "",
            "old_passport": "",
            "file_no": "",
            "status": _STATUS_PDF.get(str(row.get("status", "")), str(row.get("status", "")))
        }

        if front:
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

            m = re.search(
                r"(?:Place\s+of\s+Bir\w*|Place\s+of\s+Birth|Birth)"
                r"[^\n]*\n\s*([A-Za-z][A-Za-z ,.-]*)",
                front, re.IGNORECASE)
            if m:
                # Do not use the generic name cleaner here: legitimate place
                # endings such as "NADU" look like short OCR noise tokens.
                pob = re.sub(r"\s+", " ", m.group(1)).strip()
                if len(pob) > 5 and "tae" not in pob.lower():
                    data["place_of_birth"] = pob.strip(" ,.-").upper()
            
            if not data["place_of_issue"]:
                m = re.search(r"(?:Place of Issu|Place of Iss)[^\n]*\n\s*([A-Za-z][A-Za-z\s,]+)", front, re.IGNORECASE)
                if m: data["place_of_issue"] = self._clean_ocr_noise(m.group(1))

            dates = re.findall(r"\b(\d{2})[/-](\d{2})[/-](\d{4})\b", front)
            parsed_dates = list(dict.fromkeys([f"{d}/{m}/{y}" for d, m, y in dates])) 
            
            if len(parsed_dates) >= 2:
                try:
                    dob_date = datetime.strptime(data["dob"], "%d-%m-%Y").strftime("%d/%m/%Y") if data["dob"] else ""
                    expiry_date = datetime.strptime(data["expiry"], "%d-%m-%Y").strftime("%d/%m/%Y") if data["expiry"] else ""
                    issue_candidates = [d for d in parsed_dates
                                        if d not in {dob_date, expiry_date}]
                    if issue_candidates:
                        data["date_of_issue"] = issue_candidates[0]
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

        if back:
            # Indian passport back pages place this mandatory English notice
            # above the family fields. Keep it as a normalized value rather
            # than allowing OCR fragments to disappear into raw diagnostics.
            back_flat = re.sub(r"\s+", " ", back).strip()
            if re.search(r"emigration\s+check\s+required", back_flat,
                         re.IGNORECASE):
                data["emigration_check"] = "EMIGRATION CHECK REQUIRED"
                log_event("PASSPORT_READER", "EMIGRATION_CHECK_EXTRACTED",
                          db=self.db, value=data["emigration_check"])
            else:
                row["review_required"] = True
                data["status"] = "REVIEW"
                self._append_review_reason(
                    row, "English EMIGRATION CHECK REQUIRED notice not detected")
                log_event("PASSPORT_READER", "EMIGRATION_CHECK_NOT_DETECTED",
                          level="ERROR", db=self.db, review_required=True)

            # The barcode caption normally repeats the passport number. OCR
            # can insert spaces, so use the MRZ passport number as the safe
            # fallback and record whether a barcode-like token was visible.
            barcode_match = re.search(r"\b[A-Z]{1,3}\d{6,9}\b", back_flat,
                                      re.IGNORECASE)
            if barcode_match:
                data["barcode"] = re.sub(r"\s+", "", barcode_match.group(0)).upper()
            log_event("PASSPORT_READER", "BARCODE_EVIDENCE",
                      db=self.db, found=bool(barcode_match),
                      value=data["barcode"])

            data["father"] = self._extract_back_field(
                r"(?:name\s+of\s+father(?:\s*/?\s*legal\s+guardian)?|"
                r"name\s+of\s+fath(?:er|e)?|"
                r"father(?:'s)?\s+name)", back)
            data["mother"] = self._extract_back_field(
                r"(?:name\s+of\s+mother|name\s+of\s+moth(?:er|e)?|"
                r"mother(?:'s)?\s+name)", back)
            data["spouse"] = self._extract_back_field(
                r"(?:name\s+of\s+spouse|spouse(?:'s)?\s+name)", back)
            # Local-folder/device scans use a synthetic traveler label (for
            # example, "Local: uploads"). Always add the identity recovered
            # from Page 1/MRZ so the holder's repeated name on the back page
            # cannot become the Father field.
            holder_identity = " ".join(
                value for value in (
                    data.get("traveler"), data.get("surname"),
                    data.get("given_names")) if value)
            inferred = self._unlabeled_back_name_candidates(
                back, holder_identity)
            existing_family = [data["father"], data["mother"], data["spouse"]]
            if len(inferred) >= 3 and any(existing_family):
                # Never overwrite a value obtained beside an explicit label
                # with an unlabeled candidate. Repeated OCR blocks can shift
                # those candidates and were the source of Father/Mother/
                # Spouse values appearing in the wrong fields.
                row["review_required"] = True
                data["status"] = "REVIEW"
                note = "Unlabeled family OCR candidates ignored because labeled values exist"
                self._append_review_reason(row, note)
                log_event("PASSPORT_READER", "BACK_UNLABELED_NAMES_IGNORED",
                          db=self.db, candidate_count=len(inferred),
                          existing_fields=[key for key, value in
                                           zip(("father", "mother", "spouse"),
                                               existing_family) if value],
                          review_required=True)
            if not any((data["father"], data["mother"], data["spouse"])):
                row["review_required"] = True
                note = ("Back-page family labels were not detected; verify "
                        "the original scan")
                self._append_review_reason(row, note)
                data["status"] = "REVIEW"
                log_event("PASSPORT_READER", "BACK_PAGE_REVIEW_REQUIRED",
                          db=self.db, candidate_count=len(inferred),
                          label_fields_found=False, review_required=True)
                if len(inferred) >= 2:
                    # Standard Indian passport back-page order is father/legal
                    # guardian, mother, spouse. This is review-first: inferred
                    # values are surfaced but the row is explicitly flagged.
                    keys = ("father", "mother", "spouse")
                    for key, value in zip(keys, inferred):
                        data[key] = value
                    note = ("Name order was inferred from OCR and must be "
                            "verified")
                    self._append_review_reason(row, note)
                    log_event("PASSPORT_READER", "BACK_UNLABELED_NAMES_INFERRED",
                              db=self.db, candidate_count=len(inferred),
                              assigned_fields=list(keys[:len(inferred)]),
                              review_required=True)
                elif inferred:
                    log_event("PASSPORT_READER", "BACK_PAGE_UNMAPPED_TEXT",
                              db=self.db, candidate_count=len(inferred),
                              reason="single_unlabeled_name_not_assigned",
                              review_required=True)
            log_event("PASSPORT_READER", "BACK_PAGE_FIELDS_EXTRACTED", db=self.db,
                      father_found=bool(data["father"]),
                      father_label="Name of Father / Legal Guardian",
                      mother_found=bool(data["mother"]),
                      spouse_found=bool(data["spouse"]))

            address = self._extract_back_address(back)
            if address:
                data["address"] = address

            # These metadata values must be read only from their own labels;
            # a free scan-wide search can mistake MRZ, dates, or address text
            # for an old passport/file number.
            metadata_lines = [re.sub(r"\s+", " ", str(line or "")).strip()
                              for line in str(back).splitlines()]
            metadata_lines = [line for line in metadata_lines if line]
            old_match = None
            old_label = re.compile(
                r"(?:old\s*(?:passport\s*)?(?:no|number)|"
                r"previous\s+passport)", re.IGNORECASE)
            for index, old_line in enumerate(metadata_lines):
                label_match = old_label.search(old_line)
                if not label_match:
                    continue
                candidates = [old_line[label_match.end():]]
                candidates.extend(metadata_lines[index + 1:index + 3])
                number_match = None
                source_tail = ""
                for candidate in candidates:
                    number_match = re.search(r"\b([A-Z]\s?\d{7})\b",
                                             candidate, re.IGNORECASE)
                    if number_match:
                        source_tail = candidate[number_match.end():]
                        break
                if not number_match:
                    continue
                tail = source_tail
                date_match = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", tail)
                old_match = (
                    re.sub(r"\s+", "", number_match.group(1)).upper(),
                    date_match.group(1) if date_match else "",
                    "",
                )
                if date_match:
                    place_tail = tail[date_match.end():]
                    place_match = re.search(r"\b([A-Z]{2,})\b", place_tail,
                                            re.IGNORECASE)
                    if place_match:
                        old_match = (old_match[0], old_match[1],
                                     place_match.group(1).upper())
                break
            if old_match:
                old_no, old_date, old_place = old_match
                data["old_passport"] = " ".join(
                    value for value in (old_no, old_date, old_place) if value)
                log_event("PASSPORT_READER", "BACK_FIELD_EXTRACTED", db=self.db,
                          field="old_passport", value_length=len(data["old_passport"]))
            else:
                # Preserve support for layouts where the label is on the line
                # immediately before the value.
                old_match = re.search(
                    r"\b([A-Z]\d{7})\s+(\d{2}/\d{2}/\d{4})\s+([A-Z]{2,})\b",
                    back, re.IGNORECASE)
                if old_match and re.search(
                        r"old\s*(?:passport\s*)?(?:no|number)|"
                        r"previous\s+passport", back, re.IGNORECASE):
                    data["old_passport"] = " ".join(
                        part.upper() for part in old_match.groups() if part)
                    log_event("PASSPORT_READER", "BACK_FIELD_EXTRACTED",
                              db=self.db, field="old_passport",
                              value_length=len(data["old_passport"]))

            file_label = re.compile(
                r"file\s*(?:no|number|ref(?:erence)?)", re.IGNORECASE)
            file_match = None
            for index, file_line in enumerate(metadata_lines):
                label_match = file_label.search(file_line)
                if not label_match:
                    continue
                candidates = [file_line[label_match.end():]]
                candidates.extend(metadata_lines[index + 1:index + 3])
                for candidate in candidates:
                    file_match = re.search(
                        r"\b([A-Z]{1,4}\s?\d{6,})\b", candidate,
                        re.IGNORECASE)
                    if file_match:
                        break
                if file_match:
                    break
            if file_match:
                data["file_no"] = re.sub(r"\s+", "", file_match.group(1)).upper()
                log_event("PASSPORT_READER", "BACK_FIELD_EXTRACTED", db=self.db,
                          field="file_no", value_length=len(data["file_no"]))
            else:
                log_event("PASSPORT_READER", "BACK_METADATA_SKIPPED", db=self.db,
                          field="file_no", reason="label_or_value_not_found")

            # Some Indian passport back-page OCR drops the final labels but
            # keeps the two metadata values on the last lines. Restrict this
            # fallback to the final six non-empty lines and never search the
            # full page, so address and MRZ text cannot become metadata.
            tail_lines = metadata_lines[-6:]
            tail_text = "\n".join(tail_lines)
            if not data["old_passport"]:
                tail_old = re.search(r"\b([A-Z]\s?\d{7})\b", tail_text,
                                     re.IGNORECASE)
                if tail_old:
                    data["old_passport"] = re.sub(
                        r"\s+", "", tail_old.group(1)).upper()
                    log_event("PASSPORT_READER", "BACK_METADATA_FALLBACK",
                              db=self.db, field="old_passport", source="last_lines")
            if not data["file_no"]:
                tail_file_pattern = re.compile(
                    r"\b([A-Z]{1,4}\s?\d{6,})\b", re.IGNORECASE)
                for tail_file in tail_file_pattern.finditer(tail_text):
                    candidate = re.sub(r"\s+", "", tail_file.group(1)).upper()
                    if candidate == data["old_passport"]:
                        continue
                    data["file_no"] = candidate
                    log_event("PASSPORT_READER", "BACK_METADATA_FALLBACK",
                              db=self.db, field="file_no", source="last_lines")
                    break

        return data

    def _comparison_traveler(self, row):
        traveler_id = str(row.get("traveler_id", "") or "").strip()
        return self._traveler_by_id.get(traveler_id)

    def _compare_text(self, ocr_value, traveler_value, date=False,
                      address=False):
        """Return a conservative comparison result without auto-correcting OCR."""
        ocr = re.sub(r"\s+", " ", str(ocr_value or "")).strip()
        expected = re.sub(r"\s+", " ", str(traveler_value or "")).strip()
        if not ocr or not expected:
            return None
        if date:
            def canonical(value):
                parts = re.findall(r"\d+", value)
                return "".join(parts) if len(parts) == 3 else value.upper()
            return canonical(ocr) == canonical(expected)
        if address:
            # Passport OCR commonly returns ``PIN:600005`` while the form
            # stores ``- 600005``. The PIN label is formatting, not data.
            ocr = re.sub(r"\bPIN\s*[:.]?", "", ocr, flags=re.IGNORECASE)
            expected = re.sub(r"\bPIN\s*[:.]?", "", expected,
                              flags=re.IGNORECASE)
        left = re.sub(r"[^A-Z0-9]", "", ocr.upper())
        right = re.sub(r"[^A-Z0-9]", "", expected.upper())
        return bool(left and right and left == right)

    def _comparison_values(self, row, data):
        """Map displayed OCR fields to the authoritative traveler record."""
        traveler = self._comparison_traveler(row)
        if not traveler:
            return {}
        gender = str(traveler.get("gender") or "").strip().upper()
        gender_code = {"MALE": "M", "FEMALE": "F", "OTHER": "X"}.get(
            gender, gender)
        traveler_address = (traveler.get("passport_address") or
                            traveler.get("mailing_address") or
                            traveler.get("address") or "")
        return {
            "passport_no": (data.get("passport_no"),
                            traveler.get("passport_no"), False),
            # Existing Traveler records store passport order in the form:
            # First Name = Surname; Last Name = Given Name(s).
            "surname": (data.get("surname"), traveler.get("first_name"), False),
            "given_names": (data.get("given_names"),
                            traveler.get("last_name"), False),
            "dob": (data.get("dob"), traveler.get("dob"), True),
            "sex": (data.get("sex"), gender_code, False),
            "date_of_issue": (data.get("date_of_issue"),
                               traveler.get("passport_issue_date"), True),
            "expiry": (data.get("expiry"),
                       traveler.get("passport_expiry_date"), True),
            "place_of_birth": (data.get("place_of_birth"),
                               traveler.get("place_of_birth"), False),
            "place_of_issue": (data.get("place_of_issue"),
                               traveler.get("place_of_issue"), False),
            "father": (data.get("father"), traveler.get("father_name"), False),
            "mother": (data.get("mother"), traveler.get("mother_name"), False),
            "spouse": (data.get("spouse"), traveler.get("spouse_name"), False),
            "address": (data.get("address"), traveler_address, False),
        }

    def _traveler_form_label(self, field):
        """Return the exact Traveler form field used for name comparison."""
        return {
            "passport_no": "Passport Number",
            "surname": "First Name",
            "given_names": "Last Name",
            "dob": "Date of Birth",
            "sex": "Gender",
            "date_of_issue": "Passport Issue Date",
            "expiry": "Passport Expiry Date",
            "place_of_birth": "Place of Birth",
            "place_of_issue": "Place of Issue",
            "father": "Father's Name",
            "mother": "Mother's Name",
            "spouse": "Spouse Name",
            "address": "Passport Address",
        }.get(field, "Traveler record")

    def _build_comparisons(self, row, data):
        comparisons = {}
        for field, (ocr, expected, date) in self._comparison_values(
                row, data).items():
            match = self._compare_text(ocr, expected, date=date,
                                       address=(field == "address"))
            if match is None:
                continue
            comparisons[field] = {
                "ocr": str(ocr or ""),
                "traveler": str(expected or ""),
                "traveler_label": self._traveler_form_label(field),
                "match": bool(match),
            }
        mismatches = [field for field, value in comparisons.items()
                      if not value["match"]]
        baseline = row.setdefault("_comparison_baseline", {
            "status": row.get("status", ""),
            "review_required": bool(row.get("review_required")),
        })
        row["comparison_mismatch_fields"] = mismatches
        if mismatches:
            row["status"] = "REVIEW"
            row["review_required"] = True
        else:
            row["status"] = baseline["status"]
            row["review_required"] = baseline["review_required"]
        if log_event is not None:
            log_event("PASSPORT_READER", "TRAVELER_COMPARISON_COMPLETE",
                      db=self.db,
                      traveler_id=str(row.get("traveler_id") or ""),
                      compared_count=len(comparisons),
                      mismatch_fields=mismatches,
                      mismatch_count=len(mismatches))
        return comparisons

    def _comparison_detail(self, label, value, comparison):
        if not comparison:
            return ft.Row([
                ft.Container(content=ft.Text(label, size=10,
                                              weight=ft.FontWeight.BOLD),
                             width=105),
                ft.Text(str(value or "—"), size=10, selectable=True,
                        expand=True),
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.START)

        mismatch = not comparison["match"]
        fg = "#ffffff" if mismatch else "#1f2937"
        bg = "#b91c1c" if mismatch else "#f8fafc"
        return ft.Container(
            content=ft.Column([
                ft.Text(label, size=10, weight=ft.FontWeight.BOLD, color=fg),
                ft.ResponsiveRow([
                    ft.Container(content=ft.Column([
                        ft.Text("Passport OCR", size=9, color=fg,
                                weight=ft.FontWeight.BOLD),
                        ft.Text(str(comparison["ocr"] or "—"), size=10,
                                color=fg, selectable=True, no_wrap=False),
                    ], spacing=1), col={"xs": 6, "sm": 6}),
                    ft.Container(content=ft.Column([
                        ft.Text(
                            comparison.get("traveler_label",
                                          "Traveler record"),
                            size=9, color=fg, weight=ft.FontWeight.BOLD),
                        ft.Text(str(comparison["traveler"] or "—"), size=10,
                                color=fg, selectable=True, no_wrap=False),
                    ], spacing=1), col={"xs": 6, "sm": 6}),
                ], spacing=4, run_spacing=4),
            ], spacing=2),
            padding=5, bgcolor=bg, border_radius=4,
            border=ft.Border.all(1, "#ef4444" if mismatch else "#dbeafe"),
        )

    def _cell(self, value, width=130, mismatch=False):
        color = "#ffffff" if mismatch else None
        bgcolor = "#b91c1c" if mismatch else None
        return ft.Container(
            content=ft.Text(str(value or ""), size=10, selectable=True,
                            color=color,
                            max_lines=3,
                            overflow=ft.TextOverflow.ELLIPSIS),
            width=width, padding=4, bgcolor=bgcolor,
            border_radius=3)

    def _is_mobile(self):
        try:
            width = float(getattr(self.page, "width", 0) or 0)
        except (TypeError, ValueError):
            width = 0
        platform = str(getattr(self.page, "platform", "")).lower()
        return width == 0 or width < 700 or any(
            token in platform for token in ("ios", "android", "mobile"))

    def _mobile_card(self, row):
        data = self._get_all_fields(row)
        
        values = [
            ("traveler", "Traveler", data["traveler"]),
            ("traveler_folder", "Traveler folder", data["traveler_folder"]),
            ("type", "Type", data["type"]),
            ("code", "Code", data["code"]),
            ("nationality", "Nationality", data["nationality"]),
            ("passport_no", "Passport No", data["passport_no"]),
            ("surname", "Surname", data["surname"]),
            ("given_names", "Given Name(s)", data["given_names"]),
            ("dob", "DOB", data["dob"]),
            ("sex", "Sex", data["sex"]),
            ("place_of_birth", "Place of Birth", data["place_of_birth"]),
            ("place_of_issue", "Place of Issue", data["place_of_issue"]),
            ("date_of_issue", "Date of Issue", data["date_of_issue"]),
            ("expiry", "Date of Expiry", data["expiry"]),
            ("mrz", "MRZ", data["mrz"]),
            ("barcode", "Barcode / Passport No.", data["barcode"]),
            ("emigration_check", "Emigration Check", data["emigration_check"]),
            ("father", "Name of Father / Legal Guardian", data["father"]),
            ("mother", "Mother", data["mother"]),
            ("spouse", "Spouse", data["spouse"]),
            ("address", "Address", data["address"]),
            ("old_passport", "Old Passport", data["old_passport"]),
            ("file_no", "File No", data["file_no"]),
        ]
        comparisons = self._build_comparisons(row, data)
        data["status"] = _STATUS_PDF.get(
            str(row.get("status", data["status"])),
            str(row.get("status", data["status"])))
        status = str(data.get("status", ""))
        color = _STATUS_COLOR.get(status, "#b91c1c")
        details = []
        for key, label, value in values:
            display_value = (str(value or "—")[:1800] + "…"
                             if label in ("MRZ", "Address")
                             and len(str(value or "")) > 1800
                             else str(value or "—"))
            details.append(self._comparison_detail(
                label, display_value, comparisons.get(key)))
        details.insert(0, ft.Text(status or "UNKNOWN", size=13,
                                  weight=ft.FontWeight.BOLD, color=color))
        details.insert(1, ft.Container(
            content=self._source_file_controls(row),
            padding=ft.Padding.symmetric(horizontal=4, vertical=2),
            bgcolor="#eff6ff", border_radius=5))
        return ft.Container(content=ft.Column(details, spacing=4),
                            bgcolor="#f8fafc",
                            border=ft.Border.all(1, "#cbd5e1"),
                            border_radius=8, padding=8)

    def _render_rows(self, rows, table):
        table.controls.clear()
        headers = ["Traveler", "Traveler folder", "Type", "Code", "Natl", "Passport No", "Surname",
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
        # Desktop uses the same field-by-field comparison cards as mobile.
        # The old wide table forced horizontal swipes and made the two
        # authoritative values difficult to verify on a browser window.
        table.controls.append(ft.Text(
            "Results — Passport OCR is shown on the left and Traveler-form data on the right.",
            size=11, color="#475569"))
        for r in rows:
            card = self._mobile_card(r)
            try:
                card.expand = True
            except Exception:
                pass
            table.controls.append(card)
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
                traveler_name = " ".join(
                    str(traveler.get(k, "") or "").strip()
                    for k in ("first_name", "last_name")).strip()
                log_event("PASSPORT_READER", "SCAN_ITEM_START", db=self.db,
                          index=index, total=total, traveler_id=traveler_id,
                          traveler_name=traveler_name[:80])
                self.status.value = (
                    f"Reading folder {index}/{total}: {traveler_name or traveler_id} …")
                self._status_update()
                worker_task = asyncio.create_task(asyncio.to_thread(
                    _scan_one_isolated, traveler, self.db.data_dir))
                heartbeat = 0
                while not worker_task.done():
                    await asyncio.sleep(1)
                    heartbeat += 1
                    if heartbeat % 15 == 0:
                        log_event("PASSPORT_READER", "SCAN_ITEM_HEARTBEAT",
                                  db=self.db, index=index, total=total,
                                  traveler_id=traveler_id,
                                  elapsed_seconds=heartbeat)
                    self.status.value = (
                        f"Reading folder {index}/{total}: {traveler_name or traveler_id} "
                        f"({heartbeat}s)…")
                    self._status_update()
                rows, worker_error = await worker_task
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
                    log_event("PASSPORT_READER", "SCAN_ITEM_FAILED", level="ERROR",
                              db=self.db, index=index, total=total,
                              traveler_id=traveler_id,
                              reason=worker_error[:240])
                else:
                    log_event("PASSPORT_READER", "SCAN_ITEM_COMPLETE", db=self.db,
                              index=index, total=total, traveler_id=traveler_id,
                              row_count=len(rows),
                              status=str(rows[0].get("status", "")) if rows else "EMPTY")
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
            log_event("PASSPORT_READER", "LOCAL_SCAN_WORKER_START", db=self.db,
                      folder=folder)
            worker_task = asyncio.create_task(asyncio.to_thread(
                _scan_folder_isolated, folder))
            heartbeat = 0
            while not worker_task.done():
                await asyncio.sleep(1)
                heartbeat += 1
                if heartbeat % 15 == 0:
                    log_event("PASSPORT_READER", "LOCAL_SCAN_HEARTBEAT",
                              db=self.db, folder=folder,
                              elapsed_seconds=heartbeat)
                self.local_status.value = (
                    f"Reading files from {folder} ({heartbeat}s)…")
                self._local_status_update()
            rows, worker_error = await worker_task
            if worker_error:
                rows = [{
                    "traveler_id": f"local:{Path(folder).name}",
                    "traveler_name": f"Local: {Path(folder).name}",
                    "source_file": folder, "status": "ERROR",
                        "review_required": True, "review_reason": worker_error,
                }]
                log_event("PASSPORT_READER", "LOCAL_SCAN_WORKER_FAILED",
                          level="ERROR", db=self.db, folder=folder,
                          reason=worker_error[:240])
            else:
                log_event("PASSPORT_READER", "LOCAL_SCAN_WORKER_COMPLETE",
                          db=self.db, folder=folder, row_count=len(rows))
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
        return [key for key, _label in self._export_columns()]

    def _export_columns(self):
        """Stable, labeled columns shared by CSV, Excel, and PDF exports."""
        fields = (self._comparison_field_order() +
                  ["barcode", "emigration_check", "old_passport", "file_no"])
        columns = [
            ("traveler", "Traveler"),
            ("traveler_folder", "Traveler folder"),
            ("record_type", "Record"),
        ]
        columns.extend(
            (field, f"{field.replace('_', ' ').title()} (Passport / Traveler)")
            for field in fields
        )
        columns.extend([
            ("status", "Status"),
            ("mismatch_fields", "Mismatch fields"),
            ("review_reason", "Review reason"),
        ])
        return columns

    def _comparison_field_order(self):
        return ["passport_no", "surname", "given_names", "dob", "sex",
                "date_of_issue", "expiry", "place_of_birth",
                "place_of_issue", "father", "mother", "spouse", "address"]

    def _export_row_with_comparison(self, row):
        """Return the Passport OCR row and Traveler-form row for one traveler."""
        data = self._get_all_fields(row)
        comparisons = self._build_comparisons(row, data)
        values = self._comparison_values(row, data)
        fields = (self._comparison_field_order() +
                  ["barcode", "emigration_check", "old_passport", "file_no"])
        mismatch = [field for field, item in comparisons.items()
                    if not item.get("match")]
        base = {
            "traveler": str(data.get("traveler") or row.get("traveler_id") or ""),
            "traveler_folder": str(data.get("traveler_folder") or ""),
            "status": str(data.get("status") or row.get("status") or ""),
            "mismatch_fields": ", ".join(mismatch),
            "review_reason": str(row.get("review_reason") or ""),
        }
        ocr = dict(base, record_type="Passport OCR")
        traveler = dict(base, record_type="Traveler form")
        for field in fields:
            ocr[field] = str(data.get(field) or "")
            traveler[field] = (str(values.get(field, ("", "", False))[1] or "")
                               if field in self._comparison_field_order() else "")
        return [ocr, traveler]

    def _export_rows_with_separators(self, rows):
        export_rows = []
        for index, row in enumerate(rows):
            export_rows.extend(self._export_row_with_comparison(row))
            if index < len(rows) - 1:
                export_rows.append({key: "" for key in self._export_fields()})
        return export_rows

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
        columns = self._export_columns()
        fields = [key for key, _label in columns]
        export_rows = self._export_rows_with_separators(rows)
        try:
            if kind == "csv":
                with path.open("w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=[label for _key, label in columns],
                                            extrasaction="ignore")
                    writer.writeheader()
                    for row in export_rows:
                        writer.writerow({label: row.get(key, "")
                                         for key, label in columns})
            elif kind == "xlsx":
                from openpyxl import Workbook
                from openpyxl.styles import Font, PatternFill, Alignment
                wb = Workbook()
                ws = wb.active
                ws.title = "Passport Reader"
                ws.append([label for _key, label in columns])
                for c in ws[1]:
                    c.font = Font(bold=True, color="FFFFFF")
                    c.fill = PatternFill("solid", fgColor="1E3A8A")
                    c.alignment = Alignment(wrap_text=True)
                for row in export_rows:
                    ws.append([row.get(k, "") for k in fields])
                    if row.get("record_type") in ("Passport OCR", "Traveler form"):
                        row_number = ws.max_row
                        mismatch = {item.strip() for item in
                                    str(row.get("mismatch_fields") or "").split(",")
                                    if item.strip()}
                        for col_index, (key, _label) in enumerate(columns, start=1):
                            if key in mismatch:
                                cell = ws.cell(row=row_number, column=col_index)
                                cell.font = Font(color="FFFFFF")
                                cell.fill = PatternFill("solid", fgColor="B91C1C")
                    elif not any(str(value or "") for value in row.values()):
                        for cell in ws[ws.max_row]:
                            cell.fill = PatternFill("solid", fgColor="E5E7EB")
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
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, LongTable, TableStyle, Paragraph, Spacer
        styles = getSampleStyleSheet()

        styleN = ParagraphStyle(name="ComparisonNormal", fontSize=6,
                                leading=7, wordWrap="CJK")
        styleAddress = ParagraphStyle(name="ComparisonAddress", parent=styleN,
                                      fontSize=5.5, leading=6.2,
                                      splitLongWords=False)
        styleMismatch = ParagraphStyle(name="ComparisonMismatch", parent=styleN,
                                       textColor=colors.white)
        styleAddressMismatch = ParagraphStyle(
            name="ComparisonAddressMismatch", parent=styleAddress,
            textColor=colors.white)
        styleH = ParagraphStyle(name="ComparisonHeading", fontSize=6,
                                leading=7, fontName="Helvetica-Bold",
                                textColor=colors.white, wordWrap="CJK")
        styleTitle = ParagraphStyle(name="ComparisonTitle", parent=styles["Title"],
                                    fontSize=16, leading=19)
        doc = SimpleDocTemplate(str(path), pagesize=landscape(A4),
                                leftMargin=8 * mm, rightMargin=8 * mm,
                                topMargin=8 * mm, bottomMargin=8 * mm)
        page_w, _ = landscape(A4)
        usable = page_w - 16 * mm
        fields = (self._comparison_field_order() +
                  ["barcode", "emigration_check", "old_passport", "file_no"])
        # Reserve extra width for the address so it remains useful, then cap
        # its rendered height independently of the full OCR string length.
        base_widths = [24, 26, 18] + [14] * len(fields)
        address_column_index = 3 + fields.index("address")
        base_widths[address_column_index] = 36
        base_widths[base_widths.index(max(base_widths))] = 40
        scale = usable / sum(base_widths)
        col_widths = [width * scale for width in base_widths]
        address_width = col_widths[address_column_index]

        def pdf_value(field, value):
            value = str(value or "")
            if field != "address" or not value:
                return xml_escape(value).replace("\n", "<br/>")
            # ReportLab's normal wrapping is unlimited. Explicitly wrap and
            # truncate only the address cell so one bad OCR address cannot
            # make the entire traveler row disproportionately tall.
            chars_per_line = max(14, int(address_width / 3.0))
            compact = re.sub(r"\s+", " ", value).strip()
            lines = textwrap.wrap(compact, width=chars_per_line,
                                  break_long_words=False,
                                  break_on_hyphens=False) or [compact]
            if len(lines) > 5:
                lines = lines[:5]
                lines[-1] = lines[-1].rstrip(" ,;:-") + " …"
            return "<br/>".join(xml_escape(line) for line in lines)

        headers = ["Traveler", "Traveler folder", "Record"] + [
            f"{field.replace('_', ' ').title()} / "
            f"{self._traveler_form_label(field)}" if field in self._comparison_field_order()
            else field.replace("_", " ").title() for field in fields]
        data = [[Paragraph(xml_escape(header), styleH) for header in headers]]
        mismatch_cells = []
        for row_index, r in enumerate(rows):
            d = self._get_all_fields(r)
            comparisons = self._build_comparisons(r, d)
            values = self._comparison_values(r, d)
            traveler_title = str(d.get("traveler") or r.get("traveler_id") or "Unknown")
            folder = str(d.get("traveler_folder") or "")
            ocr_row = [Paragraph(xml_escape(traveler_title), styleN),
                       Paragraph(xml_escape(folder), styleN),
                       Paragraph("Passport OCR", styleN)]
            traveler_row = [Paragraph(xml_escape(traveler_title), styleN),
                            Paragraph(xml_escape(folder), styleN),
                            Paragraph("Traveler form", styleN)]
            ocr_index = len(data)
            traveler_index = ocr_index + 1
            for column_index, field in enumerate(fields, start=3):
                ocr_value = str(d.get(field, "") or "")
                traveler_value = (str(values.get(field, ("", "", False))[1] or "")
                                  if field in self._comparison_field_order() else "")
                comparison = comparisons.get(field)
                if comparison and not comparison["match"]:
                    cell_style = (styleAddressMismatch if field == "address"
                                  else styleMismatch)
                else:
                    cell_style = styleAddress if field == "address" else styleN
                ocr_row.append(Paragraph(pdf_value(field, ocr_value), cell_style))
                traveler_row.append(Paragraph(pdf_value(field, traveler_value), cell_style))
                if comparison and not comparison["match"]:
                    mismatch_cells.extend([
                        (ocr_index, column_index),
                        (traveler_index, column_index),
                    ])
            data.extend([ocr_row, traveler_row])
            if row_index < len(rows) - 1:
                data.append([Paragraph("", styleN) for _ in headers])
        # Give long address fields more room while keeping every required
        # comparison column visible and fitting automatically on the page.
        table = LongTable(data, repeatRows=1, colWidths=col_widths)
        commands = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]
        for row_index, column_index in mismatch_cells:
            commands.extend([
                ("BACKGROUND", (column_index, row_index),
                 (column_index, row_index), colors.HexColor("#b91c1c")),
                ("TEXTCOLOR", (column_index, row_index),
                 (column_index, row_index), colors.white),
            ])
        table.setStyle(TableStyle(commands))
        story = [
            Paragraph("Passport Reader — OCR and Traveler Record Comparison", styleTitle),
            Paragraph("Each passport uses two aligned rows: Passport OCR followed by the "
                      "Traveler form record, with one blank separator before the next "
                      "traveler. Red cells identify mismatches. Raw page OCR text is "
                      "intentionally excluded.",
                      styles["BodyText"]),
            Spacer(1, 5), table,
        ]
        doc.build(story)
