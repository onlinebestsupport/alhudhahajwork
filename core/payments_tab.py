# =================================================================================
# SECTION 12 + 13 (FLET 1.0.0 VERSION) — PAYMENTS TAB + DIALOGS
# =================================================================================
# v1.8 — Typing wipe fix + filter preservation
#
#   FIXES (matching users_tab v3.2 / batches_tab v1.5):
#     • Added _typing_until guard to all 3 classes
#     • Added _safe_update() helper
#     • Every TextField has explicit on_change with value sync
#     • on_amount_changed() → leaf-only update (remaining_label + save_btn)
#     • update_traveler_info() → leaf-only update (info labels)
#     • filter_payments() → leaf-only update (table only)
#     • _snack() no longer calls page.update()
#     • refresh() preserves filters + scroll
#     • ft.dropdown.Option(key=..., text=...) form
#
#   Preserved from v1.7:
#     • Row tap selects, doesn't edit
#     • Toolbar PDF/Print act on selected row
#     • Flet 1.0.0 compatible
# =================================================================================

import flet as ft
import os
import time
import uuid
from pathlib import Path
from datetime import datetime
from decimal import Decimal
import pandas as pd

from core.helpers import (
    get_app_base_path,
    number_to_words_indian,
    format_currency_indian,
    to_decimal,
    money_decimal,
    send_file_to_user,
    responsive_dialog_size,
    log_exception,
)
from core.settings_manager import SettingsManager


TYPING_GUARD_SECONDS = 3.0


# =================================================================================
# 12.2 — CLASS: PaymentEditDialog  (v1.8 — typing guard + on_change)
# =================================================================================
class PaymentEditDialog:

    def __init__(self, page, db, current_user, payment_data,
                 on_save=None):
        self.page = page
        self.db = db
        self.current_user = current_user
        self.payment_data = dict(payment_data)
        self.on_save = on_save

        self.amount_field = None
        self.date_field = None
        self.method_dropdown = None
        self.trans_field = None
        self.status_dropdown = None
        self.notes_field = None
        self.dialog = None

        # v1.8 — typing guard
        self._typing_until = 0.0

        self.setup_ui()

    # v1.8 — field helper with explicit sync
    def _field(self, **kwargs):
        if "content_padding" not in kwargs:
            kwargs["content_padding"] = ft.Padding.symmetric(
                horizontal=10, vertical=10)
        field = ft.TextField(**kwargs)

        def _on_change(e, _f=field):
            self._typing_until = time.time() + TYPING_GUARD_SECONDS
            try:
                ctrl = getattr(e, "control", None)
                if ctrl is not None and hasattr(ctrl, "value"):
                    if _f.value != ctrl.value:
                        _f.value = ctrl.value
            except Exception:
                pass

        field.on_change = _on_change
        return field

    def setup_ui(self):
        traveler_id = self.payment_data.get('traveler_id', '')
        traveler_name = "Unknown"
        if traveler_id:
            try:
                t = self.db.get_traveler_by_id(traveler_id)
                if t:
                    traveler_name = (
                        f"{t.get('first_name', '')} "
                        f"{t.get('last_name', '')}").strip() or "Unnamed"
            except Exception:
                pass

        invoice_id = self.payment_data.get('invoice_id', '')
        invoice_text = "No invoice linked"
        if invoice_id:
            try:
                invs = self.db.get_invoices()
                for inv in invs:
                    if str(inv.get('id')) == str(invoice_id):
                        invoice_text = (
                            f"{inv.get('invoice_no', 'N/A')} "
                            f"(ID: {invoice_id})")
                        break
                else:
                    invoice_text = f"ID: {invoice_id}"
            except Exception:
                invoice_text = f"ID: {invoice_id}"

        self.amount_field = self._field(
            label="Amount (₹) *",
            value=str(self.payment_data.get('amount', 0)),
            height=48, text_size=12)
        self.date_field = self._field(
            label="Payment Date (YYYY-MM-DD)",
            value=str(self.payment_data.get('payment_date', ''))[:10],
            height=48, text_size=12)
        self.method_dropdown = ft.Dropdown(
            label="Payment Method",
            options=[
                ft.dropdown.Option(key="Cash", text="Cash"),
                ft.dropdown.Option(key="Bank Transfer", text="Bank Transfer"),
                ft.dropdown.Option(key="Credit Card", text="Credit Card"),
                ft.dropdown.Option(key="Cheque", text="Cheque"),
                ft.dropdown.Option(key="Online", text="Online"),
                ft.dropdown.Option(key="UPI", text="UPI"),
            ],
            value=str(self.payment_data.get('payment_method', 'Cash')),
            height=48, text_size=12)
        self.trans_field = self._field(
            label="Transaction ID",
            value=str(self.payment_data.get('transaction_id', '')),
            height=48, text_size=12)
        self.status_dropdown = ft.Dropdown(
            label="Status",
            options=[
                ft.dropdown.Option(key="completed", text="Completed"),
                ft.dropdown.Option(key="paid", text="Paid"),
                ft.dropdown.Option(key="failed", text="Failed"),
                ft.dropdown.Option(key="refunded", text="Refunded"),
            ],
            value=str(self.payment_data.get('status') or 'paid'),
            height=48, text_size=12)
        self.notes_field = self._field(
            label="Notes",
            value=str(self.payment_data.get('notes', '')),
            multiline=True, min_lines=2, max_lines=3,
            text_size=12)

        def info_row(label, value):
            return ft.Row([
                ft.Text(label, width=140,
                        weight=ft.FontWeight.BOLD, size=11),
                ft.Text(str(value), size=11, selectable=True, expand=True),
            ], spacing=8)

        content = ft.Column(
            controls=[
                info_row("Payment ID", self.payment_data.get('id', 'N/A')),
                info_row("Traveler", traveler_name),
                ft.Divider(height=10),
                self.amount_field,
                self.date_field,
                self.method_dropdown,
                self.trans_field,
                self.status_dropdown,
                ft.Divider(height=10),
                info_row("Invoice", invoice_text),
                self.notes_field,
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
        )

        dialog_w, dialog_h = responsive_dialog_size(self.page, 520, 560)

        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("✏️ Edit Payment",
                          weight=ft.FontWeight.BOLD, size=15),
            content=ft.Container(content=content,
                                 width=dialog_w, height=dialog_h, padding=10),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"),
                              on_click=lambda e: self._close()),
                ft.Button(content=ft.Text("💾 Save Changes"),
                          on_click=self.save,
                          bgcolor=ft.Colors.GREEN_600,
                          color=ft.Colors.WHITE),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )

    def save(self, e):
        try:
            amount_text = (self.amount_field.value or '').strip()
            if not amount_text:
                self._snack("⚠️ Please enter the payment amount")
                return
            try:
                amount = money_decimal(amount_text)
                if amount <= 0:
                    self._snack("⚠️ Amount must be greater than 0")
                    return
            except ValueError:
                self._snack("⚠️ Invalid amount — must be numeric")
                return

            updated = {
                'amount': amount,
                'payment_date': (self.date_field.value or '')[:10],
                'payment_method': self.method_dropdown.value or 'Cash',
                'transaction_id': (self.trans_field.value or '').strip(),
                'status': self.status_dropdown.value or 'paid',
                'notes': (self.notes_field.value or '').strip(),
            }

            success = self.db.update_payment(
                self.payment_data['id'], updated)
            if success:
                self.payment_data.update(updated)
                try:
                    self.db.log_activity(
                        self.current_user['id'], "edit_payment",
                        f"Edited payment #{self.payment_data['id']} - "
                        f"Amount: ₹{amount:,.2f}")
                except Exception:
                    pass

                self._typing_until = 0.0
                self.page.pop_dialog()
                self._snack("✅ Payment updated successfully!")
                if self.on_save:
                    self.on_save()
            else:
                self._snack("❌ Failed to update payment")
        except Exception as ex:
            import traceback
            traceback.print_exc()
            self._snack(f"❌ {ex}")

    def _close(self):
        self._typing_until = 0.0
        try:
            self.page.pop_dialog()
        except Exception:
            pass

    def show(self):
        self.page.show_dialog(self.dialog)

    # v1.8 — no page.update()
    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[PAY-EDIT] snack failed: {ex}")


# =================================================================================
# 12.3 — CLASS: PaymentsTab  (v1.8)
# =================================================================================
class PaymentsTab:

    def __init__(self, page: ft.Page, db, current_user):
        self.page = page
        self.db = db
        self.current_user = current_user

        self.payments = []
        self.travelers = {}
        self.receipts = {}
        self.invoices = {}
        self.batches = {}
        self.traveler_details = {}

        self.stat_labels = {}
        self.status_filter = None
        self.method_filter = None
        self.search_input = None
        self.table = None
        self.root = None
        self.selection_label = None
        self.filter_summary = None

        self._selected_payment_id = None
        # v1.8 — typing guard
        self._typing_until = 0.0

        self.setup_ui()
        self.refresh()

    def build(self):
        return self.root

    # v1.8 — safe leaf-only update
    def _safe_update(self):
        if time.time() < self._typing_until:
            print("[PAYMENTS] _safe_update SKIPPED (typing)")
            return
        # refresh() can run while the tab is being constructed, before its
        # root control has been mounted under a Page. Calling update() then
        # makes Flet raise "Control must be added to the page first".
        control = self.root
        while control is not None and not isinstance(control, ft.Page):
            control = getattr(control, "parent", None)
        if control is None:
            return
        try:
            if self.root is not None:
                self.root.update()
        except Exception as e:
            log_exception("PAYMENTS", "root.update", e,
                          root_type=type(self.root).__name__)

    def _update_table_only(self):
        """Leaf-only update — does NOT touch the search field's ancestors."""
        control = self.root
        while control is not None and not isinstance(control, ft.Page):
            control = getattr(control, "parent", None)
        if control is None:
            return
        try:
            if self.table is not None:
                self.table.update()
        except Exception as ex:
            log_exception("PAYMENTS", "table.update", ex,
                          control_type=type(self.table).__name__)
        try:
            if self.selection_label is not None:
                self.selection_label.update()
        except Exception as ex:
            log_exception("PAYMENTS", "selection_label.update", ex,
                          control_type=type(self.selection_label).__name__)
        try:
            if self.filter_summary is not None:
                self.filter_summary.update()
        except Exception as ex:
            log_exception("PAYMENTS", "filter_summary.update", ex,
                          control_type=type(self.filter_summary).__name__)

    def setup_ui(self):
        stat_configs = [
            ("total",           "💰 Total",       "#3498db"),
            ("completed",       "✅ Completed",    "#27ae60"),
            ("paid",            "💰 Paid",         "#2ecc71"),
            ("receipts",        "🧾 Receipts",    "#9b59b6"),
            ("package_pending", "📦 Pkg Pend",    "#e74c3c"),
            ("invoice_pending", "📄 Inv Pend",    "#e67e22"),
        ]

        stat_cards = []
        for key, label, color in stat_configs:
            value_label = ft.Text("0", size=14,
                                  weight=ft.FontWeight.BOLD,
                                  color=ft.Colors.WHITE)
            self.stat_labels[key] = value_label
            card = ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Text(label, size=9,
                                color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD,
                                no_wrap=False, max_lines=2),
                        value_label,
                    ],
                    spacing=2,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=8,
                bgcolor=color,
                border_radius=10,
                height=64,
            )
            stat_cards.append(card)

        stats_row = ft.ResponsiveRow(
            controls=[
                ft.Container(content=c,
                             col={"xs": 6, "sm": 6, "md": 4, "lg": 2})
                for c in stat_cards
            ],
            spacing=6, run_spacing=6,
        )

        def _tb(label, color, handler):
            return ft.Button(
                content=ft.Text(label, size=11,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.WHITE,
                                no_wrap=True,
                                overflow=ft.TextOverflow.ELLIPSIS),
                on_click=handler, height=40,
                bgcolor=color,
                style=ft.ButtonStyle(
                    shape=ft.RoundedRectangleBorder(radius=8)),
            )

        self.status_filter = ft.Dropdown(
            label="Status",
            options=[
                ft.dropdown.Option(key="All", text="All"),
                ft.dropdown.Option(key="completed", text="Completed"),
                ft.dropdown.Option(key="paid", text="Paid"),
                ft.dropdown.Option(key="failed", text="Failed"),
                ft.dropdown.Option(key="refunded", text="Refunded"),
            ],
            value="All", height=48, text_size=11)
        self.status_filter.on_change = self.filter_payments

        self.method_filter = ft.Dropdown(
            label="Method",
            options=[
                ft.dropdown.Option(key="All", text="All"),
                ft.dropdown.Option(key="Cash", text="Cash"),
                ft.dropdown.Option(key="Bank Transfer", text="Bank Transfer"),
                ft.dropdown.Option(key="Credit Card", text="Credit Card"),
                ft.dropdown.Option(key="Cheque", text="Cheque"),
                ft.dropdown.Option(key="Online", text="Online"),
                ft.dropdown.Option(key="UPI", text="UPI"),
            ],
            value="All", height=48, text_size=11)
        self.method_filter.on_change = self.filter_payments

        # v1.8 — search field with explicit on_change + guard
        self.search_input = ft.TextField(
            hint_text="🔍 Search traveler or txn ID...",
            height=48, text_size=12,
            content_padding=ft.Padding.symmetric(
                horizontal=10, vertical=8))

        def _search_on_change(e, _f=self.search_input):
            self._typing_until = time.time() + TYPING_GUARD_SECONDS
            try:
                ctrl = getattr(e, "control", None)
                if ctrl is not None and hasattr(ctrl, "value"):
                    if _f.value != ctrl.value:
                        _f.value = ctrl.value
            except Exception:
                pass
            self.filter_payments(e)

        self.search_input.on_change = _search_on_change

        toolbar = ft.ResponsiveRow(
            controls=[
                ft.Container(
                    content=_tb("➕ Record Payment", "#27ae60",
                                self.add_payment),
                    col={"xs": 6, "sm": 4, "md": 3}),
                ft.Container(
                    content=_tb("📄 PDF", "#e74c3c",
                                self.export_pdf_selected),
                    col={"xs": 6, "sm": 4, "md": 3}),
                ft.Container(
                    content=_tb("🖨️ Print", "#9b59b6",
                                self.print_receipt_selected),
                    col={"xs": 6, "sm": 4, "md": 3}),
            ],
            spacing=8, run_spacing=8,
        )

        filter_row = ft.ResponsiveRow(
            controls=[
                ft.Container(content=self.status_filter,
                             col={"xs": 6, "sm": 4, "md": 3}),
                ft.Container(content=self.method_filter,
                             col={"xs": 6, "sm": 4, "md": 4}),
                ft.Container(content=self.search_input,
                             col={"xs": 12, "sm": 12, "md": 5}),
            ], spacing=8, run_spacing=8,
        )

        self.table = ft.DataTable(
            columns=[
                ft.DataColumn(ft.Text("Sel", size=11)),
                ft.DataColumn(ft.Text("Date", size=11)),
                ft.DataColumn(ft.Text("Traveler", size=11)),
                ft.DataColumn(ft.Text("Amount", size=11)),
                ft.DataColumn(ft.Text("Method", size=11)),
                ft.DataColumn(ft.Text("Status", size=11)),
                ft.DataColumn(ft.Text("Txn ID", size=11)),
                ft.DataColumn(ft.Text("Receipt", size=11)),
                ft.DataColumn(ft.Text("Invoice", size=11)),
                ft.DataColumn(ft.Text("Package Balance", size=11)),
                ft.DataColumn(ft.Text("Inv Pend", size=11)),
                ft.DataColumn(ft.Text("Actions", size=11)),
            ],
            rows=[], column_spacing=10,
            heading_row_color=ft.Colors.BLUE_GREY_800,
            heading_row_height=40,
            data_row_min_height=44,
            data_row_max_height=58,
            border=ft.Border.all(1, ft.Colors.GREY_300),
            border_radius=10,
        )

        self.selection_label = ft.Text("", size=10,
                                       color=ft.Colors.BLUE_700,
                                       weight=ft.FontWeight.BOLD,
                                       italic=True)
        self.filter_summary = ft.Text("", size=10,
                                      color=ft.Colors.GREY_700,
                                      italic=True)

        self.root = ft.Container(
            content=ft.Column(
                controls=[
                    stats_row,
                    ft.Container(content=toolbar, padding=8,
                                 bgcolor=ft.Colors.WHITE, border_radius=10),
                    ft.Container(content=filter_row, padding=8,
                                 bgcolor=ft.Colors.WHITE, border_radius=10),
                    ft.Container(
                        content=ft.Column([
                            ft.Text("💡 Paid = advance/partial; Completed = "
                                    "full package payment. Package Balance "
                                    "shows the traveler total.",
                                    size=10,
                                    color=ft.Colors.GREY_600,
                                    italic=True),
                            self.filter_summary,
                            self.selection_label,
                            ft.Row([self.table],
                                   scroll=ft.ScrollMode.ADAPTIVE),
                        ], spacing=6),
                        bgcolor=ft.Colors.WHITE,
                        border_radius=10, padding=10),
                ],
                spacing=10, scroll=ft.ScrollMode.AUTO,
            ),
            padding=10, bgcolor="#f0f2f5", expand=True,
        )

    # -----------------------------------------------------------------------------
    # refresh — v1.8 preserves filters, uses _safe_update
    # -----------------------------------------------------------------------------
    def refresh(self):
        try:
            self.payments = self.db.get_payments()
            self.travelers = {
                t['id']: (f"{t.get('first_name', '')} "
                          f"{t.get('last_name', '')}").strip() or "Unnamed"
                for t in self.db.get_travelers()
            }
            self.receipts = {r['payment_id']: r
                             for r in self.db.get_receipts()}
            self.invoices = {i['id']: i for i in self.db.get_invoices()}
            self.batches = {b['id']: b for b in self.db.get_batches()}

            self.traveler_details = {}
            for t in self.db.get_travelers():
                tid = t['id']
                bid = t.get('batch_id')
                if bid and bid in self.batches:
                    b = self.batches[bid]
                    self.traveler_details[tid] = {
                        'batch_price': money_decimal(b.get('price', 0)),
                        'batch_name': b.get('batch_name', 'Unknown'),
                        'batch_id': bid,
                    }
                else:
                    self.traveler_details[tid] = {
                        'batch_price': Decimal('0.00'), 'batch_name': 'No Batch',
                        'batch_id': None,
                    }

            print(f"[PAYMENTS] loaded {len(self.payments)} payments, "
                  f"{len(self.travelers)} travelers, "
                  f"{len(self.receipts)} receipts, "
                  f"{len(self.invoices)} invoices")

            # v1.8 — re-apply filters so auto-refresh doesn't wipe them
            self._apply_filters_internal()
            self.update_summary_stats()
            self._safe_update()
        except Exception as ex:
            print(f"Payments refresh error: {ex}")
            import traceback
            traceback.print_exc()

    # v1.8 — filter logic without UI
    def _apply_filters_internal(self):
        def _status_key(value):
            key = str(value or "").strip().lower().replace(" ", "_")
            return "paid" if key == "pending" else key

        def _method_key(value):
            return " ".join(str(value or "").strip().lower().split())

        search = (self.search_input.value or "").strip().lower() \
            if self.search_input else ""
        status = str((self.status_filter.value or "All")).strip() \
            if self.status_filter else "All"
        method = str((self.method_filter.value or "All")).strip() \
            if self.method_filter else "All"
        status_is_all = status.casefold() == "all"
        method_is_all = method.casefold() == "all"

        filtered = self.payments
        if not status_is_all:
            filtered = [p for p in filtered
                        if _status_key(p.get('status')) == _status_key(status)]
        if not method_is_all:
            filtered = [p for p in filtered
                        if _method_key(p.get('payment_method')) == _method_key(method)]
        if search:
            def match(p):
                tname = " ".join(self.travelers.get(
                    p.get('traveler_id', ''), '').lower().split())
                txn = str(p.get('transaction_id', '') or '').lower().strip()
                payment_id = str(p.get('id', '') or '').lower().strip()
                invoice_id = str(p.get('invoice_id', '') or '').lower().strip()
                return (search in tname or search in txn
                        or search in payment_id or search in invoice_id)
            filtered = [p for p in filtered if match(p)]

        # A filter change can hide the previously selected row. Do not leave
        # the toolbar referring to a payment that is no longer visible.
        if (self._selected_payment_id
                and not any(p.get('id') == self._selected_payment_id
                            for p in filtered)):
            self._selected_payment_id = None
            if self.selection_label is not None:
                self.selection_label.value = ""

        print(f"[PAYMENTS][FILTER] status={status!r} method={method!r} "
              f"search={search!r} matched={len(filtered)}/{len(self.payments)}",
              flush=True)

        self.display_payments(filtered)
        if self.filter_summary is not None:
            active = []
            if not status_is_all:
                shown_status = "Paid" if _status_key(status) == "paid" else status.title()
                active.append(f"Status: {shown_status}")
            if not method_is_all:
                active.append(f"Method: {method}")
            if search:
                active.append(f"Search: {search}")
            scope = " • ".join(active) if active else "All payments"
            self.filter_summary.value = f"Showing {len(filtered)} payment(s) — {scope}"

    def display_payments(self, payments=None):
        if payments is None:
            payments = self.payments

        # Package completion is a traveler-level fact. It must use every
        # received installment, not just rows left in the current Paid,
        # Completed, method, or search filter.
        traveler_paid = {}
        for p in self.payments:
            tid = p.get('traveler_id')
            status_key = str(p.get('status', '')).strip().lower()
            if tid and status_key in {'paid', 'completed'}:
                traveler_paid[tid] = (
                    traveler_paid.get(tid, Decimal('0.00'))
                    + money_decimal(p.get('amount', 0)))

        self.table.rows.clear()
        for p in payments:
            tid = p.get('traveler_id', '')
            pid = p.get('id')
            date_str = (str(p.get('payment_date', ''))[:10]
                        if p.get('payment_date') else '')
            traveler_name = self.travelers.get(tid, 'Unknown')
            amount_text = f"₹{money_decimal(p.get('amount', 0)):,.0f}"
            method = str(p.get('payment_method', ''))
            status = str(p.get('status', 'completed'))
            status_key = status.strip().lower()
            status_label = status.title()
            status_color = ("#27ae60" if status_key == "completed"
                            else "#2ecc71" if status_key == "paid"
                            else "#e74c3c" if status_key == "failed"
                            else "#95a5a6")
            txn = str(p.get('transaction_id', '') or '')[:12]
            receipt = self.receipts.get(pid)
            receipt_no = (receipt.get('receipt_no', '—')
                          if receipt else '—')
            inv_id = p.get('invoice_id', '')
            inv_no = ''
            if inv_id and inv_id in self.invoices:
                inv_no = self.invoices[inv_id].get('invoice_no', '')[:14]

            traveler_info = self.traveler_details.get(
                tid, {'batch_price': Decimal('0.00'), 'batch_name': 'No Batch'})
            batch_price = traveler_info['batch_price']
            total_paid = traveler_paid.get(tid, Decimal('0.00'))
            package_pending = batch_price - total_paid

            if batch_price > 0:
                if package_pending <= 0:
                    pkg_txt = "✅ Fully Paid"
                    pkg_color = "#27ae60"
                else:
                    pkg_txt = f"₹{package_pending:,.0f}"
                    pkg_color = ("#e67e22"
                                 if package_pending < batch_price * Decimal('0.5')
                                 else "#e74c3c")
            else:
                pkg_txt = "N/A"
                pkg_color = "#95a5a6"

            inv_pending = 0
            if inv_id and inv_id in self.invoices:
                inv = self.invoices[inv_id]
                if str(inv.get('status', '')).strip().lower() in {'pending', 'partially_paid'}:
                    inv_pending = money_decimal(
                        inv.get('rounded_total', inv.get('total_amount', 0)))

            if inv_pending > 0:
                inv_txt = f"₹{inv_pending:,.0f}"
                inv_color = "#f39c12"
            elif inv_id and inv_id in self.invoices:
                inv_txt = "✅ Paid"
                inv_color = "#27ae60"
            else:
                inv_txt = "N/A"
                inv_color = "#95a5a6"

            is_selected = (self._selected_payment_id == pid)

            actions = ft.Row(
                controls=[
                    ft.IconButton(icon=ft.Icons.EDIT,
                                  icon_color="#f39c12", icon_size=18,
                                  tooltip="Edit",
                                  on_click=lambda e, pp=p:
                                      self.edit_payment(pp)),
                    ft.IconButton(icon=ft.Icons.RECEIPT_LONG,
                                  icon_color="#3498db", icon_size=18,
                                  tooltip="View Receipt",
                                  on_click=lambda e, pp=p:
                                      self.view_specific_receipt(pp)),
                    ft.IconButton(icon=ft.Icons.PICTURE_AS_PDF,
                                  icon_color="#e74c3c", icon_size=18,
                                  tooltip="PDF",
                                  on_click=lambda e, pp=p:
                                      self.export_single_receipt_pdf(pp)),
                    ft.IconButton(icon=ft.Icons.PRINT,
                                  icon_color="#9b59b6", icon_size=18,
                                  tooltip="Print",
                                  on_click=lambda e, pp=p:
                                      self.print_single_receipt(pp)),
                ], spacing=0,
            )

            def _on_row_tap(e, pp=p, pid=pid):
                try:
                    self._select_payment(pid)
                except Exception as ex:
                    print(f"[PAYMENTS] row tap error: {ex}")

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
                        ft.DataCell(ft.Text(date_str, size=10)),
                        ft.DataCell(ft.Text(traveler_name[:18], size=10,
                                            weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(amount_text, size=10,
                                            weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(method[:12], size=10)),
                        ft.DataCell(ft.Text(status_label, size=10,
                                            color=status_color,
                                            weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(txn, size=10)),
                        ft.DataCell(ft.Text(str(receipt_no)[:14], size=10)),
                        ft.DataCell(ft.Text(str(inv_no), size=10)),
                        ft.DataCell(ft.Text(pkg_txt, size=10,
                                            color=pkg_color)),
                        ft.DataCell(ft.Text(inv_txt, size=10,
                                            color=inv_color)),
                        ft.DataCell(actions),
                    ]))

    # v1.8 — leaf-only updates
    def _select_payment(self, payment_id):
        if self._selected_payment_id == payment_id:
            self._selected_payment_id = None
        else:
            self._selected_payment_id = payment_id

        if self.selection_label:
            if self._selected_payment_id:
                p = next((x for x in self.payments
                          if x.get('id') == self._selected_payment_id), None)
                if p:
                    self.selection_label.value = (
                        f"✅ Selected: "
                        f"{self.travelers.get(p.get('traveler_id',''),'?')} "
                        f"| ₹{money_decimal(p.get('amount', 0)):,.0f} "
                        f"| Txn: {str(p.get('transaction_id',''))[:12]}")
                else:
                    self.selection_label.value = ""
            else:
                self.selection_label.value = ""

        # Preserve the active status/method/search filters after selection.
        # Re-rendering with display_payments() without arguments would reset a
        # Paid/Completed filtered view back to all payment rows.
        try:
            self._apply_filters_internal()
            self._update_table_only()  # v1.8
        except Exception as ex:
            import traceback
            print(
                f"[PAYMENTS][FILTER_VIEW_ERROR] selection="
                f"{self._selected_payment_id!r} "
                f"status={getattr(self.status_filter, 'value', None)!r} "
                f"method={getattr(self.method_filter, 'value', None)!r}: {ex}",
                flush=True)
            traceback.print_exc()

    def _get_selected_payment(self):
        if not self._selected_payment_id:
            return None
        return next((p for p in self.payments
                     if p.get('id') == self._selected_payment_id), None)

    def edit_payment(self, payment):
        dlg = PaymentEditDialog(
            self.page, self.db, self.current_user, payment,
            on_save=self.refresh)
        dlg.show()

    # v1.8 — leaf-only update (search box safe)
    def filter_payments(self, e=None):
        try:
            self._apply_filters_internal()
            self._update_table_only()
        except Exception as ex:
            import traceback
            print(
                f"[PAYMENTS][FILTER_VIEW_ERROR] status="
                f"{getattr(self.status_filter, 'value', None)!r} "
                f"method={getattr(self.method_filter, 'value', None)!r} "
                f"search={getattr(self.search_input, 'value', None)!r}: {ex}",
                flush=True)
            traceback.print_exc()

    def add_payment(self, e):
        dlg = PaymentDialog(self.page, self.db, self.current_user,
                            on_save=self.refresh)
        dlg.show()

    def view_specific_receipt(self, payment):
        receipts = self.db.get_receipts(payment.get('id'))
        if not receipts:
            self._snack("ℹ️ No receipt — generating one now")
            self.generate_receipt_for_payment(payment)
            return

        receipt = receipts[0]
        traveler_name = self.travelers.get(
            payment.get('traveler_id', ''), 'Unknown')

        company_name = "Alhudha Haj Travel"
        try:
            if not self.db.company_settings.empty:
                company_name = str(
                    self.db.company_settings.iloc[0].get(
                        'company_name', company_name))
        except Exception:
            pass

        amount_in_words = number_to_words_indian(
            int(receipt.get('amount', 0) or 0))
        tid = payment.get('traveler_id', '')
        traveler_info = self.traveler_details.get(
            tid, {'batch_price': Decimal('0.00'), 'batch_name': 'No Batch'})
        batch_price = traveler_info['batch_price']
        total_paid = sum(
            (money_decimal(p.get('amount', 0)) for p in self.payments
             if p.get('traveler_id') == tid), Decimal('0.00'))
        package_pending = batch_price - total_paid

        inv_id = payment.get('invoice_id', '')
        inv_pending = Decimal('0.00')
        inv_no = 'N/A'
        if inv_id and inv_id in self.invoices:
            inv = self.invoices[inv_id]
            inv_no = inv.get('invoice_no', 'N/A')
            if str(inv.get('status', '')).strip().lower() in {'pending', 'partially_paid'}:
                inv_pending = money_decimal(
                    inv.get('rounded_total', inv.get('total_amount', 0)))

        details = (
            f"Company:  {company_name}\n"
            f"Receipt No:  {receipt.get('receipt_no', '')}\n"
            f"Date:  {str(receipt.get('receipt_date', ''))[:10]}\n"
            f"Received From:  {traveler_name}\n"
            f"Amount:  ₹{money_decimal(receipt.get('amount', 0)):,.2f}\n"
            f"Amount in Words:  {amount_in_words}\n"
            f"Method:  {payment.get('payment_method', 'N/A')}\n"
            f"Transaction ID:  {payment.get('transaction_id', 'N/A')}\n"
            f"Invoice No:  {inv_no}\n"
            f"Status:  {str(payment.get('status', 'paid')).title()}\n"
            f"\nPAYMENT SUMMARY\n"
            f"  Total Package:  ₹{batch_price:,.2f}\n"
            f"  Total Paid:  ₹{total_paid:,.2f}\n"
            f"  Package Pending:  ₹{package_pending:,.2f}  (without GST)\n"
            f"  Invoice Pending:  ₹{inv_pending:,.2f}  (with GST)"
        )

        dialog = ft.AlertDialog(
            title=ft.Text(f"🧾 Receipt: {receipt.get('receipt_no', '')}",
                          weight=ft.FontWeight.BOLD, size=14),
            content=ft.Container(
                content=ft.Text(details, size=11,
                                font_family="Consolas", selectable=True),
                width=520, height=440, padding=10),
            actions=[
                ft.Button(content=ft.Text("Close"),
                          on_click=lambda e: self.page.pop_dialog(),
                          bgcolor=ft.Colors.BLUE_700,
                          color=ft.Colors.WHITE),
            ],
        )
        self.page.show_dialog(dialog)

    def export_pdf_selected(self, e):
        p = self._get_selected_payment()
        if not p:
            self._snack("⚠️ Tap a row first to select it, then tap 📄 PDF")
            return
        self.export_single_receipt_pdf(p)

    def export_single_receipt_pdf(self, payment):
        receipts = self.db.get_receipts(payment.get('id'))
        if not receipts:
            self._snack("⚠️ No receipt found for this payment")
            return
        receipt = receipts[0]

        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.platypus import (
                SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer)
            from reportlab.lib import colors as rl_colors
            from reportlab.lib.styles import (
                getSampleStyleSheet, ParagraphStyle)
            from reportlab.lib.enums import TA_CENTER, TA_LEFT
            from reportlab.lib.units import cm

            company_name = "Alhudha Haj Travel"
            try:
                if not self.db.company_settings.empty:
                    company_name = str(
                        self.db.company_settings.iloc[0].get(
                            'company_name', company_name))
            except Exception:
                pass

            tid = payment.get('traveler_id', '')
            traveler = self.db.get_traveler_by_id(tid)
            traveler_name = (
                f"{traveler.get('first_name', '')} "
                f"{traveler.get('last_name', '')}").strip() or "Unknown"
            bid = payment.get('batch_id', '')
            batch = self.db.get_batch_by_id(bid) if bid else None
            batch_price = (money_decimal(batch.get('price', 0))
                           if batch else Decimal('0.00'))
            batch_name = (batch.get('batch_name', 'No Batch')
                          if batch else 'No Batch')

            total_paid = sum(
                (money_decimal(p.get('amount', 0)) for p in self.payments
                 if p.get('traveler_id') == tid), Decimal('0.00'))
            package_pending = batch_price - total_paid

            inv_id = payment.get('invoice_id', '')
            inv_pending = Decimal('0.00')
            inv_no = 'N/A'
            if inv_id and inv_id in self.invoices:
                inv = self.invoices[inv_id]
                inv_no = inv.get('invoice_no', 'N/A')
                if str(inv.get('status', '')).strip().lower() in {'pending', 'partially_paid'}:
                    inv_pending = money_decimal(
                        inv.get('rounded_total', inv.get('total_amount', 0)))

            amount_in_words = number_to_words_indian(
                int(receipt.get('amount', 0) or 0))

            base = get_app_base_path()
            receipts_dir = Path(base) / "receipts"
            receipts_dir.mkdir(exist_ok=True)
            filename = (f"receipt_{receipt.get('receipt_no', 'NA')}_"
                        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf")
            filepath = receipts_dir / filename

            doc = SimpleDocTemplate(
                str(filepath), pagesize=A4,
                topMargin=2 * cm, bottomMargin=2.5 * cm,
                leftMargin=1.5 * cm, rightMargin=1.5 * cm)
            elements = []
            styles = getSampleStyleSheet()

            title_style = ParagraphStyle(
                'T', parent=styles['Heading1'], fontSize=20,
                alignment=TA_CENTER, spaceAfter=10)
            subtitle_style = ParagraphStyle(
                'S', parent=styles['Heading2'], fontSize=14,
                alignment=TA_CENTER, spaceAfter=20)
            label_style = ParagraphStyle(
                'L', parent=styles['Normal'], fontSize=11,
                alignment=TA_LEFT, fontName='Helvetica-Bold')
            value_style = ParagraphStyle(
                'V', parent=styles['Normal'], fontSize=11,
                alignment=TA_LEFT)
            footer_style = ParagraphStyle(
                'F', parent=styles['Normal'], fontSize=10,
                alignment=TA_CENTER, fontName='Helvetica',
                italic=True, textColor=rl_colors.HexColor('#7f8c8d'),
                spaceBefore=20)

            elements.append(Paragraph(company_name, title_style))
            elements.append(Paragraph("PAYMENT RECEIPT", subtitle_style))
            elements.append(Spacer(1, 10))

            receipt_data = [
                ["Receipt No:", receipt.get('receipt_no', '')],
                ["Date:", str(receipt.get('receipt_date', ''))[:10]],
                ["Received from:", traveler_name],
                ["Batch:", batch_name],
                ["Amount:", f"₹{float(receipt.get('amount', 0) or 0):,.2f}"],
                ["Amount in Words:", amount_in_words],
                ["Payment Method:", payment.get('payment_method', 'N/A')],
                ["Transaction ID:", payment.get('transaction_id', 'N/A')],
                ["Invoice No:", inv_no],
                ["Status:", str(payment.get('status', 'paid')).title()],
                ["", ""],
                ["📊 PAYMENT SUMMARY", ""],
                ["Total Package:", f"₹{batch_price:,.2f}"],
                ["Total Paid:", f"₹{total_paid:,.2f}"],
                ["Package Pending:",
                 f"₹{package_pending:,.2f} (without GST)"],
                ["Invoice Pending:",
                 f"₹{inv_pending:,.2f} (with GST)"],
            ]

            table_data = []
            for label, value in receipt_data:
                table_data.append([
                    Paragraph(f"<b>{label}</b>", label_style),
                    Paragraph(str(value), value_style)])

            table = Table(table_data, colWidths=[4.5 * cm, 8 * cm])
            table.setStyle(TableStyle([
                ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 0), (-1, -1), 10),
                ('LEFTPADDING', (0, 0), (-1, -1), 5),
                ('RIGHTPADDING', (0, 0), (-1, -1), 5),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('BACKGROUND', (0, 11), (-1, 11),
                 rl_colors.HexColor('#f0f0f0')),
                ('SPAN', (0, 11), (1, 11)),
            ]))

            elements.append(table)
            elements.append(Spacer(1, 20))
            elements.append(Paragraph("Thank you for your payment!",
                                      footer_style))
            doc.build(elements)

            url = send_file_to_user(self.page, str(filepath), "Receipt PDF")
            self._snack(f"✅ PDF saved: {filepath.name}")
            if url:
                try:
                    self.page.launch_url(url)
                except Exception:
                    pass
        except Exception as ex:
            import traceback
            traceback.print_exc()
            self._snack(f"❌ PDF error: {ex}")

    def print_receipt_selected(self, e):
        p = self._get_selected_payment()
        if not p:
            self._snack("⚠️ Tap a row first to select it, then tap 🖨️ Print")
            return
        self.print_single_receipt(p)

    def print_single_receipt(self, payment):
        self._snack("🖨️ Generating PDF — press Ctrl+P when it opens")
        self.export_single_receipt_pdf(payment)

    def generate_receipt_for_payment(self, payment):
        receipts = self.db.get_receipts(payment.get('id'))
        if receipts:
            self._snack(f"ℹ️ Receipt exists: "
                        f"{receipts[0].get('receipt_no', '')}")
            return
        try:
            self.db._generate_receipt(payment)
            try:
                self.db.log_activity(
                    self.current_user['id'], "generate_receipt",
                    f"Generated receipt for payment {payment.get('id')}")
            except Exception:
                pass
            self.refresh()
            self._snack("✅ Receipt generated")
        except Exception as ex:
            self._snack(f"❌ {ex}")

    def update_summary_stats(self):
        received_statuses = {'paid', 'completed'}
        received = sum((money_decimal(p.get('amount', 0))
                        for p in self.payments
                        if str(p.get('status', '')).strip().lower()
                        in received_statuses), Decimal('0.00'))
        completed = sum((money_decimal(p.get('amount', 0))
                         for p in self.payments
                         if str(p.get('status', '')).strip().lower() == 'completed'),
                        Decimal('0.00'))
        pending = sum((money_decimal(p.get('amount', 0))
                       for p in self.payments
                       if str(p.get('status', '')).strip().lower() == 'paid'),
                      Decimal('0.00'))
        receipt_count = len(self.receipts)

        traveler_paid = {}
        for p in self.payments:
            tid = p.get('traveler_id')
            status_key = str(p.get('status', '')).strip().lower()
            if tid and status_key in received_statuses:
                traveler_paid[tid] = (
                    traveler_paid.get(tid, Decimal('0.00'))
                    + money_decimal(p.get('amount', 0)))

        total_package_pending = Decimal('0.00')
        for tid, info in self.traveler_details.items():
            bp = info['batch_price']
            paid = traveler_paid.get(tid, Decimal('0.00'))
            if bp - paid > 0:
                total_package_pending += (bp - paid)

        total_invoice_pending = Decimal('0.00')
        for inv in self.invoices.values():
            if str(inv.get('status', '')).strip().lower() in {'pending', 'partially_paid'}:
                total_invoice_pending += money_decimal(
                    inv.get('rounded_total', inv.get('total_amount', 0)))

        def _short(v):
            try:
                n = float(v)
            except Exception:
                return "₹0"
            if n >= 10000000:
                return f"₹{n/10000000:.2f}Cr"
            if n >= 100000:
                return f"₹{n/100000:.2f}L"
            if n >= 1000:
                return f"₹{n/1000:.1f}K"
            return f"₹{n:,.0f}"

        # Total means money actually received; failed/refunded rows must not
        # inflate the dashboard financial summary.
        self.stat_labels['total'].value = _short(received)
        self.stat_labels['completed'].value = _short(completed)
        self.stat_labels['paid'].value = _short(pending)
        self.stat_labels['receipts'].value = str(receipt_count)
        self.stat_labels['package_pending'].value = _short(
            total_package_pending)
        self.stat_labels['invoice_pending'].value = _short(
            total_invoice_pending)

    # v1.8 — no page.update()
    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[PAYMENTS] snack failed: {ex}")


# =================================================================================
# 13.1 — CLASS: PaymentDialog  (v1.8 — typing guard + leaf-only updates)
# =================================================================================
class PaymentDialog:

    def __init__(self, page, db, current_user, traveler=None,
                 on_save=None):
        self.page = page
        self.db = db
        self.current_user = current_user
        self.selected_traveler = traveler
        self.on_save = on_save
        self.settings_manager = SettingsManager(db)
        self.payment_data = {}

        self.traveler_dropdown = None
        self.batch_label = None
        self.total_amount_label = None
        self.total_paid_label = None
        self.pending_amount_label = None
        self.amount_field = None
        self.remaining_label = None
        self.method_dropdown = None
        self.trans_field = None
        self.generate_invoice_check = None
        self.notes_field = None
        self.save_btn = None
        self.dialog = None

        self._current_traveler_id = None
        self._batch_price = 0.0
        self._total_paid = 0.0
        # v1.8 — typing guard
        self._typing_until = 0.0

        self.setup_ui()
        if traveler:
            self.select_traveler(traveler.get('id'))

    # v1.8 — field helper
    def _field(self, **kwargs):
        if "content_padding" not in kwargs:
            kwargs["content_padding"] = ft.Padding.symmetric(
                horizontal=10, vertical=10)
        field = ft.TextField(**kwargs)

        def _on_change(e, _f=field):
            self._typing_until = time.time() + TYPING_GUARD_SECONDS
            try:
                ctrl = getattr(e, "control", None)
                if ctrl is not None and hasattr(ctrl, "value"):
                    if _f.value != ctrl.value:
                        _f.value = ctrl.value
            except Exception:
                pass

        field.on_change = _on_change
        return field

    # v1.8 — leaf-only update for traveler info row
    def _update_traveler_labels(self):
        for c in (self.batch_label, self.total_amount_label,
                  self.total_paid_label, self.pending_amount_label):
            try:
                if c is not None:
                    c.update()
            except Exception:
                pass

    def setup_ui(self):
        traveler_options = []
        try:
            for t in self.db.get_travelers():
                name = (f"{t.get('first_name', '')} "
                        f"{t.get('last_name', '')}").strip()
                passport = t.get('passport_no', '')
                label = f"{name} ({passport})" if passport else name
                traveler_options.append(
                    ft.dropdown.Option(key=str(t['id']), text=label[:60]))
        except Exception:
            pass

        self.traveler_dropdown = ft.Dropdown(
            label="Traveler *",
            options=traveler_options or [ft.dropdown.Option(
                key="", text="No travelers available")],
            value="", height=48, text_size=12)
        self.traveler_dropdown.on_change = self.on_traveler_change

        self.batch_label = ft.Text("Not assigned", size=11,
                                   color="#2c3e50")
        self.total_amount_label = ft.Text("₹0", size=12,
                                          weight=ft.FontWeight.BOLD,
                                          color="#2c3e50")
        self.total_paid_label = ft.Text("₹0", size=12,
                                        weight=ft.FontWeight.BOLD,
                                        color="#27ae60")
        self.pending_amount_label = ft.Text("₹0", size=13,
                                            weight=ft.FontWeight.BOLD,
                                            color="#e74c3c")

        def info_row(label, control):
            return ft.Row([
                ft.Text(label, width=150,
                        weight=ft.FontWeight.BOLD, size=11),
                control,
            ], spacing=8)

        # v1.8 — amount_field with explicit on_change + guard
        self.amount_field = self._field(
            label="💵 Payment Amount (₹) *",
            value="0", height=48, text_size=13)

        def _amount_on_change(e, _f=self.amount_field):
            self._typing_until = time.time() + TYPING_GUARD_SECONDS
            try:
                ctrl = getattr(e, "control", None)
                if ctrl is not None and hasattr(ctrl, "value"):
                    if _f.value != ctrl.value:
                        _f.value = ctrl.value
            except Exception:
                pass
            self.on_amount_changed(e)

        self.amount_field.on_change = _amount_on_change

        self.remaining_label = ft.Text("₹0", size=12,
                                       weight=ft.FontWeight.BOLD,
                                       color="#3498db")

        self.method_dropdown = ft.Dropdown(
            label="Payment Method",
            options=[
                ft.dropdown.Option(key="Cash", text="Cash"),
                ft.dropdown.Option(key="Bank Transfer", text="Bank Transfer"),
                ft.dropdown.Option(key="Credit Card", text="Credit Card"),
                ft.dropdown.Option(key="Cheque", text="Cheque"),
                ft.dropdown.Option(key="Online", text="Online"),
                ft.dropdown.Option(key="UPI", text="UPI"),
            ],
            value="Cash", height=48, text_size=12)

        self.trans_field = self._field(
            label="Transaction ID (optional)",
            hint_text="Leave blank to auto-generate",
            height=48, text_size=12)

        self.generate_invoice_check = ft.Checkbox(
            label="Create tax invoice before full payment (MOEA/Haj/Umrah)",
            value=False)

        self.notes_field = self._field(
            label="Notes", multiline=True,
            min_lines=2, max_lines=3, text_size=12)

        self.save_btn = ft.Button(
            content=ft.Text("💾 Record Payment"),
            on_click=self.save_payment,
            bgcolor=ft.Colors.GREEN_600,
            color=ft.Colors.WHITE, height=45)

        content = ft.Column(
            controls=[
                self.traveler_dropdown,
                info_row("Batch:", self.batch_label),
                info_row("💰 Total Package:", self.total_amount_label),
                info_row("✅ Total Paid:", self.total_paid_label),
                info_row("⚠️ Pending:", self.pending_amount_label),
                ft.Divider(height=10),
                self.amount_field,
                info_row("📊 Remaining:", self.remaining_label),
                self.method_dropdown,
                self.trans_field,
                self.generate_invoice_check,
                self.notes_field,
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
        )

        dialog_w, dialog_h = responsive_dialog_size(self.page, 540, 640)

        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("💰 Record Payment",
                          weight=ft.FontWeight.BOLD, size=15),
            content=ft.Container(content=content,
                                 width=dialog_w, height=dialog_h, padding=10),
            actions=[
                ft.TextButton(content=ft.Text("Cancel"),
                              on_click=lambda e: self._close()),
                self.save_btn,
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )

    def select_traveler(self, traveler_id):
        try:
            self.traveler_dropdown.value = str(traveler_id)
        except Exception:
            pass
        self.update_traveler_info()

    def on_traveler_change(self, e):
        self._typing_until = time.time() + TYPING_GUARD_SECONDS
        self.update_traveler_info()

    # v1.8 — leaf-only updates
    def update_traveler_info(self):
        tid = self.traveler_dropdown.value
        if not tid:
            self.batch_label.value = "Not assigned"
            self.total_amount_label.value = "₹0"
            self.total_paid_label.value = "₹0"
            self.pending_amount_label.value = "₹0"
            self._batch_price = 0
            self._total_paid = 0
            self._current_traveler_id = None
            self._update_traveler_labels()  # v1.8
            return

        try:
            traveler = self.db.get_traveler_by_id(tid)
        except Exception:
            traveler = None

        if not traveler:
            self.batch_label.value = "Traveler not found"
            self._update_traveler_labels()
            return

        self._current_traveler_id = tid
        batch_id = traveler.get('batch_id')

        if not batch_id:
            self.batch_label.value = "No batch assigned"
            self.total_amount_label.value = "₹0"
            self.total_paid_label.value = "₹0"
            self.pending_amount_label.value = "₹0"
            self._batch_price = 0
            self._total_paid = 0
            self._update_traveler_labels()
            return

        batch = None
        try:
            for b in self.db.get_batches():
                if b.get('id') == batch_id:
                    batch = b
                    break
        except Exception:
            pass

        if not batch:
            self.batch_label.value = "Batch not found"
            self._update_traveler_labels()
            return

        batch_price = money_decimal(batch.get('price', 0))
        batch_name = batch.get('batch_name', 'Unknown')
        self._batch_price = batch_price

        try:
            payments = self.db.get_payments(traveler_id=tid)
            total_paid = sum((money_decimal(p.get('amount', 0))
                              for p in payments
                              if str(p.get('status', '')).strip().lower()
                              in {'paid', 'completed'}), Decimal('0.00'))
        except Exception:
            total_paid = Decimal('0.00')
        self._total_paid = total_paid

        pending = batch_price - total_paid
        if pending < 0:
            pending = 0

        self.batch_label.value = f"{batch_name} (₹{batch_price:,.0f})"
        self.total_amount_label.value = f"₹{batch_price:,.2f}"
        self.total_paid_label.value = f"₹{total_paid:,.2f}"
        self.pending_amount_label.value = f"₹{pending:,.2f}"
        self.pending_amount_label.color = (
            "#27ae60" if pending <= 0 else "#e74c3c")

        if pending <= 0:
            self.save_btn.disabled = True
            self.amount_field.disabled = True
            self.amount_field.value = "0"
        else:
            self.save_btn.disabled = False
            self.amount_field.disabled = False
            self.amount_field.value = f"{pending:.2f}"

        self.on_amount_changed(None)
        self._update_traveler_labels()  # v1.8

    # v1.8 — leaf-only update for amount change
    def on_amount_changed(self, e):
        pending = self._batch_price - self._total_paid
        if pending < 0:
            pending = 0

        try:
            amount = money_decimal(self.amount_field.value or 0)
        except (ValueError, TypeError):
            amount = Decimal('0.00')

        remaining = pending - amount
        if remaining < 0:
            remaining = 0

        self.remaining_label.value = f"₹{remaining:,.2f}"
        if remaining == 0:
            self.remaining_label.color = "#27ae60"
        else:
            self.remaining_label.color = "#3498db"

        # v1.8 — leaf-only updates
        try:
            self.remaining_label.update()
        except Exception:
            pass
        try:
            self.save_btn.update()
        except Exception:
            pass

    def save_payment(self, e):
        try:
            tid = self.traveler_dropdown.value
            if not tid:
                self._snack("⚠️ Please select a traveler")
                return

            try:
                amount = money_decimal(self.amount_field.value or 0)
            except (ValueError, TypeError):
                amount = Decimal('0.00')
            if amount <= 0:
                self._snack("⚠️ Please enter a valid amount")
                return

            traveler = self.db.get_traveler_by_id(tid)
            batch_id = traveler.get('batch_id') if traveler else None

            batch_price = Decimal('0.00')
            if batch_id:
                try:
                    for b in self.db.get_batches():
                        if b.get('id') == batch_id:
                            batch_price = money_decimal(b.get('price', 0))
                            break
                except Exception:
                    pass

            try:
                payments = self.db.get_payments(traveler_id=tid)
                total_paid = sum((money_decimal(p.get('amount', 0))
                                  for p in payments
                                  if str(p.get('status', '')).strip().lower()
                                  in {'paid', 'completed'}), Decimal('0.00'))
            except Exception:
                total_paid = Decimal('0.00')

            pending_before = batch_price - total_paid
            if amount > pending_before + Decimal('0.01'):
                self._snack(
                    f"⚠️ Payment (₹{amount:,.2f}) exceeds pending "
                    f"(₹{pending_before:,.2f})")
                return

            invoice_id = ''
            existing_invoice = next(
                (inv for inv in self.db.get_invoices(traveler_id=tid)
                 if str(inv.get('status', '')).strip().lower() == 'pending'),
                None)
            if existing_invoice:
                # Once a pre-payment invoice exists, all later installments
                # must remain on the same account automatically.
                invoice_id = str(existing_invoice.get('id') or '')
            elif self.generate_invoice_check.value and batch_id:
                tax = self.settings_manager.get_tax_settings()
                try:
                    gst_rate = money_decimal(tax.get('gst_percentage', 5))
                    tcs_rate = money_decimal(tax.get('tcs_percentage', 2))
                except Exception:
                    gst_rate = Decimal('5.00')
                    tcs_rate = Decimal('2.00')
                try:
                    invoice_id = self.db.generate_invoice(
                        tid, batch_id, batch_price, gst_rate, tcs_rate,
                        allow_pre_payment=True)
                except Exception as inv_ex:
                    print(f"[INVOICE] failed: {inv_ex}")

            trans_id = (self.trans_field.value or '').strip()
            if not trans_id:
                trans_id = str(uuid.uuid4())[:8]

            self.payment_data = {
                'traveler_id': tid,
                'batch_id': batch_id,
                'amount': amount,
                'payment_method': self.method_dropdown.value or 'Cash',
                # An installment is Paid; the final installment is Completed.
                'status': ('completed' if batch_price > 0 and
                           total_paid + amount + Decimal('0.01') >= batch_price
                           else 'paid'),
                'transaction_id': trans_id,
                'invoice_id': invoice_id,
                'notes': (self.notes_field.value or '').strip(),
            }

            pid = self.db.add_payment(self.payment_data)
            try:
                self.db.log_activity(
                    self.current_user['id'], "add_payment",
                    f"Recorded payment of ₹{amount:,.2f}")
            except Exception:
                pass

            new_total = total_paid + amount
            new_pending = batch_price - new_total
            if new_pending < 0:
                new_pending = 0

            print(f"[PAYMENT] Recorded: id={pid!r} traveler={tid!r} "
                  f"amount=₹{amount:,.2f} status={self.payment_data['status']!r} "
                  f"total=₹{new_total:,.2f} pending=₹{new_pending:,.2f} "
                  f"invoice_id={invoice_id!r}", flush=True)

            self._typing_until = 0.0
            self.page.pop_dialog()
            self._snack("✅ Payment recorded successfully!")

            if self.on_save:
                self.on_save()
        except Exception as ex:
            log_exception("PAYMENTS", "payment_dialog.save", ex,
                          traveler_id=self.payment_data.get('traveler_id'))
            self._snack(f"❌ {ex}")

    def _close(self):
        self._typing_until = 0.0
        try:
            self.page.pop_dialog()
        except Exception:
            pass

    def show(self):
        self.page.show_dialog(self.dialog)

    # v1.8 — no page.update()
    def _snack(self, msg):
        try:
            self.page.show_dialog(ft.SnackBar(content=ft.Text(msg)))
        except Exception as ex:
            print(f"[PAY-DIALOG] snack failed: {ex}")


# =================================================================================
# SECTION 12 + 13 END (FLET 1.0.0 VERSION) — v1.8
# =================================================================================
