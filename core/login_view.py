# =================================================================================
# SECTION 2 (FLET 1.0.0 VERSION) — LOGIN VIEW
# =================================================================================
# v2.0 — 2026-10-14
#   • FIX: added typing guard (_typing_until) + on_change handlers on all
#     three text fields (username, password, captcha answer)
#   • FIX: _set_status() uses leaf-only update on status_label
#   • FIX: _refresh_captcha() uses leaf-only update on captcha_question_label
#   • FIX: _safe_update() skips while user is typing (3s guard)
#   • Preserved from v1.9:
#     • page.session.store session helpers (Flet 1.0.3)
#     • Captcha workflow, validation, hashing
#     • Back-to-Home navigation
# =================================================================================

import asyncio
import base64
import hashlib
import hmac
import secrets
import json
import time
import traceback
import uuid
from datetime import datetime

import flet as ft

from core.helpers import responsive_dialog_size

try:
    from core.captcha import (
        generate_math_captcha,
        verify_math_captcha,
        invalidate_captcha,
    )
except ImportError:
    print("[LOGIN] captcha.py missing — CAPTCHA unavailable; login disabled")

    def generate_math_captcha(sid):
        return {"question": "0 + 0", "session_id": sid, "expires_in": 300}

    def verify_math_captcha(sid, ans):
        return False, "captcha_unavailable"

    def invalidate_captcha(sid):
        return None


_SESSION_KEY = "alhudha_admin_session"
_SESSION_TTL = 8 * 3600
TYPING_GUARD_SECONDS = 3.0


# =================================================================================
# 2.1 — Password hash helper
# =================================================================================
def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    rounds = 240_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return "pbkdf2_sha256$%d$%s$%s" % (
        rounds, base64.urlsafe_b64encode(salt).decode(),
        base64.urlsafe_b64encode(digest).decode())


def _verify_password(password: str, stored: str) -> bool:
    stored = str(stored or "").strip()
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, rounds, salt_b64, digest_b64 = stored.split("$", 3)
            salt = base64.urlsafe_b64decode(salt_b64.encode())
            expected = base64.urlsafe_b64decode(digest_b64.encode())
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    return hmac.compare_digest(hashlib.sha256(password.encode("utf-8")).hexdigest(), stored)


# =================================================================================
# 2.2 — Safe string helper
# =================================================================================
def _safe_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v != v:
        return ""
    try:
        s = str(v).strip()
    except Exception:
        return ""
    if s.lower() in ("nan", "none", "nat", "null"):
        return ""
    return s


# =================================================================================
# 2.3 — Session helpers (v1.9 preserved)
# =================================================================================
def save_session_to_storage(page, user: dict):
    """Save user session to Flet's per-session store (Flet 1.0.3)."""
    try:
        uid = _safe_str(user.get("id", ""))
        if not uid:
            return
        page.session.store.set("admin_user_id", uid)
        page.session.store.set("admin_username",
                               _safe_str(user.get("username", "")))
        page.session.store.set("admin_role",
                               _safe_str(user.get("role", "")))
        print(f"[LOGIN] Session saved to page.session.store: {uid}")
    except Exception as ex:
        print(f"[LOGIN] page.session.store write failed: {ex}")
        try:
            storage = getattr(page, "client_storage", None)
            if storage is not None:
                payload = {
                    "user_id": _safe_str(user.get("id", "")),
                    "username": _safe_str(user.get("username", "")),
                    "role": _safe_str(user.get("role", "")),
                    "expires_at": time.time() + _SESSION_TTL,
                }
                storage.set(_SESSION_KEY, json.dumps(payload))
                print("[LOGIN] Session saved via client_storage fallback")
        except Exception as e2:
            print(f"[LOGIN] client_storage fallback failed: {e2}")


def load_session_from_storage(page):
    """Load saved session from Flet's per-session store."""
    try:
        if page.session.store.contains_key("admin_user_id"):
            uid = page.session.store.get("admin_user_id")
            if uid:
                return {
                    "user_id": uid,
                    "username": page.session.store.get("admin_username", ""),
                    "role": page.session.store.get("admin_role", ""),
                }
    except Exception as ex:
        print(f"[LOGIN] page.session.store read failed: {ex}")

    try:
        storage = getattr(page, "client_storage", None)
        if storage is None:
            return None
        raw = storage.get(_SESSION_KEY)
        if not raw:
            return None
        data = json.loads(raw)
        if time.time() > data.get("expires_at", 0):
            try:
                storage.remove(_SESSION_KEY)
            except Exception:
                pass
            return None
        return data
    except Exception as ex:
        print(f"[LOGIN] client_storage read failed: {ex}")
        return None


def clear_session_from_storage(page):
    """Clear saved session."""
    try:
        for k in ("admin_user_id", "admin_username", "admin_role"):
            try:
                page.session.store.remove(k)
            except Exception:
                pass
        print("[LOGIN] Session cleared (page.session.store)")
    except Exception as ex:
        print(f"[LOGIN] clear failed: {ex}")
    try:
        storage = getattr(page, "client_storage", None)
        if storage is not None:
            storage.remove(_SESSION_KEY)
    except Exception:
        pass


# =================================================================================
# 2.4 — CLASS: LoginView  (v2.0 — typing guard)
# =================================================================================
class LoginView:

    def __init__(self, page: ft.Page, db, on_login_success=None,
                 on_cancel=None):
        self.page = page
        self.db = db
        self.on_login_success = on_login_success
        self.on_cancel = on_cancel

        self.username_field = None
        self.password_field = None
        self.status_label = None
        self.login_btn = None
        self.root = None

        self.captcha_session_id = str(uuid.uuid4())
        self.captcha_question_label = None
        self.captcha_answer_field = None

        # v2.0 — typing guard
        self._typing_until = 0.0
        self._login_attempts = []

        page_width = getattr(self.page, "width", None) or 0
        platform = str(getattr(self.page, "platform", "")).lower()
        mobile_platform = any(
            token in platform for token in ("android", "ios", "mobile"))
        # Flet web can report width=0 while the first frame is being built.
        # Treat an unknown width as mobile-safe instead of selecting a fixed
        # desktop layout that can hide controls behind the iOS/Android keyboard.
        self.is_narrow = mobile_platform or (not page_width) or page_width < 700
        print(
            f"[LOGIN][VIEWPORT] web={getattr(self.page, 'web', None)!r} "
            f"platform={platform or 'unknown'} width={page_width!r} "
            f"height={getattr(self.page, 'height', None)!r} "
            f"narrow={self.is_narrow}")

        self._build()

    # -----------------------------------------------------------------------------
    # 2.4.1 — _field  (v2.0 — TextField with on_change + value sync)
    # -----------------------------------------------------------------------------
    def _field(self, **kwargs):
        """
        Build a TextField with on_change handler that:
          1. Extends the typing guard (blocks _safe_update for 3s)
          2. Explicitly syncs the value from the event → server
        """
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

    def _build(self):
        company_name = "Alhudha Haj Travel System"
        try:
            if (hasattr(self.db, "company_settings")
                    and not self.db.company_settings.empty):
                raw = self.db.company_settings.iloc[0].get(
                    "company_name", "")
                if raw:
                    company_name = str(raw)
        except Exception:
            pass

        back_bar = ft.Container(
            content=ft.Row([
                ft.TextButton(
                    content=ft.Row([
                        ft.Icon(ft.Icons.ARROW_BACK, size=16,
                                color="#1e3c72"),
                        ft.Text("Back to Home", size=12,
                                color="#1e3c72",
                                weight=ft.FontWeight.BOLD),
                    ], spacing=4, tight=True),
                    on_click=self._go_home,
                    style=ft.ButtonStyle(
                        shape=ft.RoundedRectangleBorder(radius=8),
                        padding=ft.Padding.symmetric(
                            horizontal=10, vertical=6)),
                ),
            ], alignment=ft.MainAxisAlignment.START),
            padding=ft.Padding.symmetric(horizontal=8, vertical=4),
        )

        logo = ft.Image(
            src="/static/logo.png",
            width=100, height=100,
            fit=ft.BoxFit.CONTAIN,
            error_content=ft.Text("🏆", size=56),
        )

        title = ft.Text(
            company_name,
            size=22,
            weight=ft.FontWeight.BOLD,
            color="#1e3c72",
            text_align=ft.TextAlign.CENTER,
        )
        subtitle = ft.Text(
            "Pilgrimage Management System",
            size=12,
            color=ft.Colors.GREY_600,
            text_align=ft.TextAlign.CENTER,
        )

        # v2.0 — username field with on_change handler
        self.username_field = self._field(
            label="Username",
            hint_text="Enter username",
            prefix_icon=ft.Icons.PERSON_OUTLINE,
            # Do not open the software keyboard automatically on mobile Safari
            # or Chrome.  Autofocus scrolls the Flet canvas and can hide the
            # submit control from both sighted users and screen readers.
            # Never autofocus a login field in web mode. Safari and Chrome may
            # open the software keyboard before the submit button is visible.
            autofocus=False,
            text_size=16 if self.is_narrow else 13,
            height=56,
            expand=True,
            on_submit=lambda e: self._do_login(None),
        )

        # v2.0 — password field with on_change handler
        self.password_field = self._field(
            label="Password",
            hint_text="Enter password",
            prefix_icon=ft.Icons.LOCK_OUTLINE,
            password=True,
            can_reveal_password=True,
            text_size=16 if self.is_narrow else 13,
            height=56,
            expand=True,
            on_submit=lambda e: self._do_login(None),
        )

        self.captcha_question_label = ft.Text(
            "Loading…",
            size=18,
            weight=ft.FontWeight.BOLD,
            color="#1e3c72",
            text_align=ft.TextAlign.CENTER,
        )

        captcha_refresh_btn = ft.IconButton(
            icon=ft.Icons.REFRESH,
            icon_color="#1e3c72",
            icon_size=20,
            tooltip="New question",
            on_click=lambda e: self._refresh_captcha(),
        )

        captcha_header = ft.Container(
            content=ft.Row([
                ft.Container(
                    content=ft.Row([
                        ft.Text("🔐", size=16),
                        ft.Text("Security Check", size=10,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.GREY_700),
                    ], spacing=4),
                    expand=True,
                ),
                captcha_refresh_btn,
            ], spacing=4),
            padding=ft.Padding.symmetric(horizontal=12, vertical=6),
            bgcolor="#f8fafc",
            border=ft.Border.all(1, "#e2e8f0"),
            border_radius=8,
        )

        captcha_row = ft.Row([
            ft.Container(
                content=ft.Text("❓", size=20),
                width=36, height=40,
                alignment=ft.Alignment.CENTER,
            ),
            ft.Container(
                content=self.captcha_question_label,
                expand=True,
                alignment=ft.Alignment.CENTER_LEFT,
            ),
        ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER)

        # v2.0 — captcha answer field with on_change handler
        self.captcha_answer_field = self._field(
            label="Answer",
            hint_text="Enter the answer",
            prefix_icon=ft.Icons.CALCULATE,
            keyboard_type=ft.KeyboardType.NUMBER,
            text_size=16 if self.is_narrow else 13,
            height=56,
            expand=True,
            on_submit=lambda e: self._do_login(None),
        )

        captcha_block = ft.Column([
            captcha_header,
            ft.Container(height=4),
            captcha_row,
            ft.Container(height=4),
            self.captcha_answer_field,
        ], spacing=0, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
           tight=True)

        self.status_label = ft.Text(
            "", size=11, color=ft.Colors.RED_500,
            text_align=ft.TextAlign.CENTER)

        login_button = ft.Button(
            content="Login",
            icon=ft.Icons.LOGIN,
            icon_color=ft.Colors.WHITE,
            color=ft.Colors.WHITE,
            on_click=self._do_login,
            height=48,
            min_height=48,
            bgcolor="#1e3c72",
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=10)),
            expand=True,
            tooltip="Submit admin login",
        )
        # Text-labelled Flet buttons already expose proper web semantics.
        # Avoid an extra Semantics wrapper, which has inconsistent layout
        # behavior across Flet 1.x web builds.
        self.login_btn = login_button

        home_button = ft.Button(
            content="Home",
            icon=ft.Icons.HOME,
            icon_color=ft.Colors.WHITE,
            color=ft.Colors.WHITE,
            on_click=self._go_home,
            height=48,
            min_height=48,
            bgcolor="#7f8c8d",
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=10)),
            expand=True,
            tooltip="Return to home page",
        )
        home_btn = home_button

        action_controls = [self.login_btn, home_btn]
        if self.is_narrow:
            action_area = ft.Column(action_controls, spacing=10,
                                    tight=True, expand=True)
        else:
            action_area = ft.Row(action_controls, spacing=10)

        page_width = getattr(self.page, "width", None) or 0
        if self.is_narrow:
            card_width = max(260, int(page_width) - 24) if page_width else 280
            card_padding = ft.Padding.symmetric(horizontal=12, vertical=20)
        else:
            card_width, _ = responsive_dialog_size(self.page, 420, 520)
            card_padding = ft.Padding.symmetric(horizontal=32, vertical=32)
        card = ft.Container(
            content=ft.Column([
                ft.Container(content=logo, width=100, height=100,
                             alignment=ft.Alignment.CENTER),
                ft.Container(height=8),
                title,
                subtitle,
                ft.Container(height=16),
                self.username_field,
                ft.Container(height=8),
                self.password_field,
                ft.Container(height=12),
                captcha_block,
                ft.Container(height=8),
                self.status_label,
                ft.Container(height=8),
                action_area,
                ft.Container(height=8),
                ft.Text(f"© {datetime.now().year} Alhudha Travel · v3.0",
                        size=10, color=ft.Colors.GREY_500,
                        text_align=ft.TextAlign.CENTER),
            ], spacing=6,
               horizontal_alignment=ft.CrossAxisAlignment.CENTER,
               tight=True),
            width=card_width,
            padding=card_padding,
            bgcolor=ft.Colors.WHITE,
            border_radius=18,
            border=ft.Border.all(1, "#e2e8f0"),
            shadow=ft.BoxShadow(
                blur_radius=24, spread_radius=2,
                color=ft.Colors.with_opacity(0.12, "#000000"),
                offset=ft.Offset(0, 8)),
        )

        self.root = ft.Container(
            content=ft.Column(
                controls=[
                    back_bar,
                    ft.Container(
                        content=ft.Column(
                            controls=[card],
                            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                            alignment=ft.MainAxisAlignment.CENTER,
                        ),
                        alignment=ft.Alignment.CENTER,
                        padding=ft.Padding.symmetric(vertical=20),
                    ),
                ],
                spacing=0,
                expand=True,
                scroll=ft.ScrollMode.AUTO,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            expand=True,
            bgcolor="#f0f2f5",
        )

        self._refresh_captcha()

    def build(self):
        return self.root

    def _go_home(self, e=None):
        print("[LOGIN] Back to Home clicked")

        try:
            if self.on_cancel:
                self.on_cancel()
                return
        except Exception as ex:
            print(f"[LOGIN] on_cancel failed: {ex}")

        async def _do():
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/",
                                        web_only_window_name="_self")
                if asyncio.iscoroutine(r):
                    await r
                print("[LOGIN] OK web_only_window_name=_self")
                return
            except TypeError as te:
                print(f"[LOGIN] 1.0 param rejected: {te}")
            except Exception as e:
                print(f"[LOGIN] 1.0 param raised: {e}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/", web_window_name="_self")
                if asyncio.iscoroutine(r):
                    await r
                print("[LOGIN] OK web_window_name=_self")
                return
            except Exception as e:
                print(f"[LOGIN] legacy param failed: {e}")

            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/")
                if asyncio.iscoroutine(r):
                    await r
                print("[LOGIN] OK bare — new tab")
                return
            except Exception as e:
                print(f"[LOGIN] bare failed: {e}")

        try:
            self.page.run_task(_do)
        except Exception as ex:
            print(f"[LOGIN] run_task failed: {ex}")

    # -----------------------------------------------------------------------------
    # _refresh_captcha  (v2.0 — leaf-only updates)
    # -----------------------------------------------------------------------------
    def _refresh_captcha(self, e=None):
        try:
            challenge = generate_math_captcha(self.captcha_session_id)
            question = challenge.get("question", "? + ?")
            if self.captcha_question_label:
                self.captcha_question_label.value = f"{question} = ?"
                # v2.0 — leaf-only update
                try:
                    self.captcha_question_label.update()
                except Exception:
                    pass
            if self.captcha_answer_field:
                self.captcha_answer_field.value = ""
                try:
                    self.captcha_answer_field.update()
                except Exception:
                    pass
        except Exception as ex:
            print(f"[LOGIN] captcha refresh failed: {ex}")

    def _verify_captcha(self) -> bool:
        try:
            user_answer = ""
            if self.captcha_answer_field:
                user_answer = _safe_str(self.captcha_answer_field.value)

            ok, reason = verify_math_captcha(
                self.captcha_session_id, user_answer)

            if ok:
                return True

            messages = {
                "empty": "⚠️ Please answer the security question.",
                "wrong": "❌ Wrong answer to the security question.",
                "expired": "⏱️ Security question expired. Try again.",
                "too_many_tries": "⛔ Too many wrong answers. Please reload.",
                "no_session": "⛔ Session error. Please reload.",
                "captcha_unavailable": "⛔ Security check unavailable. Contact administrator.",
            }
            self._set_status(
                messages.get(reason, "❌ Security check failed."))
            self._refresh_captcha()
            return False
        except Exception as ex:
            print(f"[LOGIN] captcha verify error: {ex}")
            self._set_status("❌ Security check error.")
            return False

    # -----------------------------------------------------------------------------
    # _set_status  (v2.0 — leaf-only update)
    # -----------------------------------------------------------------------------
    def _set_status(self, message, color=ft.Colors.RED_500):
        try:
            if self.status_label is not None:
                self.status_label.value = message or ""
                self.status_label.color = color
                # v2.0 — leaf-only update
                try:
                    self.status_label.update()
                except Exception:
                    pass
        except Exception:
            pass

    def _do_login(self, e):
        now = time.time()
        self._login_attempts = [t for t in self._login_attempts if now - t < 300]
        if len(self._login_attempts) >= 5:
            self._set_status("⛔ Too many login attempts. Please wait 5 minutes.")
            return
        self._login_attempts.append(now)
        username = _safe_str(self.username_field.value)
        password = _safe_str(self.password_field.value)

        if not username:
            self._set_status("⚠️ Username is required.")
            return
        if not password:
            self._set_status("⚠️ Password is required.")
            return

        if not self._verify_captcha():
            return

        self._set_status("Verifying…", color=ft.Colors.BLUE_600)

        try:
            users = self.db.get_users()
        except Exception as ex:
            print(f"[LOGIN] get_users failed: {ex}")
            self._set_status(f"❌ Could not read users: {ex}")
            self._refresh_captcha()
            return

        if not users:
            self._set_status(
                "❌ No users found. Contact your administrator.")
            self._refresh_captcha()
            return

        match = None
        for u in users:
            if _safe_str(u.get("username")).lower() == username.lower():
                match = u
                break

        if match is None:
            self._set_status("❌ Invalid username or password.")
            self._refresh_captcha()
            return

        stored_hash = _safe_str(match.get("password_hash", ""))
        if not stored_hash:
            self._set_status("❌ Account has no password set.")
            self._refresh_captcha()
            return

        if not _verify_password(password, stored_hash):
            self._set_status("❌ Invalid username or password.")
            self._refresh_captcha()
            return

        self._login_attempts.clear()
        print(f"[LOGIN] Success: {username} "
              f"(role={match.get('role', '?')})")

        try:
            invalidate_captcha(self.captcha_session_id)
        except Exception:
            pass

        user = dict(match)
        user.pop("password_hash", None)

        save_session_to_storage(self.page, user)

        try:
            if hasattr(self.db, "update_user"):
                try:
                    self.db.update_user(
                        user["id"],
                        last_login=datetime.now().isoformat())
                except TypeError:
                    self.db.update_user(user["id"], {
                        "last_login": datetime.now().isoformat()})
        except Exception as ex:
            print(f"[LOGIN] last_login update failed: {ex}")

        try:
            self.db.log_activity(user["id"], "login", "User logged in")
        except Exception as ex:
            print(f"[LOGIN] log_activity failed: {ex}")

        try:
            if self.on_login_success:
                self.on_login_success(user)
        except Exception as ex:
            traceback.print_exc()
            self._set_status(f"❌ Login handler failed: {ex}")

    # -----------------------------------------------------------------------------
    # _safe_update  (v2.0 — skips while typing)
    # -----------------------------------------------------------------------------
    def _safe_update(self):
        """
        v2.0 — Skip if user typed within the last 3 seconds.
        Only used as a fallback when a leaf update isn't possible.
        """
        if time.time() < self._typing_until:
            return
        try:
            self.page.update()
        except Exception:
            pass
