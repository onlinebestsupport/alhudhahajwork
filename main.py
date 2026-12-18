# =================================================================================
# main.py — ALHUDHA HAJ TRAVEL SYSTEM — MAIN APPLICATION ENTRY POINT
# =================================================================================
# v2.32 — Folder upload can now target a specific traveler
# =================================================================================

import flet as ft
import flet.fastapi as flet_fastapi
import hmac
from fastapi import (FastAPI, HTTPException, Request, File,
                     UploadFile, Form, Depends)
from fastapi.responses import (FileResponse, RedirectResponse,
                               Response, JSONResponse, HTMLResponse)
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn
import os
import sys
import signal
import logging
import shutil
import asyncio
import math
import traceback
import mimetypes
import secrets
from decimal import Decimal
from datetime import datetime
from pathlib import Path
from typing import List
from core.helpers import (get_app_base_path, cleanup_old_downloads,
                          cleanup_generated_staging)
from core.database import HajDatabase
from core.login_view import LoginView
from core.main_window import MainWindowView
from core.runtime_logging import log_event, APP_BUILD_ID
from core.passport_reader import cleanup_passport_folder

# ---- Security module ----
try:
    from core.security import (
        generate_token,
        login_limiter, upload_limiter, api_limiter, client_ip,
        require_admin,
        SecurityHeadersMiddleware,
        sanitize_csv_cell, sanitize_row,
        validate_upload_content, validate_document_content,
        validate_length, safe_filename,
    )
    _SECURITY_AVAILABLE = True
except Exception as _sec_err:
    print(f"[BOOT][SECURITY] core.security import failed: {_sec_err}",
          flush=True)
    print("[BOOT][SECURITY] Security module unavailable — protected endpoints disabled", flush=True)
    _SECURITY_AVAILABLE = False

    async def require_admin(request: Request):
        raise HTTPException(status_code=503, detail="Security service unavailable")

    class SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    def client_ip(request):
        return request.client.host if request.client else "unknown"

    def validate_length(v, name, min_len=0, max_len=1000):
        raise HTTPException(status_code=503, detail="Security service unavailable")

    def safe_filename(name, max_len=200):
        return os.path.basename(str(name or "upload.bin"))[:max_len]

    def validate_upload_content(data, allowed):
        return False
    def validate_document_content(data, extension,
                                 max_bytes=25 * 1024 * 1024):
        return False

    def generate_token(n=32):
        return secrets.token_hex(n)

    def sanitize_csv_cell(v):
        return str(v or "")

    def sanitize_row(row):
        return dict(row)

    class _NoOpLimiter:
        def check(self, key): return True
        def reset(self, key): pass

    login_limiter = _NoOpLimiter()
    upload_limiter = _NoOpLimiter()
    api_limiter = _NoOpLimiter()

# =================================================================================
# 21.1.1 — Platform detection
# =================================================================================
APP_PORT = int(os.getenv("PORT", 8000))
APP_HOST = "0.0.0.0"

SESSION_KEY = "alhudha_session_user_id"
TRAVELER_COOKIE = "alhudha_traveler_token"


def _detect_platform() -> str:
    env = os.environ
    if env.get("RAILWAY_ENVIRONMENT") or env.get("RAILWAY_PROJECT_ID"):
        return "Railway"
    if env.get("RENDER") or env.get("RENDER_SERVICE_ID"):
        return "Render"
    if env.get("FLY_APP_NAME"):
        return "Fly.io"
    if env.get("DYNO"):
        return "Heroku"
    if env.get("PORT"):
        return "PaaS (PORT env)"
    return "Local / Desktop"


PLATFORM = _detect_platform()
log_event("BOOT", "APPLICATION_SOURCE", platform=PLATFORM,
          build=APP_BUILD_ID, entrypoint=__file__)
log_event("BOOT", "OCR_DEPENDENCY_CHECK",
          tesseract_path=shutil.which("tesseract"),
          pdfinfo_path=shutil.which("pdfinfo"))


def _is_https_request(request: Request) -> bool:
    try:
        if request.url.scheme == "https":
            return True
        if os.getenv("TRUST_PROXY_HEADERS", "").lower() not in {"1", "true", "yes"}:
            return False
        xfp = request.headers.get("x-forwarded-proto", "").lower()
        return xfp.split(",")[0].strip() == "https"
    except Exception:
        return False


# =================================================================================
# 21.1.2 — Boot logger
# =================================================================================
def _boot_log(msg: str):
    print(f"[BOOT] {msg}", flush=True)


# =================================================================================
# 21.1.4 — JSON SANITIZER
# =================================================================================
def _json_safe(obj):
    if obj is None:
        return None
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, (int, bool)):
        return obj
    if isinstance(obj, str):
        if obj.lower() in ("nan", "inf", "-inf", "infinity", "-infinity"):
            return None
        return obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(x) for x in obj]
    try:
        import pandas as pd
        if isinstance(obj, pd.DataFrame):
            return _json_safe(obj.to_dict(orient="records"))
        if isinstance(obj, pd.Series):
            return _json_safe(obj.to_dict())
    except Exception:
        pass
    try:
        s = str(obj)
        if s.lower() in ("nan", "inf", "-inf", "infinity", "-infinity"):
            return None
        return s
    except Exception:
        return None

# =================================================================================
# 21.1.5 — PAGE.UPDATE() MONKEY PATCH  (DISABLED)
# =================================================================================
_PATCH_INSTALLED = False
_boot_log("Page.update() patch DISABLED (Flet 1.0.4 native)")


# =================================================================================
# 21.2 — APPLICATION STATE & BOOT HELPERS
# =================================================================================
class AppState:
    db = None
    db_ready = False
    db_error = ""
    static_dir = ""
    logo_path = ""
    flet_assets_dir = ""
    gallery_root = ""


def _seed_volume_if_empty(base_path: str):
    try:
        data_dir = os.path.join(base_path, "data")
        seed_dir = os.path.join(base_path, "seed_data")
        os.makedirs(data_dir, exist_ok=True)
        if not os.path.isdir(seed_dir):
            print(f"[SEED] No seed_data folder at {seed_dir}", flush=True)
            return
        seeded = []
        for fname in os.listdir(seed_dir):
            if not fname.endswith(".csv"):
                continue
            dest = os.path.join(data_dir, fname)
            if os.path.exists(dest):
                continue
            shutil.copy2(os.path.join(seed_dir, fname), dest)
            seeded.append(fname)
        if seeded:
            print(f"[SEED] Copied {len(seeded)} file(s) to {data_dir}: "
                  f"{seeded}", flush=True)
        else:
            print("[SEED] Volume already populated — no seeding needed",
                  flush=True)
    except Exception as e:
        print(f"[SEED] Failed: {e}", flush=True)


def _init_db():
    import time
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            AppState.db = HajDatabase()
            _boot_log(f"Database loaded successfully (attempt {attempt})")
            AppState.db_ready = True
            return
        except FileNotFoundError as ex:
            AppState.db_error = f"Data files not found: {ex}"
            _boot_log(f"DB init {attempt}/{max_retries} — FileNotFoundError: {ex}")
        except PermissionError as ex:
            AppState.db_error = f"Permission denied: {ex}"
            _boot_log(f"DB init {attempt}/{max_retries} — PermissionError: {ex}")
        except Exception as ex:
            AppState.db_error = str(ex)
            _boot_log(f"DB init {attempt}/{max_retries} — unexpected: {ex}")
            traceback.print_exc()
        if attempt < max_retries:
            backoff = 2 ** (attempt - 1)
            _boot_log(f"Retrying DB init in {backoff}s…")
            time.sleep(backoff)
    _boot_log(f"Database init failed after {max_retries} attempts")


def _install_signal_handlers():
    def _handler(signum, frame):
        _boot_log(f"Received signal {signum} — flushing DB…")
        try:
            if AppState.db is not None:
                flush = (getattr(AppState.db, "flush", None)
                         or getattr(AppState.db, "_save_all", None))
                if callable(flush):
                    flush()
        except Exception as e:
            _boot_log(f"DB flush on shutdown failed: {e}")
        sys.exit(0)
    try:
        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)
    except Exception as e:
        _boot_log(f"Could not install signal handlers: {e}")

# =================================================================================
# 21.2.5 — ADMIN SESSION HELPERS
# =================================================================================
def _find_user_by_id(db, user_id):
    try:
        from core.traveler_portal import _to_list
        for u in _to_list(db.get_users()):
            if str(u.get("id", "")).strip() == str(user_id or "").strip():
                return dict(u)
    except Exception as e:
        print(f"[SESSION] find_user_by_id failed: {e}")
    return None


async def _save_session(page, user, max_retries=3):
    if not user:
        return
    uid = user.get("id")
    if not uid:
        return
    connection_store_saved = False
    try:
        page.session.store.set("admin_user_id", str(uid))
        page.session.store.set("admin_username",
                               str(user.get("username", "")))
        page.session.store.set("admin_role",
                               str(user.get("role", "")))
        print(f"[SESSION] Saved to page.session.store: {uid}")
        connection_store_saved = True
    except Exception as ex:
        print(f"[SESSION] page.session.store write failed: {ex}")
    # Also persist outside the current WebSocket. page.session.store is lost
    # when Railway restarts the container or the mobile browser reconnects.
    storage = getattr(page, "client_storage", None)
    if storage is not None:
        for attempt in range(max_retries):
            try:
                result = storage.set(SESSION_KEY, str(uid))
                if asyncio.iscoroutine(result):
                    await result
                print(f"[SESSION] Saved via client_storage: {uid}")
                return
            except Exception as e:
                print(f"[SESSION] client_storage attempt {attempt + 1}: {e}")
                await asyncio.sleep(0.3)
    if not connection_store_saved:
        print("[SESSION] WARNING: no session store was available")


async def _load_session(page, max_retries=4):
    try:
        if page.session.store.contains_key("admin_user_id"):
            uid = page.session.store.get("admin_user_id")
            if uid:
                user = _find_user_by_id(AppState.db, uid)
                if user:
                    print(f"[SESSION] Restored from page.session.store: {uid}")
                    return user
                else:
                    print(f"[SESSION] uid={uid} not found in database; trying client storage")
    except Exception as ex:
        print(f"[SESSION] page.session.store read failed: {ex}")
    for attempt in range(max_retries):
        try:
            storage = getattr(page, "client_storage", None)
            if storage is None:
                return None
            result = storage.get(SESSION_KEY)
            if asyncio.iscoroutine(result):
                uid = await result
            else:
                uid = result
            if uid:
                user = _find_user_by_id(AppState.db, uid)
                if user:
                    print(f"[SESSION] Restored via client_storage: {uid}")
                    return user
            return None
        except Exception as e:
            print(f"[SESSION] client_storage load {attempt + 1}: {e}")
            await asyncio.sleep(0.3)
    return None


async def _clear_session(page):
    try:
        page.session.store.remove("admin_user_id")
    except Exception:
        pass
    try:
        page.session.store.remove("admin_username")
    except Exception:
        pass
    try:
        page.session.store.remove("admin_role")
    except Exception:
        pass
    try:
        storage = getattr(page, "client_storage", None)
        if storage is not None:
            result = storage.remove(SESSION_KEY)
            if asyncio.iscoroutine(result):
                await result
    except Exception:
        pass
    print("[SESSION] Cleared")


# =================================================================================
# 21.2.6 — /app/documents SYMLINK GUARD
# =================================================================================
def _ensure_documents_symlink():
    """Deprecated compatibility hook; never writes to a hardcoded /app path."""
    _boot_log("Document symlink migration skipped; using database data_dir")


# =================================================================================
# 21.3 — FLET ADMIN APP ENTRY POINT
# =================================================================================
def flet_main(page: ft.Page):
    page.title = "Alhudha Haj Travel — Admin"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.padding = 0

    try:
        page.window.width = 400
        page.window.height = 800
        page.window.resizable = True
    except Exception:
        try:
            page.window_width = 400
            page.window_height = 800
        except Exception:
            pass

    try:
        page.html_style = """
            html, body {
                margin: 0; padding: 0;
                width: 100%; height: 100%;
                overflow-x: hidden;
                -webkit-text-size-adjust: 100%;
                touch-action: manipulation;
                font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            }
            * { -webkit-tap-highlight-color: transparent; box-sizing: border-box; }
            input, textarea, select {
                font-size: 16px !important;
                -webkit-text-size-adjust: 100%;
            }
            button, a, input, textarea, select {
                touch-action: manipulation;
            }
            flt-dialog, .flt-dialog { max-width: 100vw !important; }
            flt-view, .flt-view { overflow-x: hidden !important; }
        """
    except Exception:
        pass

    if not AppState.db_ready:
        page.controls.clear()
        page.add(ft.Container(
            content=ft.Column([
                ft.Icon(icon=ft.Icons.STORAGE, size=64,
                        color=ft.Colors.RED_400),
                ft.Text("Database unavailable", size=22,
                        weight=ft.FontWeight.BOLD,
                        color=ft.Colors.RED_700),
                ft.Text(f"Details: {AppState.db_error}",
                        size=11, color=ft.Colors.GREY_500,
                        selectable=True, text_align=ft.TextAlign.CENTER),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER,
               spacing=12),
            padding=60, alignment=ft.Alignment.CENTER,
            expand=True, bgcolor="#fef2f2", border_radius=12,
            border=ft.Border.all(1, "#fecaca")))
        page.update()
        return

    state = {"user": None}

    def _go_home_page():
        print("[NAV] Back to Home clicked -> scheduling navigation")

        async def _do():
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/",
                                        web_only_window_name="_self")
                if asyncio.iscoroutine(r):
                    await r
                print("[NAV] OK web_only_window_name=_self")
                return
            except TypeError as te:
                print(f"[NAV] 1.0 param rejected: {te}")
            except Exception as e:
                print(f"[NAV] 1.0 param raised: {e}")
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/", web_window_name="_self")
                if asyncio.iscoroutine(r):
                    await r
                print("[NAV] OK web_window_name=_self")
                return
            except Exception as e:
                print(f"[NAV] legacy param failed: {e}")
            try:
                launcher = ft.UrlLauncher()
                r = launcher.launch_url("/")
                if asyncio.iscoroutine(r):
                    await r
                print("[NAV] OK bare — new tab")
                return
            except Exception as e:
                print(f"[NAV] bare failed: {e}")

        try:
            page.run_task(_do)
        except Exception as e:
            print(f"[NAV] run_task failed: {e}")

    def show_login():
        page.controls.clear()
        login = LoginView(
            page=page, db=AppState.db,
            on_login_success=on_login_success,
            on_cancel=_go_home_page)
        wrapper = ft.Column(
            controls=[login.build()],
            scroll=ft.ScrollMode.AUTO,
            expand=True,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER)
        page.add(wrapper)
        try:
            page.update()
        except Exception as ex:
            _boot_log(f"show_login update failed: {ex}")

    def on_login_success(user):
        state["user"] = user
        try:
            page.run_task(_save_session, page, user)
        except Exception as ex:
            print(f"[LOGIN] save_session run_task failed: {ex}")
        show_main_window(user)

    def on_logout():
        user = state.get("user")
        if user:
            try:
                AppState.db.log_activity(
                    user['id'], "logout", "User logged out")
            except Exception:
                pass
        state["user"] = None
        try:
            page.run_task(_clear_session, page)
        except Exception:
            pass
        show_login()

    def show_main_window(user):
        page.controls.clear()
        try:
            AppState.db.log_activity(
                user['id'], "login", "User logged in")
        except Exception:
            pass
        mw = MainWindowView(
            page, AppState.db, user, on_logout=on_logout)
        page.add(mw.build())
        try:
            page.update()
        except Exception as ex:
            _boot_log(f"show_main_window update failed: {ex}")

    async def _bootstrap():
        print("[SESSION] Bootstrap starting...")
        try:
            restored = await _load_session(page)
        except Exception as ex:
            print(f"[SESSION] bootstrap load error: {ex}")
            traceback.print_exc()
            restored = None
        if restored:
            print(f"[SESSION] Showing main window for "
                  f"'{restored.get('username')}'")
            state["user"] = restored
            show_main_window(restored)
        else:
            print("[SESSION] No session — showing login")
            show_login()

    try:
        page.run_task(_bootstrap)
    except Exception as ex:
        print(f"[SESSION] run_task bootstrap failed: {ex}")
        show_login()


# =================================================================================
# 21.4 — FAVICON MIDDLEWARE
# =================================================================================
class FaviconOverrideMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, logo_path: str):
        super().__init__(app)
        self.logo_path = logo_path

    async def dispatch(self, request: Request, call_next):
        path = request.url.path.lower().rstrip("/")
        favicon_paths = {
            "/favicon.ico", "/favicon.png",
            "/admin/favicon.ico", "/admin/favicon.png",
        }
        if path in favicon_paths and os.path.exists(self.logo_path):
            try:
                with open(self.logo_path, "rb") as f:
                    data = f.read()
                return Response(
                    content=data, media_type="image/png",
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache", "Expires": "0",
                    })
            except Exception as e:
                _boot_log(f"Favicon middleware error: {e}")
        return await call_next(request)


# =================================================================================
# 21.5 — FASTAPI APP ASSEMBLY
# =================================================================================
def _documents_root() -> Path:
    if AppState.db is not None:
        return Path(AppState.db.data_dir).resolve() / "documents"
    return (Path(get_app_base_path()).resolve() / "data" / "documents").resolve()


def _safe_document_path(value: str) -> Path:
    root = _documents_root().resolve()
    raw = Path(str(value or ""))
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=403, detail="Unauthorized document path")
    return candidate


def _build_app() -> FastAPI:
    base_path = get_app_base_path()
    static_dir = os.path.join(base_path, "static")
    downloads_dir = os.path.join(static_dir, "downloads")
    index_html = os.path.join(static_dir, "index.html")
    traveler_html = os.path.join(static_dir, "traveler.html")
    logo_path = os.path.join(static_dir, "logo.png")
    flet_assets_dir = os.path.join(base_path, "flet_assets")

    os.makedirs(downloads_dir, exist_ok=True)
    # Clean only generated export copies; business data under data/ is never
    # touched by these functions.
    cleanup_old_downloads(max_age_days=7, downloads_dir=downloads_dir)
    cleanup_generated_staging(max_age_days=1, base_path=base_path)
    os.makedirs(os.path.join(flet_assets_dir, "icons"), exist_ok=True)

    data_root = Path(AppState.db.data_dir if AppState.db is not None else (Path(base_path) / "data")).resolve()
    gallery_root = str(data_root / "gallery")
    os.makedirs(os.path.join(gallery_root, "photos"), exist_ok=True)
    os.makedirs(os.path.join(gallery_root, "videos"), exist_ok=True)
    AppState.gallery_root = gallery_root

    (data_root / "documents").mkdir(parents=True, exist_ok=True)

    try:
        if os.path.exists(logo_path):
            fav = os.path.join(flet_assets_dir, "favicon.png")
            anim = os.path.join(flet_assets_dir, "icons",
                                "loading-animation.png")
            if not os.path.exists(fav):
                shutil.copy2(logo_path, fav)
            if not os.path.exists(anim):
                shutil.copy2(logo_path, anim)
    except Exception as e:
        _boot_log(f"Flet assets seed failed: {e}")

    AppState.static_dir = static_dir
    AppState.logo_path = logo_path
    AppState.flet_assets_dir = flet_assets_dir

    _boot_log(f"Base path       : {base_path}")
    _boot_log(f"Static dir      : {static_dir}")
    _boot_log(f"Flet assets dir : {flet_assets_dir}")
    _boot_log(f"Gallery root    : {gallery_root}")

    _admin_key = os.getenv("ADMIN_API_KEY", "")
    if not _admin_key or len(_admin_key) < 32:
        _boot_log("WARNING: ADMIN_API_KEY not set (or too short). "
                  "Admin endpoints will return 503.")
    else:
        _boot_log(f"ADMIN_API_KEY configured ({len(_admin_key)} chars)")

    # -----------------------------------------------------------------------------
    # 21.5.2 — FastAPI creation + middleware
    # -----------------------------------------------------------------------------
    app = FastAPI(title="Alhudha Haj Travel System")
    app.add_middleware(FaviconOverrideMiddleware, logo_path=logo_path)
    app.add_middleware(SecurityHeadersMiddleware)
    _boot_log("Security headers middleware registered")

    # -----------------------------------------------------------------------------
    # 21.5.2b — SCANNER BLOCKER MIDDLEWARE
    # -----------------------------------------------------------------------------
    _SCANNER_EXACT_PATHS = {
        "/.env", "/.env.local", "/.env.production", "/.env.backup",
        "/.env.dev", "/.env.staging", "/env", "/environment",
        "/.git", "/.git/head", "/.git/config", "/.gitignore",
        "/.svn", "/.hg", "/.bzr",
        "/wp-login.php", "/wp-admin", "/wp-content", "/wp-includes",
        "/xmlrpc.php", "/wp-config.php", "/wp-cron.php",
        "/wp-json", "/wp-comments-post.php",
        "/phpmyadmin", "/pma", "/mysql", "/mysqladmin",
        "/admin.php", "/admin.html", "/admin.login.html",
        "/administrator", "/cpanel", "/webmail",
        "/config.php", "/config.json", "/config.xml", "/config.yml",
        "/configuration.php", "/settings.php", "/setup.php",
        "/backup.zip", "/backup.tar.gz", "/backup.sql",
        "/dump.sql", "/database.sql", "/db.sql", "/site.zip",
        "/.aws/credentials", "/.ssh/id_rsa", "/.ssh/authorized_keys",
        "/.DS_Store", "/thumbs.db", "/desktop.ini",
        "/.htaccess", "/.htpasswd", "/.htgroups",
        "/cgi-bin", "/cgi-bin/", "/shell.php", "/webshell.php",
        "/vendor/phpunit", "/phpunit", "/eval-stdin.php",
        "/vendor/phpunit/phpunit/src/util/php/eval-stdin.php",
        "/manage", "/manager/html", "/server-status",
        "/actuator", "/actuator/health", "/actuator/env",
        "/api/.env", "/api/config", "/api/v1/users",
        "/api/v1/admin", "/api/v1/config",
        "/shell", "/cmd", "/exec", "/system",
    }

    _SCANNER_PREFIXES = (
        "/.git/", "/.svn/", "/.hg/", "/.bzr/",
        "/.aws/", "/.ssh/", "/.gnupg/", "/.docker/",
        "/wp-admin/", "/wp-content/", "/wp-includes/",
        "/phpmyadmin/", "/pma/", "/mysql/",
        "/cgi-bin/", "/vendor/", "/node_modules/",
        "/actuator/", "/telescope/", "/_ignition/",
        "/admin/phpmyadmin/", "/admin/console",
    )

    @app.middleware("http")
    async def block_scanners(request: Request, call_next):
        path = request.url.path.lower()
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")

        if path in _SCANNER_EXACT_PATHS:
            return Response(
                status_code=410,
                content="Gone",
                media_type="text/plain",
                headers={"Cache-Control": "no-store"})

        for prefix in _SCANNER_PREFIXES:
            if path.startswith(prefix):
                return Response(
                    status_code=410,
                    content="Gone",
                    media_type="text/plain",
                    headers={"Cache-Control": "no-store"})

        return await call_next(request)

    _boot_log(f"Scanner blocker active "
              f"({len(_SCANNER_EXACT_PATHS)} paths, "
              f"{len(_SCANNER_PREFIXES)} prefixes)")

    # -----------------------------------------------------------------------------
    # 21.5.3 — Global error handler
    # -----------------------------------------------------------------------------
    @app.exception_handler(Exception)
    async def _global_error_handler(request: Request, exc: Exception):
        _boot_log(f"Unhandled error on {request.url.path}: {exc}")
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"})

    # -----------------------------------------------------------------------------
    # 21.5.4 — /download/{filename}
    # -----------------------------------------------------------------------------
    @app.get("/download/{filename}")
    async def download_file(filename: str):
        safe_name = os.path.basename(filename)
        filepath = os.path.join(downloads_dir, safe_name)
        if not os.path.exists(filepath):
            raise HTTPException(status_code=404,
                                detail=f"{safe_name} not found")
        return FileResponse(
            path=filepath, media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"'
            })

    # -----------------------------------------------------------------------------
    # 21.5.5 — /api/frontpage
    # -----------------------------------------------------------------------------
    @app.get("/api/frontpage")
    async def api_frontpage():
        try:
            from core.frontpage_config import load_config
            data = _json_safe(load_config())
            return JSONResponse(
                content=data,
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                })
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Failed to load config")

    # -----------------------------------------------------------------------------
    # 21.5.6 — /api/batches
    # -----------------------------------------------------------------------------
    @app.get("/api/batches")
    async def api_batches():
        try:
            from core.frontpage_config import (
                load_config, get_selected_batches,
                get_selected_batch_ids, _normalize_id)
            from core.traveler_portal import _to_list

            cfg = load_config()
            saved_ids = get_selected_batch_ids(cfg)

            all_batches = []
            if AppState.db_ready and AppState.db is not None:
                try:
                    all_batches = _to_list(AppState.db.get_batches())
                except Exception as e:
                    _boot_log(f"api_batches get_batches failed: {e}")

            db_ids = [_normalize_id(b.get("id")) for b in all_batches]

            print("=" * 66, flush=True)
            print(f"[API-BATCHES] saved selected_ids : {saved_ids}",
                  flush=True)
            print(f"[API-BATCHES] DB batch ids       : {db_ids}",
                  flush=True)

            selected = get_selected_batches(cfg, all_batches)
            print(f"[API-BATCHES] after filter       : "
                  f"{[_normalize_id(b.get('id')) for b in selected]}",
                  flush=True)
            print("=" * 66, flush=True)

            packages = []
            for b in selected:
                try:
                    price_val = float(b.get("price", 0) or 0)
                    if math.isnan(price_val) or math.isinf(price_val):
                        price_val = 0.0
                except Exception:
                    price_val = 0.0
                try:
                    seats_val = int(b.get("total_seats", 0) or 0)
                except Exception:
                    seats_val = 0
                packages.append({
                    "id": str(b.get("id", "")),
                    "name": str(b.get("batch_name", "Package")),
                    "description": str(b.get("description", "")
                                       or "Complete Haj/Umrah package"),
                    "price": price_val,
                    "departure_date": str(b.get("departure_date", "") or ""),
                    "return_date": str(b.get("return_date", "") or ""),
                    "year": str(b.get("year", "") or ""),
                    "tour_type_name": str(b.get("tour_type_name", "") or ""),
                    "status": str(b.get("status", "") or ""),
                    "total_seats": seats_val,
                })

            payload = _json_safe({
                "success": True,
                "batches": packages,
                "count": len(packages),
            })
            return JSONResponse(
                content=payload,
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                })
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Failed to load batches")

    # -----------------------------------------------------------------------------
    # 21.5.6b — /api/admin/frontpage/diagnose  (AUTH REQUIRED)
    # -----------------------------------------------------------------------------
    @app.get("/api/admin/frontpage/diagnose")
    async def frontpage_diagnose(_: None = Depends(require_admin)):
        raise HTTPException(status_code=410, detail="Mutating diagnostic disabled; use the read-only System Test Center")
        from core.frontpage_config import (
            load_config, save_config, get_selected_batches,
            add_gallery_item, list_gallery_items, remove_gallery_item,
            gallery_summary)
        from core.traveler_portal import _to_list

        report = {"ok": True}

        try:
            original_cfg = load_config()
            report["saved_config"] = {
                "selected_batch_ids":
                    original_cfg["packages"].get("selected_batch_ids", []),
                "max_shown":
                    original_cfg["packages"].get("max_shown", 0),
                "source":
                    original_cfg["packages"].get("source", "batches"),
            }

            all_batches = []
            if AppState.db_ready and AppState.db is not None:
                all_batches = _to_list(AppState.db.get_batches())
            report["db_batches"] = [
                {"id": str(b.get("id", "")),
                 "name": str(b.get("batch_name", "")),
                 "status": str(b.get("status", "")),
                 "price": b.get("price", 0)}
                for b in all_batches
            ]

            current_selected = get_selected_batches(
                original_cfg, all_batches)
            report["get_selected_batches_current"] = {
                "count": len(current_selected),
                "ids": [str(b.get("id", "")) for b in current_selected],
            }

            all_ids = [str(b.get("id", "")).strip()
                       for b in all_batches if b.get("id")]
            tests = []
            for n in sorted(set([0, 1, 2, min(3, len(all_ids))])):
                test_ids = all_ids[:n]
                test_cfg = dict(original_cfg)
                test_cfg["packages"] = dict(
                    original_cfg.get("packages", {}))
                test_cfg["packages"]["selected_batch_ids"] = test_ids
                test_cfg["packages"]["max_shown"] = 9

                save_ok = save_config(test_cfg)
                reloaded = load_config()
                reloaded_ids = reloaded["packages"].get(
                    "selected_batch_ids", [])
                selected = get_selected_batches(reloaded, all_batches)

                tests.append({
                    "requested_count": n,
                    "requested_ids": test_ids,
                    "save_ok": save_ok,
                    "reloaded_count": len(reloaded_ids),
                    "reloaded_ids": reloaded_ids,
                    "get_selected_returns": len(selected),
                    "match": (len(reloaded_ids) == n
                              and len(selected) == n),
                })
            report["round_trip_tests"] = tests

            try:
                before = gallery_summary()
                test_item = {
                    "url": "/media/gallery/photos/__diagnose_test__.png",
                    "caption": "diagnose test",
                    "uploaded_at": "1970-01-01T00:00:00",
                    "size": 0,
                    "original_name": "__diagnose_test__",
                }
                add_ok = add_gallery_item("photos", test_item)
                after_add = gallery_summary()
                found = any(
                    x.get("url") == test_item["url"]
                    for x in list_gallery_items("photos"))
                remove_ok = remove_gallery_item(
                    "photos", test_item["url"])
                after_remove = gallery_summary()

                report["gallery_test"] = {
                    "before_count": before["photos"],
                    "add_ok": add_ok,
                    "after_add_count": after_add["photos"],
                    "item_found": found,
                    "remove_ok": remove_ok,
                    "after_remove_count": after_remove["photos"],
                    "all_ok": (add_ok and found and remove_ok
                               and after_add["photos"] == before["photos"] + 1
                               and after_remove["photos"] == before["photos"]),
                }
            except Exception as ge:
                traceback.print_exc()
                report["gallery_test"] = {"error": str(ge)}

            save_config(original_cfg)
            final = load_config()
            report["restored_original"] = (
                final["packages"].get("selected_batch_ids", [])
                == original_cfg["packages"].get("selected_batch_ids", []))

            print("=" * 60, flush=True)
            print("[DIAGNOSE] FRONT PAGE DIAGNOSTIC", flush=True)
            print(f"[DIAGNOSE] saved batches: "
                  f"{len(report['saved_config']['selected_batch_ids'])}",
                  flush=True)
            print(f"[DIAGNOSE] DB batches: {len(all_batches)}", flush=True)
            for t in tests:
                print(f"[DIAGNOSE]   requested {t['requested_count']} "
                      f"-> saved {t['reloaded_count']} "
                      f"-> api returns {t['get_selected_returns']} "
                      f"-> {'OK' if t['match'] else 'FAIL'}",
                      flush=True)
            print("=" * 60, flush=True)

            return report
        except Exception as e:
            traceback.print_exc()
            report["ok"] = False
            report["error"] = "Diagnostic failed"
            return report

    # -----------------------------------------------------------------------------
    # 21.5.6c — /api/admin/frontpage/why-empty  (AUTH REQUIRED)
    # -----------------------------------------------------------------------------
    @app.get("/api/admin/frontpage/why-empty")
    async def frontpage_why_empty(_: None = Depends(require_admin)):
        from core.frontpage_config import (
            load_config, get_selected_batch_ids, get_selected_batches,
            _normalize_id, config_exists, _config_path)
        from core.traveler_portal import _to_list

        cfg = load_config()
        saved = get_selected_batch_ids(cfg)
        max_shown = cfg.get("packages", {}).get("max_shown", 0)

        all_batches = []
        if AppState.db_ready and AppState.db is not None:
            try:
                all_batches = _to_list(AppState.db.get_batches())
            except Exception as e:
                return {"ok": False,
                        "error": f"get_batches failed: {e}"}

        db_ids = [_normalize_id(b.get("id")) for b in all_batches]
        matched = [sid for sid in saved if sid in db_ids]
        missing = [sid for sid in saved if sid not in db_ids]
        selected = get_selected_batches(cfg, all_batches)

        verdict = []
        if not config_exists():
            verdict.append("config file does not exist")
        if not saved:
            verdict.append("no batch is checked in admin")
        if missing:
            verdict.append(f"{len(missing)} saved ID(s) not in DB: "
                           f"{missing}")
        if matched and not selected:
            verdict.append("matched IDs exist but filter returned 0")
        if selected:
            verdict.append(f"would show {len(selected)} package(s)")

        return {
            "ok": bool(selected),
            "config_path": _config_path(),
            "config_exists": config_exists(),
            "saved_selected_ids": saved,
            "db_batch_ids": db_ids,
            "matched_ids": matched,
            "missing_ids": missing,
            "max_shown": max_shown,
            "would_return_count": len(selected),
            "would_return_ids": [_normalize_id(b.get("id"))
                                 for b in selected],
            "verdict": verdict,
        }

    # -----------------------------------------------------------------------------
    # 21.5.7 — Captcha endpoints
    # -----------------------------------------------------------------------------
    from pydantic import BaseModel

    class CaptchaVerifyPayload(BaseModel):
        session_id: str
        answer: str

    @app.get("/api/captcha/new")
    async def captcha_new(session_id: str = ""):
        try:
            from core.traveler_portal import get_captcha_new
            return get_captcha_new(session_id)
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "detail": "Captcha error"}

    @app.post("/api/captcha/verify")
    async def captcha_verify(payload: CaptchaVerifyPayload):
        try:
            from core.traveler_portal import check_captcha_answer
            return check_captcha_answer(payload.session_id, payload.answer)
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "reason": "error", "detail": "Captcha error"}

    # -----------------------------------------------------------------------------
    # 21.5.8 — Traveler portal
    # -----------------------------------------------------------------------------
    @app.get("/traveler")
    async def traveler_portal_page():
        if os.path.exists(traveler_html):
            return FileResponse(
                traveler_html, media_type="text/html",
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0",
                })
        raise HTTPException(status_code=404,
                            detail="Traveler portal not found")

    @app.post("/api/traveler/login")
    async def traveler_login(request: Request):
        ip = client_ip(request)
        if not login_limiter.check(ip):
            _boot_log(f"[SECURITY] Login rate-limited: {ip}")
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts. Try again in 5 minutes.")

        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400,
                                detail="Invalid request body")

        try:
            passport_no = validate_length(
                body.get("passport_no", ""), "Passport number",
                min_len=3, max_len=64)
            pin = validate_length(
                body.get("pin", ""), "PIN",
                min_len=4, max_len=32)
            captcha_session_id = validate_length(
                body.get("captcha_session_id", ""), "Session ID",
                max_len=128)
            captcha_answer = validate_length(
                body.get("captcha_answer", ""), "Answer",
                max_len=64)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400,
                                detail="Invalid input")

        try:
            from core.traveler_portal import (
                authenticate_traveler_with_captcha, create_session)
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Authentication service error")
        if not AppState.db_ready or AppState.db is None:
            raise HTTPException(status_code=503,
                                detail="Database unavailable")
        try:
            traveler, err = authenticate_traveler_with_captcha(
                AppState.db, passport_no, pin,
                captcha_session_id, captcha_answer)
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Authentication error")
        if err:
            if err.startswith("captcha:"):
                reason = err.split(":", 1)[1]
                msg_map = {
                    "empty": "Please answer the security question.",
                    "wrong": "Wrong answer to the security question.",
                    "expired": "Security question expired. Please try again.",
                    "too_many_tries": "Too many wrong answers. Please reload.",
                    "no_session": "Session error. Please reload.",
                }
                raise HTTPException(
                    status_code=400,
                    detail=msg_map.get(reason, "Security check failed."))
            raise HTTPException(status_code=401,
                                detail="Invalid credentials")
        try:
            token = create_session(traveler)
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Session creation failed")

        login_limiter.reset(ip)
        _boot_log(f"Traveler login OK: {traveler.get('id')}")

        is_https = _is_https_request(request)
        response = Response(
            content='{"success": true}',
            media_type="application/json")
        response.set_cookie(
            TRAVELER_COOKIE, token,
            max_age=8 * 3600,
            httponly=True,
            secure=is_https,
            samesite="lax",
            path="/")
        return response

    @app.post("/api/traveler/logout")
    async def traveler_logout(request: Request):
        token = request.cookies.get(TRAVELER_COOKIE, "")
        try:
            from core.traveler_portal import destroy_session
            destroy_session(token)
        except Exception:
            pass
        response = Response(
            content='{"success": true}',
            media_type="application/json")
        response.delete_cookie(TRAVELER_COOKIE, path="/")
        return response

    @app.get("/api/traveler/me")
    async def traveler_me(request: Request):
        try:
            token = request.cookies.get(TRAVELER_COOKIE, "")
            if not token:
                raise HTTPException(status_code=401,
                                    detail="Not logged in")
            from core.traveler_portal import (
                verify_session, build_traveler_view, _to_list)
            session = verify_session(token)
            if not session:
                raise HTTPException(status_code=401,
                                    detail="Session expired")
            if not AppState.db_ready or AppState.db is None:
                raise HTTPException(status_code=503,
                                    detail="Database unavailable")
            travelers = _to_list(AppState.db.get_travelers())
            traveler = None
            for t in travelers:
                if str(t.get("id", "")).strip() == str(session.get("traveler_id", "")).strip():
                    traveler = dict(t)
                    break
            if not traveler:
                raise HTTPException(status_code=404,
                                    detail="Traveler not found")
            data = build_traveler_view(AppState.db, traveler)
            return {"success": True, "data": _json_safe(data)}
        except HTTPException:
            raise
        except Exception as e:
            _boot_log(f"/api/traveler/me failed: {e}")
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Server error")

    @app.get("/api/traveler/document/{doc_key}")
    async def traveler_document(doc_key: str, request: Request):
        try:
            token = request.cookies.get(TRAVELER_COOKIE, "")
            if not token:
                raise HTTPException(status_code=401,
                                    detail="Not logged in")
            from core.traveler_portal import (
                verify_session, get_document_path, _to_list)
            session = verify_session(token)
            if not session:
                raise HTTPException(status_code=401,
                                    detail="Session expired")
            if not AppState.db_ready or AppState.db is None:
                raise HTTPException(status_code=503,
                                    detail="Database unavailable")
            travelers = _to_list(AppState.db.get_travelers())
            traveler = None
            for t in travelers:
                if str(t.get("id", "")) == session.get("traveler_id"):
                    traveler = dict(t)
                    break
            if not traveler:
                raise HTTPException(status_code=404,
                                    detail="Traveler not found")
            path = get_document_path(AppState.db, traveler, doc_key)
            if not path or not os.path.exists(path):
                raise HTTPException(status_code=404,
                                    detail=f"Document '{doc_key}' not found")
            low = path.lower()
            if low.endswith(".pdf"):
                media_type = "application/pdf"
            elif low.endswith(".png"):
                media_type = "image/png"
            elif low.endswith(".gif"):
                media_type = "image/gif"
            elif low.endswith(".bmp"):
                media_type = "image/bmp"
            else:
                media_type = "image/jpeg"
            return FileResponse(path, media_type=media_type)
        except HTTPException:
            raise
        except Exception as e:
            _boot_log(f"/api/traveler/document/{doc_key} failed: {e}")
            traceback.print_exc()
            raise HTTPException(status_code=500, detail="Server error")

    _boot_log("Traveler portal endpoints registered")

    # -----------------------------------------------------------------------------
    # 21.5.8b — Gallery
    # -----------------------------------------------------------------------------
    gallery_upload_html = os.path.join(static_dir, "gallery_upload.html")

    @app.get("/gallery-upload")
    async def gallery_upload_page():
        if os.path.exists(gallery_upload_html):
            return FileResponse(
                gallery_upload_html, media_type="text/html",
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0",
                })
        raise HTTPException(status_code=404,
                            detail="Upload page not found")

    GALLERY_ROOT = Path(AppState.gallery_root)

    @app.get("/media/gallery/{kind}/{name}")
    async def serve_gallery_media(kind: str, name: str):
        if kind not in ("photos", "videos"):
            raise HTTPException(status_code=404, detail="Not found")
        safe_name = os.path.basename(name)
        p = GALLERY_ROOT / kind / safe_name
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="Not found")
        mt, _ = mimetypes.guess_type(str(p))
        return FileResponse(
            str(p),
            media_type=mt or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=86400"})

    ALLOWED_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    ALLOWED_VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
    MAX_PHOTO_BYTES = 15 * 1024 * 1024
    MAX_VIDEO_BYTES = 100 * 1024 * 1024

    @app.post("/api/admin/gallery/upload")
    async def upload_gallery_media(
        request: Request,
        file: UploadFile = File(...),
        media_type: str = Form(...),
        caption: str = Form(""),
        _: None = Depends(require_admin),
    ):
        if not upload_limiter.check("gallery"):
            raise HTTPException(status_code=429,
                                detail="Too many uploads. Slow down.")

        if media_type not in ("photos", "videos"):
            raise HTTPException(
                status_code=400,
                detail="media_type must be 'photos' or 'videos'")

        caption = validate_length(caption, "Caption", max_len=500)

        ext = os.path.splitext(file.filename or "")[1].lower()
        allowed = (ALLOWED_PHOTO_EXT if media_type == "photos"
                   else ALLOWED_VIDEO_EXT)
        if ext not in allowed:
            raise HTTPException(
                status_code=400,
                detail=(f"Unsupported {media_type[:-1]} format: {ext}. "
                        f"Allowed: {', '.join(sorted(allowed))}"))

        try:
            data = await file.read()
        except Exception:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Failed to read upload")
        limit = (MAX_PHOTO_BYTES if media_type == "photos"
                 else MAX_VIDEO_BYTES)
        if len(data) > limit:
            raise HTTPException(
                status_code=400,
                detail=(f"File too large. Max {limit // 1024 // 1024} MB."))

        if media_type == "photos":
            allowed_mimes = {"image/jpeg", "image/png", "image/gif",
                             "image/webp", "image/bmp"}
        else:
            allowed_mimes = {"video/mp4", "video/webm"}
        if not validate_upload_content(data, allowed_mimes):
            raise HTTPException(
                status_code=400,
                detail="File content does not match its extension")

        unique = generate_token(16)
        fname = f"{unique}{ext}"
        target_dir = GALLERY_ROOT / media_type
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / fname
        try:
            target.write_bytes(data)
        except Exception:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Failed to save file")

        original_name = safe_filename(file.filename or fname)
        item = {
            "url": f"/media/gallery/{media_type}/{fname}",
            "caption": caption,
            "uploaded_at": datetime.utcnow().isoformat(timespec="seconds"),
            "size": len(data),
            "original_name": original_name,
        }
        try:
            from core.frontpage_config import add_gallery_item
            ok = add_gallery_item(media_type, item)
            if not ok:
                raise RuntimeError("add_gallery_item returned False")
        except Exception:
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Config update failed")

        _boot_log(f"Gallery upload OK: {item['url']} "
                  f"({len(data) // 1024} KB)")
        return {"success": True, "item": item}

    @app.delete("/api/admin/gallery/item")
    async def delete_gallery_media(
        media_type: str,
        url: str,
        _: None = Depends(require_admin),
    ):
        if media_type not in ("photos", "videos"):
            raise HTTPException(status_code=400,
                                detail="bad media_type")
        prefix = f"/media/gallery/{media_type}/"
        if not url.startswith(prefix):
            raise HTTPException(status_code=400, detail="bad url")
        fname = os.path.basename(url)
        target = GALLERY_ROOT / media_type / fname
        try:
            target.unlink(missing_ok=True)
        except Exception:
            _boot_log("Gallery delete file failed")
        try:
            from core.frontpage_config import remove_gallery_item
            remove_gallery_item(media_type, url)
        except Exception:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Config update failed")
        _boot_log(f"Gallery delete OK: {url}")
        return {"success": True}

    # -----------------------------------------------------------------------------
    # 21.5.8b — Browser-native CSV replacement upload
    # -----------------------------------------------------------------------------
    @app.get("/data-admin-csv-upload")
    async def data_admin_csv_upload_page(request: Request):
        from html import escape
        from core.data_admin_tab import peek_csv_upload_token

        token = request.query_params.get("token", "")
        payload = peek_csv_upload_token(token)
        if not payload:
            log_event("DATA_ADMIN", "CSV_BROWSER_TOKEN_REJECTED",
                      level="WARN", reason="missing_or_expired", token_present=bool(token))
            return HTMLResponse(
                "<h2>CSV upload link expired</h2>"
                "<p>Return to Data Admin and choose Upload Replace again.</p>",
                status_code=410)
        target_name = escape(payload["target_name"])
        token_value = escape(token, quote=True)
        body = f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Replace {target_name}</title>
<style>body{{font-family:Arial,sans-serif;max-width:640px;margin:32px auto;padding:20px}}
button{{background:#dc2626;color:white;border:0;border-radius:6px;padding:12px 18px;font-size:16px}}
button:disabled{{opacity:.65}} input{{margin:18px 0;font-size:16px}}
.note{{background:#fee2e2;padding:12px;border-radius:6px}}
.status{{margin-top:16px;padding:12px;border-radius:6px;background:#eff6ff;color:#1e3a8a}}
</style></head><body>
<h2>Replace {target_name}</h2>
<p class="note">Select the updated CSV file. The existing file will be backed up
before replacement and the database will reload automatically.</p>
<form id="upload-form" method="post" enctype="multipart/form-data"
      action="/api/admin/data-admin-csv-upload?token={token_value}">
<input type="file" name="file" accept=".csv,text/csv" required><br>
<input type="password" name="password" autocomplete="current-password"
       placeholder="CSV upload password" required><br>
<button id="upload-button" type="submit">Upload and Replace CSV</button></form>
<div id="upload-status" class="status" role="status">Ready to upload.</div>
<script>
const form = document.getElementById('upload-form');
const button = document.getElementById('upload-button');
const status = document.getElementById('upload-status');
form.addEventListener('submit', function() {{
  button.disabled = true;
  button.textContent = 'Uploading…';
  status.textContent = 'Uploading and reloading the database. Please wait…';
}});
</script>
</body></html>"""
        return HTMLResponse(body, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/data-admin-csv-upload")
    async def data_admin_csv_upload(request: Request,
                                    file: UploadFile = File(...),
                                    password: str = Form("")):
        from html import escape
        from types import SimpleNamespace
        from core.data_admin_tab import (consume_csv_upload_token,
                                         peek_csv_upload_token, DataAdminTab)

        token = request.query_params.get("token", "")
        payload = peek_csv_upload_token(token)
        if not payload:
            log_event("DATA_ADMIN", "CSV_BROWSER_TOKEN_REJECTED",
                      level="WARN", reason="missing_expired_or_already_used",
                      token_present=bool(token))
            return HTMLResponse("<h2>Upload link expired or already used</h2>",
                                status_code=410)
        configured_password = os.getenv("DATA_ADMIN_CSV_UPLOAD_PASSWORD", "")
        if not configured_password:
            log_event("DATA_ADMIN", "CSV_BROWSER_PASSWORD_REJECTED",
                      level="ERROR", target_name=payload["target_name"],
                      reason="password_variable_missing")
            return HTMLResponse(
                "<h2>CSV upload password is not configured</h2>"
                "<p>Set DATA_ADMIN_CSV_UPLOAD_PASSWORD in Railway variables.</p>",
                status_code=503)
        if not password or not hmac.compare_digest(password, configured_password):
            log_event("DATA_ADMIN", "CSV_BROWSER_PASSWORD_REJECTED",
                      level="WARN", target_name=payload["target_name"],
                      reason="invalid_password")
            return HTMLResponse("<h2>Incorrect CSV upload password</h2>",
                                status_code=401)
        payload = consume_csv_upload_token(token)
        if not payload:
            log_event("DATA_ADMIN", "CSV_BROWSER_TOKEN_REJECTED",
                      level="WARN", reason="consumed_during_password_check",
                      token_present=bool(token))
            return HTMLResponse("<h2>Upload link expired or already used</h2>",
                                status_code=410)
        if not file.filename or not file.filename.lower().endswith(".csv"):
            log_event("DATA_ADMIN", "CSV_BROWSER_UPLOAD_FAILED", level="WARN",
                      target_name=payload["target_name"], source_name=file.filename or "",
                      reason="invalid_extension")
            return HTMLResponse("<h2>Only CSV files are accepted</h2>",
                                status_code=400)
        data = await file.read()
        if not data:
            log_event("DATA_ADMIN", "CSV_BROWSER_UPLOAD_FAILED", level="WARN",
                      target_name=payload["target_name"], source_name=file.filename,
                      reason="empty_file")
            return HTMLResponse("<h2>The selected file is empty</h2>",
                                status_code=400)
        if len(data) > 25 * 1024 * 1024:
            log_event("DATA_ADMIN", "CSV_BROWSER_UPLOAD_FAILED", level="WARN",
                      target_name=payload["target_name"], source_name=file.filename,
                      byte_count=len(data), reason="size_limit")
            return HTMLResponse("<h2>CSV file is too large</h2>",
                                status_code=400)

        messages = []
        tab = DataAdminTab.__new__(DataAdminTab)
        tab.data_dir = Path(AppState.db.data_dir).resolve()
        tab.db = AppState.db
        tab.current_user = {"id": payload.get("user_id", "")}
        tab._pending_upload_table = payload["target_name"]
        tab._snack = lambda message, *args, **kwargs: messages.append(str(message))
        tab.refresh = lambda *args, **kwargs: None
        log_event("DATA_ADMIN", "CSV_BROWSER_UPLOAD_RECEIVED", db=AppState.db,
                  target_name=payload["target_name"], source_name=file.filename,
                  byte_count=len(data))
        tab._do_upload(SimpleNamespace(name=file.filename, bytes=data))
        message = messages[-1] if messages else "Upload processing completed"
        status = 200 if message.startswith("✅") else 500
        log_event("DATA_ADMIN", "CSV_BROWSER_UPLOAD_SUCCESS" if status == 200
                  else "CSV_BROWSER_UPLOAD_FAILED", db=AppState.db,
                  target_name=payload["target_name"], source_name=file.filename,
                  byte_count=len(data), result=message)
        safe_message = escape(message)
        if status == 200:
            result_body = f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CSV upload complete</title>
<style>body{{font-family:Arial,sans-serif;max-width:640px;margin:32px auto;padding:20px}}
.ok{{background:#dcfce7;color:#166534;padding:14px;border-radius:6px}}
button{{background:#2563eb;color:white;border:0;border-radius:6px;padding:12px 18px;font-size:16px}}
</style></head><body>
<h2>CSV upload complete</h2><p class="ok">{safe_message}</p>
<p id="return-status">Refreshing the Data Admin page…</p>
<button type="button" onclick="returnToAdmin()">Return to Data Admin</button>
<script>
function returnToAdmin() {{
  try {{
    if (window.opener && !window.opener.closed) {{
      window.opener.location.reload();
      window.opener.focus();
      window.close();
      return;
    }}
  }} catch (e) {{}}
  if (window.history.length > 1) {{ window.history.back(); return; }}
  document.getElementById('return-status').textContent =
    'Upload finished. Use your browser Back button to return to Data Admin.';
}}
setTimeout(returnToAdmin, 700);
</script></body></html>"""
        else:
            result_body = f"""<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CSV upload failed</title>
<style>body{{font-family:Arial,sans-serif;max-width:640px;margin:32px auto;padding:20px}}
.error{{background:#fee2e2;color:#991b1b;padding:14px;border-radius:6px}}
</style></head><body><h2>CSV upload failed</h2>
<p class="error">{safe_message}</p>
<p>Correct the file and use the Data Admin Upload Replace button again.</p>
</body></html>"""
        return HTMLResponse(result_body, status_code=status,
                            headers={"Cache-Control": "no-store"})

    # -----------------------------------------------------------------------------
    # 21.5.8c — Traveler document upload
    # -----------------------------------------------------------------------------
    traveler_doc_upload_html = os.path.join(static_dir,
                                            "traveler_doc_upload.html")

    @app.get("/traveler-doc-upload")
    async def traveler_doc_upload_page():
        if os.path.exists(traveler_doc_upload_html):
            return FileResponse(
                traveler_doc_upload_html, media_type="text/html",
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0",
                })
        raise HTTPException(status_code=404,
                            detail="Traveler upload page not found")

    @app.post("/api/admin/traveler/upload-doc")
    async def upload_traveler_doc(
        file: UploadFile = File(...),
        doc_key: str = Form(...),
        traveler_id: str = Form(""),
        mode: str = Form("new"),
        folder: str = Form("new_traveler"),  # <--- ADDED FOLDER PARAMETER
        _: None = Depends(require_admin),
    ):
        if not upload_limiter.check("docs"):
            raise HTTPException(status_code=429,
                                detail="Too many uploads. Slow down.")

        valid_keys = {"passport_scan", "aadhaar_scan", "pan_scan",
                      "vaccine_scan", "photo"}
        if doc_key not in valid_keys:
            raise HTTPException(status_code=400,
                                detail=f"Invalid doc_key: {doc_key}")

        if mode not in ("new", "edit"):
            raise HTTPException(status_code=400, detail="Invalid mode")

        traveler_id = validate_length(
            traveler_id, "Traveler ID", max_len=64)

        subfolder_map = {
            "passport_scan": "passports",
            "aadhaar_scan": "aadhaar",
            "pan_scan": "pan",
            "vaccine_scan": "vaccine",
            "photo": "photos",
        }
        sub = subfolder_map[doc_key]

        # --- FIXED: Use the exact folder sent from Flet ---
        safe_folder = "".join(c for c in folder if c.isalnum() or c in "-_")
        if not safe_folder:
            safe_folder = "new_traveler"

        try:
            data = await file.read()
        except Exception:
            traceback.print_exc()
            raise HTTPException(status_code=500,
                                detail="Failed to read upload")
        if not data:
            raise HTTPException(status_code=400, detail="Empty file")
        MAX_BYTES = 15 * 1024 * 1024
        if len(data) > MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="File too large. Max 15 MB.")

        ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".pdf",
                       ".webp", ".gif", ".bmp"}
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported format: {ext}")

        allowed_mimes = {"image/jpeg", "image/png", "image/gif",
                         "image/bmp", "image/webp", "application/pdf"}
        if not validate_upload_content(data, allowed_mimes):
            raise HTTPException(
                status_code=400,
                detail="File content does not match its extension")

        fname = (f"{doc_key}_"
                 f"{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}")
        documents_root = _documents_root()
        target_dir = (documents_root / safe_folder / sub).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / fname

        try:
            target.resolve().relative_to(
                documents_root.resolve())
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid path")

        try:
            target.write_bytes(data)
        except Exception:
            traceback.print_exc()
            log_event("TRAVELER_DOCUMENTS", "PASSPORT_REPLACEMENT_SAVE_FAILED",
                      level="ERROR", db=AppState.db, traveler_id=safe_folder,
                      document=doc_key)
            raise HTTPException(status_code=500,
                                detail="Failed to save file")

        rel = f"documents/{safe_folder}/{sub}/{fname}"
        print(f"[TRAVELER-DOC] Saved: {rel} ({len(data)} bytes)")

        # Update the in-memory database and CSV through the database lock.
        is_edit = (mode == "edit" and traveler_id)
        if is_edit:
            try:
                if AppState.db is None:
                    raise RuntimeError("Database is not ready")
                if not AppState.db.update_traveler_document_path(
                        traveler_id, doc_key, rel):
                    raise ValueError("Traveler not found")
            except Exception as ex:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                print(f"[TRAVELER-DOC] database update failed: {ex}")
                raise HTTPException(
                    status_code=500,
                    detail="Traveler document reference could not be saved")

            # Passport uploads replace the selected traveler's prior scans.
            # Cleanup runs only after the new file and reference are safe.
            if doc_key == "passport_scan":
                deleted = 0
                delete_errors = 0
                try:
                    deleted, delete_failures = cleanup_passport_folder(
                        getattr(AppState.db, "data_dir", documents_root.parent),
                        safe_folder, keep_path=target)
                    delete_errors = len(delete_failures)
                    for old_path, error in delete_failures:
                        log_event(
                            "TRAVELER_DOCUMENTS",
                            "PASSPORT_REPLACEMENT_DELETE_FAILED",
                            level="ERROR", db=AppState.db,
                            traveler_id=safe_folder, path=old_path,
                            error=error)
                    log_event(
                        "TRAVELER_DOCUMENTS", "PASSPORT_REPLACEMENT_COMPLETE",
                        level="ERROR" if delete_errors else "INFO", db=AppState.db,
                        traveler_id=safe_folder, new_path=rel,
                        deleted_count=deleted, delete_error_count=delete_errors)
                except Exception as cleanup_ex:
                    log_event("TRAVELER_DOCUMENTS",
                              "PASSPORT_REPLACEMENT_CLEANUP_FAILED",
                              level="ERROR", db=AppState.db,
                              traveler_id=safe_folder, error=str(cleanup_ex))

        return {
            "success": True,
            "path": rel,
            "filename": fname,
            "traveler_id": traveler_id,
            "doc_key": doc_key,
        }

    # -----------------------------------------------------------------------------
    # 21.5.8d — Folder Upload (HTML5 Directory Picker)
    # -----------------------------------------------------------------------------
    folder_upload_html = os.path.join(static_dir, "folder_upload.html")

    @app.get("/upload-folder-page")
    async def upload_folder_page():
        if os.path.exists(folder_upload_html):
            return FileResponse(folder_upload_html, media_type="text/html")
        raise HTTPException(status_code=404, detail="Page not found")

    @app.post("/api/admin/traveler/upload-folder-html")
    async def upload_folder_html(
        files: List[UploadFile] = File(...),
        paths: List[str] = Form(...),
        traveler_id: str = Form(""),   # <--- NEW PARAM (v2.32)
        _: None = Depends(require_admin),
    ):
        if not upload_limiter.check("folder"):
            raise HTTPException(status_code=429, detail="Too many uploads. Slow down.")
        if len(files) > 500:
            raise HTTPException(status_code=400, detail="Too many files; maximum is 500")
        if not files:
            raise HTTPException(status_code=400, detail="No files provided")

        documents_root = _documents_root()
        total_bytes = 0
        max_file_bytes = 15 * 1024 * 1024
        # Validate content signatures below; legacy .doc/.xls and arbitrary
        # .txt files are not accepted because an extension is not proof of
        # safe document content.
        allowed_folder_ext = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".docx", ".xlsx"}
        # ----- Branch 1: upload launched from a specific traveler row -----
        # All extracted files land below the configured documents root.
        if traveler_id:
            safe_root = "".join(
                c for c in traveler_id if c.isalnum() or c in "-_")
            if not safe_root:
                raise HTTPException(
                    status_code=400, detail="Invalid traveler_id")
            target_base = (documents_root / safe_root).resolve()

            extracted = 0
            for file, path in zip(files, paths):
                parts = Path(path).parts
                if len(parts) < 2:
                    continue  # Skip files in the absolute root

                # Strip the root folder name (e.g. 'HAJ_TRV_2027_038')
                rel_path = Path(*parts[1:])
                dest = (target_base / rel_path).resolve()
                try:
                    dest.relative_to(target_base)
                except ValueError:
                    continue
                if Path(str(path)).suffix.lower() not in allowed_folder_ext:
                    continue
                data = await file.read()
                if len(data) > max_file_bytes or total_bytes + len(data) > 250 * 1024 * 1024:
                    raise HTTPException(status_code=400, detail="Folder upload size limit exceeded")
                if not validate_document_content(
                        data, Path(str(path)).suffix,
                        max_bytes=max_file_bytes):
                    continue
                total_bytes += len(data)
                dest.parent.mkdir(parents=True, exist_ok=True)

                try:
                    dest.write_bytes(data)
                    extracted += 1
                except Exception as e:
                    print(f"[FOLDER-UPLOAD] Error writing {dest}: {e}")

            print(f"[FOLDER-UPLOAD] Uploaded {extracted} files to "
                  f"specific folder {safe_root}")
            return {"success": True, "folder": safe_root, "count": extracted}

        # ----- Branch 2: generic top-level upload -----
        # Uses the folder's own name as the root directory (legacy behaviour)
        root_folder = "uploaded_folder"
        if paths:
            parts = Path(paths[0]).parts
            if parts:
                root_folder = parts[0]

        safe_root = "".join(
            c for c in root_folder if c.isalnum() or c in "-_")
        target_base = (documents_root / safe_root).resolve()

        extracted = 0
        for file, path in zip(files, paths):
            parts = Path(path).parts
            if len(parts) < 2:
                continue

            rel_path = Path(*parts[1:])
            dest = (target_base / rel_path).resolve()
            try:
                dest.relative_to(target_base)
            except ValueError:
                continue
            if Path(str(path)).suffix.lower() not in allowed_folder_ext:
                continue
            data = await file.read()
            if len(data) > max_file_bytes or total_bytes + len(data) > 250 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Folder upload size limit exceeded")
            if not validate_document_content(
                    data, Path(str(path)).suffix,
                    max_bytes=max_file_bytes):
                continue
            total_bytes += len(data)
            dest.parent.mkdir(parents=True, exist_ok=True)

            try:
                dest.write_bytes(data)
                extracted += 1
            except Exception as e:
                print(f"[FOLDER-UPLOAD] Error writing {dest}: {e}")

        print(f"[FOLDER-UPLOAD] Uploaded {extracted} files to {safe_root}")
        return {"success": True, "folder": safe_root, "count": extracted}

    # -----------------------------------------------------------------------------
    # 21.5.8e — View Document Inline (for Data Admin)
    # -----------------------------------------------------------------------------
    @app.get("/api/admin/view-doc")
    async def view_doc(path: str, _: None = Depends(require_admin)):
        safe_path = _safe_document_path(path)
        if not safe_path.exists() or not safe_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        import mimetypes as _mimetypes
        media_type, _ = _mimetypes.guess_type(str(safe_path))

        # Use content_disposition_type="inline" to force browser render (FIXED)
        return FileResponse(
            str(safe_path),
            media_type=media_type or "application/octet-stream",
            content_disposition_type="inline"
        )

    # -----------------------------------------------------------------------------
    # 21.5.9 — Admin/WS health endpoints (outside the Flet mount)
    # -----------------------------------------------------------------------------
    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "database_ready": bool(AppState.db_ready), "flet_mount": "/admin", "websocket": "/admin/ws"}

    @app.get("/admin/health")
    async def admin_health():
        return {"ok": True, "database_ready": bool(AppState.db_ready), "websocket": "/admin/ws"}

    # -----------------------------------------------------------------------------
    # 21.5.10 — Mount Flet admin at /admin
    # -----------------------------------------------------------------------------
    admin_app = flet_fastapi.app(flet_main, assets_dir=flet_assets_dir)
    app.mount("/admin", admin_app)
    _boot_log(f"Mounted Flet admin at /admin (assets_dir={flet_assets_dir})")

    # -----------------------------------------------------------------------------
    # 21.5.11 — Mount /static
    # -----------------------------------------------------------------------------
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    _boot_log("Mounted /static for logo + assets")

    # -----------------------------------------------------------------------------
    # 21.5.12 — Root route "/"
    # -----------------------------------------------------------------------------
    @app.get("/")
    async def root():
        if os.path.exists(index_html):
            return FileResponse(
                index_html, media_type="text/html",
                headers={
                    "Cache-Control": "no-store, no-cache, "
                                     "must-revalidate, max-age=0",
                    "Pragma": "no-cache", "Expires": "0",
                })
        return RedirectResponse(url="/admin")

    # -----------------------------------------------------------------------------
    # 21.5.13 — /robots.txt  (BONUS - helps search engines, deters bots)
    # -----------------------------------------------------------------------------
    @app.get("/robots.txt")
    async def robots_txt():
        """
        Serves static/robots.txt if it exists.
        Falls back to a safe default that disallows sensitive paths.
        """
        robots_path = os.path.join(static_dir, "robots.txt")
        if os.path.exists(robots_path):
            return FileResponse(
                robots_path,
                media_type="text/plain",
                headers={"Cache-Control": "public, max-age=86400"})

        default_robots = (
            "User-agent: *\n"
            "Disallow: /admin\n"
            "Disallow: /api/admin\n"
            "Disallow: /traveler\n"
            "Disallow: /traveler-doc-upload\n"
            "Disallow: /gallery-upload\n"
            "Disallow: /download\n"
            "Allow: /\n"
        )
        return Response(
            content=default_robots,
            media_type="text/plain",
            headers={"Cache-Control": "public, max-age=86400"})

    _boot_log("robots.txt route registered")

    # -----------------------------------------------------------------------------
    # 21.5.14 -- /sitemap.xml  (embedded -- no external file needed)
    # -----------------------------------------------------------------------------
    @app.get("/sitemap.xml")
    async def sitemap_xml():
        sitemap_content = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>https://alhudhahaj.work/</loc>
        <changefreq>weekly</changefreq>
        <priority>1.0</priority>
    </url>
    <url>
        <loc>https://alhudhahaj.work/traveler</loc>
        <changefreq>monthly</changefreq>
        <priority>0.5</priority>
    </url>
</urlset>
"""
        return Response(
            content=sitemap_content,
            media_type="application/xml",
            headers={"Cache-Control": "public, max-age=86400"})

    _boot_log("sitemap.xml route registered")

    return app


# =================================================================================
# 21.6 — ENTRY POINT
# =================================================================================
base_path = get_app_base_path()

static_dir = os.path.join(base_path, "static")
os.makedirs(static_dir, exist_ok=True)
os.makedirs(os.path.join(static_dir, "downloads"), exist_ok=True)
os.makedirs(os.path.join(base_path, "data"), exist_ok=True)
os.makedirs(os.path.join(base_path, "flet_assets", "icons"), exist_ok=True)

_boot_log(f"Launching — host={APP_HOST} port={APP_PORT} platform={PLATFORM}")

print("=" * 66, flush=True)
print("  Alhudha Haj Travel System — Web Edition", flush=True)
print(f"  Platform       : {PLATFORM}", flush=True)
print(f"  Base path      : {base_path}", flush=True)
print(f"  Data dir       : {os.path.join(base_path, 'data')}", flush=True)
print(f"  Static dir     : {static_dir}", flush=True)
print(f"  Host           : {APP_HOST}", flush=True)
print(f"  Port           : {APP_PORT}", flush=True)
print(f"  Started        : "
      f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
if os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
    print(f"  Volume         : "
          f"{os.getenv('RAILWAY_VOLUME_MOUNT_PATH')}", flush=True)
print(f"  Patch          : "
      f"{'installed' if _PATCH_INSTALLED else 'DISABLED (Flet 1.0.4 native)'}",
      flush=True)
print(f"  Security       : "
      f"{'ENABLED' if _SECURITY_AVAILABLE else 'DISABLED (fallback)'}",
      flush=True)
print(f"  Scanner block  : ACTIVE", flush=True)
print(f"  robots.txt     : ACTIVE", flush=True)
print(f"  Front page     : http://{APP_HOST}:{APP_PORT}/", flush=True)
print(f"  Admin app      : http://{APP_HOST}:{APP_PORT}/admin", flush=True)
print(f"  Traveler app   : http://{APP_HOST}:{APP_PORT}/traveler", flush=True)
print("=" * 66, flush=True)

_ensure_documents_symlink()
_seed_volume_if_empty(base_path)
_init_db()
_install_signal_handlers()

app = _build_app()


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=APP_HOST,
        port=APP_PORT,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "*"),
        ws_ping_interval=20.0,
        ws_ping_timeout=20.0,
    )
