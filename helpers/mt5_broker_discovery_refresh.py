"""
Admin-only MT5 broker/server discovery refresh via Windows UI automation.

Launches a single terminal process, scopes automation to that PID only, runs the
Open an Account -> Find your company flow, and records optional file diffs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

OPEN_ACCOUNT_DIALOG_TITLE = "Open an Account"
COMPANY_SEARCH_PLACEHOLDER = (
    "add new company like 'CompanyName' or address 'company.com'"
)
FIND_COMPANY_BUTTON_TEXT = "Find your company"
DEFAULT_BROKER_SEARCH_TERM = "Exness"
DEFAULT_DISCOVERY_WAIT_SECONDS = 15

# Characters that pywinauto's send_keys / type_keys treat as control sequences.
_SEND_KEYS_SPECIAL = re.compile(r"([{}()+^%~])")


def _escape_send_keys_text(text: str) -> str:
    """Wrap each send_keys special character in braces so it is typed literally."""
    return _SEND_KEYS_SPECIAL.sub(r"{\1}", text)

IGNORED_FILE_PATTERNS = (
    re.compile(r"(^|[\\/])logs([\\/]|$)", re.IGNORECASE),
    re.compile(r"(^|[\\/])history([\\/]|$)", re.IGNORECASE),
    re.compile(r"(^|[\\/])ticks([\\/]|$)", re.IGNORECASE),
    re.compile(r"(^|[\\/])temp([\\/]|$)", re.IGNORECASE),
    re.compile(r"\.tmp$", re.IGNORECASE),
    re.compile(r"(^|[\\/])screenshots([\\/]|$)", re.IGNORECASE),
    re.compile(r"\.log$", re.IGNORECASE),
)

USEFUL_FILE_HINTS = (
    "servers.dat",
    "config",
    "cache",
    "bases",
    "origin.txt",
)


@dataclass
class FileChange:
    path: str
    change_type: str
    before_hash: str | None = None
    after_hash: str | None = None
    size_delta: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RefreshResult:
    success: bool = False
    attempted: bool = False
    dry_run: bool = False
    broker_search_term: str = DEFAULT_BROKER_SEARCH_TERM
    terminal_path: str | None = None
    terminal_data_dir: str | None = None
    pid: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    failed_step: str | None = None
    error_message: str | None = None
    window_titles_seen: list[str] = field(default_factory=list)
    screenshot_path: str | None = None
    files_changed: list[FileChange] = field(default_factory=list)
    queue_name: str | None = None
    vm_id: str | None = None
    vm_name: str | None = None
    worker_hostname: str | None = None
    job_id: str | None = None
    mt5_account_id: int | None = None
    admin_user_id: int | None = None
    dialog_already_open: bool | None = None
    dialog_controls_debug: list[dict] = field(default_factory=list)
    search_input_strategy: str | None = None
    dialog_rect: dict | None = None
    search_input_help_text: str | None = None
    search_input_rect: dict | None = None
    search_input_keyboard_focusable: bool | None = None
    search_input_verified: bool | None = None
    search_input_value_after_type: str | None = None
    search_button_strategy: str | None = None
    meaningful_cache_changed: bool | None = None
    success_uncertain: bool = False
    open_dialog_strategy: str | None = None
    file_menu_found: bool | None = None
    open_account_menu_item_found: bool | None = None
    open_account_menu_item_access_key: str | None = None
    open_account_menu_item_invoke_available: bool | None = None
    window_titles_before_open: list[str] = field(default_factory=list)
    window_titles_after_open: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["files_changed"] = [
            change.to_dict() if isinstance(change, FileChange) else change
            for change in self.files_changed
        ]
        return payload


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def resolve_terminal_data_dir(
    terminal_path: str,
    *,
    appdata_hash: str | None = None,
) -> str | None:
    from celery_workers.mt5_setup_tasks import (
        APPDATA_TERMINAL_PATH,
        _find_base_appdata,
        _resolve_cleanup_appdata_folder,
    )

    normalized_terminal = str(terminal_path or "").strip()
    if not normalized_terminal:
        return None

    terminal_dir = os.path.dirname(normalized_terminal)
    folder = _resolve_cleanup_appdata_folder(terminal_dir, appdata_hash or "")
    if folder and os.path.isdir(folder):
        return folder

    folder = _find_base_appdata(terminal_dir)
    if folder and os.path.isdir(folder):
        return folder

    if appdata_hash:
        candidate = os.path.join(APPDATA_TERMINAL_PATH, str(appdata_hash).strip().upper())
        if os.path.isdir(candidate):
            return candidate
    return None


def _should_ignore_relative_path(relative_path: str) -> bool:
    normalized = relative_path.replace("\\", "/")
    return any(pattern.search(normalized) for pattern in IGNORED_FILE_PATTERNS)


def _file_fingerprint(path: Path) -> dict[str, Any]:
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "size": int(stat.st_size),
        "mtime": float(stat.st_mtime),
        "hash": digest.hexdigest(),
    }


def snapshot_terminal_data_dir(data_dir: str | None) -> dict[str, dict[str, Any]]:
    if not data_dir or not os.path.isdir(data_dir):
        return {}

    root = Path(data_dir)
    snapshot: dict[str, dict[str, Any]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if _should_ignore_relative_path(relative):
            continue
        try:
            snapshot[relative] = _file_fingerprint(path)
        except OSError:
            continue
    return snapshot


def diff_terminal_snapshots(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> list[FileChange]:
    changes: list[FileChange] = []
    all_paths = sorted(set(before) | set(after))
    for relative in all_paths:
        before_row = before.get(relative)
        after_row = after.get(relative)
        if before_row is None and after_row is not None:
            changes.append(
                FileChange(
                    path=relative,
                    change_type="added",
                    before_hash=None,
                    after_hash=after_row.get("hash"),
                    size_delta=int(after_row.get("size") or 0),
                )
            )
            continue
        if before_row is not None and after_row is None:
            changes.append(
                FileChange(
                    path=relative,
                    change_type="removed",
                    before_hash=before_row.get("hash"),
                    after_hash=None,
                    size_delta=-int(before_row.get("size") or 0),
                )
            )
            continue
        if before_row and after_row and before_row.get("hash") != after_row.get("hash"):
            changes.append(
                FileChange(
                    path=relative,
                    change_type="modified",
                    before_hash=before_row.get("hash"),
                    after_hash=after_row.get("hash"),
                    size_delta=int(after_row.get("size") or 0) - int(before_row.get("size") or 0),
                )
            )
    useful = [
        change
        for change in changes
        if any(hint in change.path.lower() for hint in USEFUL_FILE_HINTS)
        or change.path.lower().endswith(".dat")
    ]
    return useful or changes


def _collect_window_titles_for_pid(pid: int) -> list[str]:
    titles: list[str] = []
    try:
        import psutil
    except ImportError:
        return titles

    try:
        process = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return titles

    def _callback(hwnd, _):
        try:
            import win32gui
            import win32process
        except ImportError:
            return False
        _, window_pid = win32process.GetWindowThreadProcessId(hwnd)
        if window_pid != pid:
            return True
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if title:
            titles.append(title)
        return True

    try:
        import win32gui

        win32gui.EnumWindows(_callback, None)
    except Exception:
        return titles
    return sorted(set(titles))


def _default_screenshot_dir() -> Path:
    base = os.getenv("FXJ_WORKER_LOG_DIR", "").strip()
    if not base:
        base = os.path.join(os.getcwd(), "worker_debug")
    return Path(base) / "broker_refresh_screenshots"


def _capture_pid_screenshot(pid: int, *, failed_step: str) -> str | None:
    titles = _collect_window_titles_for_pid(pid)
    if not titles:
        return None
    screenshot_dir = _default_screenshot_dir()
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_path = screenshot_dir / f"broker_refresh_{pid}_{failed_step}_{stamp}.png"
    try:
        from PIL import ImageGrab
    except ImportError:
        return None
    try:
        image = ImageGrab.grab(all_screens=True)
        image.save(output_path)
        return str(output_path)
    except Exception as exc:
        logger.warning("broker refresh screenshot failed pid=%s error=%s", pid, exc)
        return None


def _terminate_pid(pid: int | None, *, terminal_path: str | None = None) -> None:
    if pid is None:
        return
    try:
        import psutil

        proc = psutil.Process(pid)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except psutil.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except Exception:
        if terminal_path:
            from celery_workers.mt5_setup_tasks import _terminate_mt5_processes

            _terminate_mt5_processes(terminal_path)


def _launch_terminal_process(terminal_path: str) -> int:
    normalized = os.path.abspath(terminal_path)
    if not os.path.isfile(normalized):
        raise FileNotFoundError(f"terminal executable not found: {normalized}")
    creationflags = 0
    if os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [normalized],
        cwd=os.path.dirname(normalized) or None,
        creationflags=creationflags,
    )
    return int(process.pid)


def _wait_for_pid_window(pid: int, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        titles = _collect_window_titles_for_pid(pid)
        if titles:
            return
        time.sleep(0.5)
    raise TimeoutError("main MT5 window did not appear for launched PID")


def _connect_application_for_pid(pid: int):
    from pywinauto import Application

    return Application(backend="uia").connect(process=pid, timeout=20)


def _window_looks_like_open_account_dialog(window) -> bool:
    """
    Return True if the window contains controls typical of the Open an Account dialog.
    Used as a content-based fallback when the window title does not match exactly.
    """
    indicators = (
        {"title": FIND_COMPANY_BUTTON_TEXT, "control_type": "Button"},
        {"title": "Find Your Company", "control_type": "Button"},
        {"title_re": r"(?i)find your company", "control_type": "Button"},
        {"title_re": r"(?i)list of companies"},
        {"title_re": r"(?i)select a company"},
        {"title": COMPANY_SEARCH_PLACEHOLDER},
        {"title_re": r"(?i)add new company", "control_type": "Edit"},
    )
    for kwargs in indicators:
        try:
            if window.child_window(**kwargs).exists(timeout=0.3):
                return True
        except Exception:
            continue
    return False


def _find_open_account_dialog(app, pid: int):
    """
    Return a pywinauto window handle for the Open an Account dialog owned by pid,
    or None if not found. Matches by title first, then by dialog content.
    """
    titles = _collect_window_titles_for_pid(pid)

    # Pass 1: title contains "Open an Account"
    for title in titles:
        if OPEN_ACCOUNT_DIALOG_TITLE.casefold() in title.casefold():
            try:
                win = app.window(title_re=re.escape(title))
                if win.exists(timeout=0.5):
                    logger.debug(
                        "broker refresh: dialog matched by title '%s' pid=%s", title, pid
                    )
                    return win
            except Exception:
                pass

    # Pass 2: pywinauto regex fallback (catches partial-title edge cases)
    try:
        win = app.window(title_re=f".*{re.escape(OPEN_ACCOUNT_DIALOG_TITLE)}.*")
        if win.exists(timeout=0.5):
            return win
    except Exception:
        pass

    # Pass 3: content-based detection — look for "Find your company" button etc.
    for title in titles:
        if not title:
            continue
        try:
            win = app.window(title_re=f".*{re.escape(title)}.*")
            if not win.exists(timeout=0.3):
                continue
            if _window_looks_like_open_account_dialog(win):
                logger.debug(
                    "broker refresh: dialog matched by content in window '%s' pid=%s", title, pid
                )
                return win
        except Exception:
            continue

    return None


@dataclass
class _OpenDialogResult:
    """Carries the dialog handle plus all open-dialog debug metadata."""
    dialog: Any
    already_open: bool
    strategy: str
    file_menu_found: bool | None = None
    open_account_item_found: bool | None = None
    open_account_item_access_key: str | None = None
    open_account_item_invoke_available: bool | None = None
    titles_before: list[str] = field(default_factory=list)
    titles_after: list[str] = field(default_factory=list)


def _find_pid_main_window(app, pid: int):
    """
    Return the MT5 main window from among the PID-owned top-level windows.

    Uses ``_collect_window_titles_for_pid`` (win32gui-based, PID-filtered) to
    get the candidate titles, then resolves each title through *app* (already
    connected to *pid* only).  Skips the Open an Account dialog and any
    invisible windows.  Falls back to ``app.windows()`` if title enumeration
    yields nothing.
    """
    for title in _collect_window_titles_for_pid(pid):
        if not title:
            continue
        if OPEN_ACCOUNT_DIALOG_TITLE.casefold() in title.casefold():
            continue
        try:
            win = app.window(title_re=re.escape(title))
            if win.exists(timeout=0.3):
                return win
        except Exception:
            continue

    # Fallback: iterate app.windows() — already scoped to the connected PID.
    try:
        for win in app.windows():
            try:
                if not win.is_visible():
                    continue
                title = (win.window_text() or "").strip()
                if OPEN_ACCOUNT_DIALOG_TITLE.casefold() not in title.casefold():
                    return win
            except Exception:
                continue
    except Exception:
        pass

    return None


def _probe_open_account_menu_item(main_window):
    """
    Probe for the Open an Account MenuItem inside *main_window* without
    clicking anything.

    Returns ``(file_menu_found, menu_item, access_key, invoke_available)``.
    *menu_item* is a pywinauto wrapper or None.  *invoke_available* is True
    when the UIA InvokePattern was detected on the element.

    The item is searched two ways:
    1. Direct descendant search — UIA exposes menu items in the tree even
       when the File menu is collapsed (confirmed by Accessibility Insights).
    2. Via the "File" Menu child — used when the direct search fails.
    """
    file_menu_found: bool = False
    menu_item = None
    access_key: str | None = None
    invoke_available: bool = False

    # Helper: check InvokePattern availability without invoking.
    def _check_invoke(ctrl) -> bool:
        for _fn in (
            lambda: (ctrl.iface_invoke, True)[1],
            lambda: bool(ctrl.element_info.element.GetCurrentPattern(10000)),
        ):
            try:
                return bool(_fn())
            except Exception:
                continue
        return False

    def _read_access_key(ctrl) -> str | None:
        for _fn in (
            lambda: (ctrl.element_info.element.CurrentAccessKey or "").strip() or None,
            lambda: (ctrl.element_info.access_key or "").strip() or None,
        ):
            try:
                return _fn()
            except Exception:
                continue
        return None

    # Pass 1: direct descendant search (works for UIA-exposed menu items)
    for name in ("Open an Account", "Open An Account"):
        try:
            candidate = main_window.child_window(title=name, control_type="MenuItem")
            if candidate.exists(timeout=1):
                menu_item = candidate
                access_key = _read_access_key(candidate)
                invoke_available = _check_invoke(candidate)
                # Best-effort check for File menu
                try:
                    file_menu_found = main_window.child_window(
                        title="File", control_type="Menu"
                    ).exists(timeout=0.3)
                except Exception:
                    pass
                return file_menu_found, menu_item, access_key, invoke_available
        except Exception:
            continue

    # Pass 2: via File menu
    for file_label in ("File", "&File"):
        try:
            fm = main_window.child_window(title=file_label, control_type="Menu")
            if not fm.exists(timeout=0.5):
                continue
            file_menu_found = True
            for name in ("Open an Account", "Open An Account"):
                try:
                    candidate = fm.child_window(title=name, control_type="MenuItem")
                    if candidate.exists(timeout=0.5):
                        menu_item = candidate
                        access_key = _read_access_key(candidate)
                        invoke_available = _check_invoke(candidate)
                        return file_menu_found, menu_item, access_key, invoke_available
                except Exception:
                    continue
        except Exception:
            continue

    return file_menu_found, menu_item, access_key, invoke_available


def _open_account_dialog_from_main(
    app, pid: int, *, timeout_seconds: float
) -> _OpenDialogResult:
    """
    Return an ``_OpenDialogResult`` carrying the dialog handle and open-dialog
    debug metadata.

    PID contract:
    * *app* is ``Application(backend="uia").connect(process=pid)`` — all window
      lookups go through this object, never through a global Desktop() search.
    * ``_collect_window_titles_for_pid`` uses win32gui with a PID filter.
    * ``_find_pid_main_window`` returns only a window reachable through *app*.

    Opening priority:
    1. Dialog already present (immediate + auto-popup wait).
    2. UIA MenuItem ``invoke()`` / ``click_input()`` on the accessible
       "Open an Account" menu item (InvokePattern confirmed by Accessibility
       Insights).
    3. Keyboard ``Alt+F, A`` — "A" is the confirmed AccessKey for the item.
    4. Bounding-rect click on the menu item (screen coords from UIA; not
       guessed — only used when the item rect was obtained in step 2).
    """
    titles_before = _collect_window_titles_for_pid(pid)

    # ── Phase 1: immediate check ──────────────────────────────────────────────
    dialog = _find_open_account_dialog(app, pid)
    if dialog is not None:
        logger.debug("broker refresh: dialog was already open pid=%s", pid)
        return _OpenDialogResult(
            dialog=dialog,
            already_open=True,
            strategy="already_open",
            titles_before=titles_before,
            titles_after=titles_before,
        )

    # ── Phase 2: short wait for auto-popup ───────────────────────────────────
    early_deadline = time.monotonic() + min(timeout_seconds * 0.15, 5)
    while time.monotonic() < early_deadline:
        dialog = _find_open_account_dialog(app, pid)
        if dialog is not None:
            logger.debug("broker refresh: dialog appeared automatically pid=%s", pid)
            return _OpenDialogResult(
                dialog=dialog,
                already_open=True,
                strategy="already_open",
                titles_before=titles_before,
                titles_after=_collect_window_titles_for_pid(pid),
            )
        time.sleep(0.4)

    # ── Phase 3: active UI attempts ───────────────────────────────────────────
    # Find the MT5 main window through the PID-scoped app object.
    main_window = _find_pid_main_window(app, pid)

    file_menu_found: bool | None = None
    item_found: bool | None = None
    item_access_key: str | None = None
    item_invoke_available: bool | None = None
    menu_item = None
    last_strategy: str = "failed"

    if main_window is not None:
        # Probe: enumerate File menu / menu item (does NOT click anything).
        file_menu_found, menu_item, item_access_key, item_invoke_available = (
            _probe_open_account_menu_item(main_window)
        )
        item_found = menu_item is not None

        def _make_result(strategy: str) -> _OpenDialogResult:
            return _OpenDialogResult(
                dialog=_find_open_account_dialog(app, pid),
                already_open=False,
                strategy=strategy,
                file_menu_found=file_menu_found,
                open_account_item_found=item_found,
                open_account_item_access_key=item_access_key,
                open_account_item_invoke_available=item_invoke_available,
                titles_before=titles_before,
                titles_after=_collect_window_titles_for_pid(pid),
            )

        # Strategy A: UIA MenuItem invoke / click_input
        if menu_item is not None:
            last_strategy = "uia_menu_item_invoke"
            invoked = False
            try:
                menu_item.invoke()
                invoked = True
            except Exception:
                try:
                    menu_item.click_input()
                    invoked = True
                except Exception:
                    pass
            if invoked:
                time.sleep(0.6)
                if _find_open_account_dialog(app, pid) is not None:
                    logger.debug(
                        "broker refresh: opened dialog via UIA MenuItem invoke pid=%s", pid
                    )
                    return _make_result("uia_menu_item_invoke")

        # Strategy B: keyboard Alt+F, A  (AccessKey confirmed by Accessibility Insights)
        last_strategy = "keyboard_alt_f_a"
        try:
            main_window.set_focus()
            from pywinauto.keyboard import send_keys
            send_keys("%f")      # Alt+F opens File menu
            time.sleep(0.35)
            send_keys("a")       # access key "a" → Open an Account
            time.sleep(0.6)
            if _find_open_account_dialog(app, pid) is not None:
                logger.debug(
                    "broker refresh: opened dialog via keyboard Alt+F,A pid=%s", pid
                )
                return _make_result("keyboard_alt_f_a")
        except Exception as exc:
            logger.debug("broker refresh: keyboard Alt+F,A failed: %s", exc)

        # Strategy C: bounding-rect click on the menu item (only if rect is
        # available from the UIA probe — not a guessed coordinate).
        if menu_item is not None:
            last_strategy = "menu_item_rect_click"
            try:
                rect = menu_item.rectangle()
                cx = int((rect.left + rect.right) / 2)
                cy = int((rect.top + rect.bottom) / 2)
                from pywinauto.mouse import click as _mouse_click
                _mouse_click(button="left", coords=(cx, cy))
                time.sleep(0.6)
                if _find_open_account_dialog(app, pid) is not None:
                    logger.debug(
                        "broker refresh: opened dialog via menu item rect click pid=%s", pid
                    )
                    return _make_result("menu_item_rect_click")
            except Exception as exc:
                logger.debug("broker refresh: menu rect click failed: %s", exc)

    # ── Phase 4: last-chance re-check ─────────────────────────────────────────
    late_deadline = time.monotonic() + min(timeout_seconds * 0.2, 8)
    while time.monotonic() < late_deadline:
        dialog = _find_open_account_dialog(app, pid)
        if dialog is not None:
            return _OpenDialogResult(
                dialog=dialog,
                already_open=False,
                strategy=last_strategy,
                file_menu_found=file_menu_found,
                open_account_item_found=item_found,
                open_account_item_access_key=item_access_key,
                open_account_item_invoke_available=item_invoke_available,
                titles_before=titles_before,
                titles_after=_collect_window_titles_for_pid(pid),
            )
        time.sleep(0.5)

    titles_seen = _collect_window_titles_for_pid(pid)
    logger.warning(
        "broker refresh: Open an Account dialog not found pid=%s "
        "file_menu_found=%s item_found=%s titles=%s",
        pid, file_menu_found, item_found, titles_seen,
    )
    raise RuntimeError(
        f"could not open Open an Account dialog for launched PID {pid}. "
        f"file_menu_found={file_menu_found} item_found={item_found} "
        f"Window titles seen: {titles_seen}"
    )


def _collect_dialog_controls_debug(dialog) -> list[dict]:
    """Enumerate controls in the dialog for failure diagnostics (capped at 60)."""
    controls: list[dict] = []
    try:
        for control in dialog.descendants():
            try:
                entry: dict[str, Any] = {"name": _control_label(control)}
                try:
                    entry["control_type"] = control.friendly_class_name()
                except Exception:
                    pass
                try:
                    entry["enabled"] = control.is_enabled()
                except Exception:
                    pass
                try:
                    entry["visible"] = control.is_visible()
                except Exception:
                    pass
                controls.append(entry)
                if len(controls) >= 60:
                    break
            except Exception:
                continue
    except Exception:
        pass
    return controls


def _get_dialog_rect(dialog) -> dict | None:
    """Return a dict with left/top/width/height for the dialog, or None on failure."""
    try:
        rect = dialog.rectangle()
        return {
            "left": int(rect.left),
            "top": int(rect.top),
            "width": int(rect.width()),
            "height": int(rect.height()),
        }
    except Exception:
        return None


def _click_dialog_relative(dialog, rx: float, ry: float) -> None:
    """
    Click inside the dialog at a position expressed as fractions of its width/height.
    Uses dialog.click_input(coords=...) which pywinauto interprets relative to the
    control's client-area top-left, so this is PID-scoped and safe.
    """
    rect = dialog.rectangle()
    x = int(rx * rect.width())
    y = int(ry * rect.height())
    dialog.click_input(coords=(x, y))


def _fill_search_via_coordinates(dialog, term: str) -> None:
    """
    Coordinate-based search-input fallback when UIA cannot expose the Edit control.

    Based on the observed MT5 Open an Account dialog layout the search input sits at
    roughly 37 % across / 22 % down the dialog rectangle.  All coordinates are
    relative to the dialog, never the screen.
    """
    from pywinauto.keyboard import send_keys

    escaped = _escape_send_keys_text(term)
    try:
        dialog.set_focus()
    except Exception:
        pass
    _click_dialog_relative(dialog, 0.37, 0.22)
    time.sleep(0.25)
    send_keys("^a{BACKSPACE}")
    time.sleep(0.05)
    send_keys(escaped)
    time.sleep(0.1)
    logger.debug(
        "broker refresh: typed '%s' via coordinate fallback at (0.37, 0.22)", term
    )


def _get_help_text(control) -> str:
    """Return the UIA HelpText property value, or empty string if unavailable."""
    for _fn in (
        lambda: control.element_info.help_text,
        lambda: control.element_info.element.CurrentHelpText,
    ):
        try:
            val = _fn()
            if val:
                return str(val).strip()
        except Exception:
            continue
    return ""


def _is_keyboard_focusable(control) -> bool | None:
    """Return the UIA IsKeyboardFocusable property, or None if unavailable."""
    for _fn in (
        lambda: bool(control.element_info.is_keyboard_focusable),
        lambda: bool(control.element_info.element.CurrentIsKeyboardFocusable),
    ):
        try:
            return _fn()
        except Exception:
            continue
    return None


def _is_usable_edit(ctrl) -> bool:
    """Return True when the control exists, is visible, and is enabled (best-effort)."""
    try:
        if not ctrl.exists(timeout=0):
            return False
    except Exception:
        pass
    try:
        if not ctrl.is_visible():
            return False
    except Exception:
        pass
    try:
        if not ctrl.is_enabled():
            return False
    except Exception:
        pass
    return True


def _get_control_rect(control) -> dict | None:
    """Return {left, top, width, height} for *control*, or None on failure."""
    try:
        rect = control.rectangle()
        return {
            "left": int(rect.left),
            "top": int(rect.top),
            "width": int(rect.width()),
            "height": int(rect.height()),
        }
    except Exception:
        return None


def _control_label(control) -> str:
    try:
        text = (control.window_text() or "").strip()
        if text:
            return text
    except Exception:
        pass
    try:
        name = (control.element_info.name or "").strip()
        if name:
            return name
    except Exception:
        pass
    return ""


def _company_search_label_score(label: str) -> int:
    normalized = str(label or "").strip().casefold()
    if not normalized:
        # Unnamed edit controls are common once the placeholder collapses on focus.
        return 5
    if normalized == COMPANY_SEARCH_PLACEHOLDER.casefold():
        return 100
    if "add new company" in normalized:
        return 85
    if "companyname" in normalized or "company.com" in normalized:
        return 75
    if "company" in normalized and ("address" in normalized or " like " in f" {normalized} "):
        return 70
    if "company" in normalized:
        return 35
    return 0


def _iter_search_field_candidates(dialog):
    for control_type in ("Edit", "ComboBox"):
        try:
            for control in dialog.descendants(control_type=control_type):
                try:
                    if control.exists(timeout=0):
                        yield control
                except Exception:
                    continue
        except Exception:
            continue


def _find_company_search_input(dialog) -> tuple[Any | None, str | None]:
    """
    Locate the company search Edit inside the Open an Account dialog.

    Returns ``(control, strategy)`` where *strategy* is one of:

    * ``"helptext_edit"``      — found via UIA HelpText keyword match
    * ``"first_visible_edit"`` — found as the first visible, enabled Edit
    * ``(None, None)``         — not found; caller should use coordinate fallback

    The MT5 Open an Account dialog exposes the search input as an Edit with a
    *blank Name* but a descriptive HelpText
    ``"add new company like 'CompanyName' or address 'company.com'"``.
    Title/Name-based UIA searches always fail for this control; HelpText is
    the primary discriminator.  ``friendly_class_name`` is checked manually
    after ``dialog.descendants()`` to avoid relying on pywinauto's control-type
    filter, which has been observed to return empty results in some backends.
    """
    _HT_KEYWORDS = ("add new company", "companyname", "company.com")

    try:
        all_descendants = list(dialog.descendants())
    except Exception:
        all_descendants = []

    edit_controls: list[Any] = []
    for ctrl in all_descendants:
        try:
            if ctrl.friendly_class_name() in ("Edit", "ComboBox"):
                edit_controls.append(ctrl)
        except Exception:
            continue

    # Pass 1: HelpText keyword match — primary discriminator for MT5 search input.
    for ctrl in edit_controls:
        try:
            ht = _get_help_text(ctrl).casefold()
            if any(kw in ht for kw in _HT_KEYWORDS) and _is_usable_edit(ctrl):
                logger.debug(
                    "broker refresh: search input found via HelpText '%s'", ht[:60]
                )
                return ctrl, "helptext_edit"
        except Exception:
            continue

    # Pass 2: first visible enabled Edit — the dialog has only one text input,
    # so the first match is the search field.
    for ctrl in edit_controls:
        try:
            if _is_usable_edit(ctrl):
                logger.debug("broker refresh: search input found as first visible Edit")
                return ctrl, "first_visible_edit"
        except Exception:
            continue

    return None, None


def _fill_company_search_input(search_input, term: str) -> tuple[bool, str | None]:
    """
    Focus the search input and fill it with *term*.

    Returns ``(verified, value_after_type)``.

    Strategy (in order):
    1. ``set_focus()`` then ``set_edit_text()`` via UIA ValuePattern — safest
       (no special-character escaping, no foreground dependency).
    2. If that fails, click, Ctrl+A/Backspace, then ``type_keys()`` with
       special characters escaped.

    After filling, attempt to read back the value via ValuePattern, then
    window_text, then legacy properties.
    """
    term = str(term or "").strip()
    if not term:
        raise ValueError("broker search term is required")

    try:
        search_input.wait("visible", timeout=5)
    except Exception:
        pass

    # Physical click so the control — not the dialog frame — owns keyboard focus.
    try:
        search_input.click_input()
    except Exception:
        search_input.set_focus()

    time.sleep(0.25)

    # Preferred: UIA ValuePattern set — works regardless of foreground window.
    try:
        search_input.set_edit_text(term)
        verified, value_after = _verify_search_input_value(search_input, term)
        return verified, value_after
    except Exception:
        logger.debug(
            "broker refresh: set_edit_text failed, falling back to type_keys",
            exc_info=True,
        )

    # Fallback: physical click + clear + type_keys with escaped text.
    try:
        search_input.click_input()
    except Exception:
        search_input.set_focus()
    try:
        search_input.type_keys("^a{BACKSPACE}", set_foreground=True)
    except Exception:
        pass
    escaped = _escape_send_keys_text(term)
    search_input.type_keys(escaped, with_spaces=True, set_foreground=True)
    verified, value_after = _verify_search_input_value(search_input, term)
    return verified, value_after


def _verify_search_input_value(search_input, expected: str) -> tuple[bool, str]:
    """
    Try to read the current value of the search input.

    Attempts three sources in order: ValuePattern (``get_value``), window_text,
    legacy properties.  Returns ``(verified, value)`` where *verified* is True
    when *expected* is found inside *value*.
    """
    try:
        current = ""
        try:
            current = search_input.get_value() or ""
        except Exception:
            pass
        if not current:
            try:
                current = search_input.window_text() or ""
            except Exception:
                pass
        if not current:
            try:
                current = search_input.legacy_properties().get("Value", "") or ""
            except Exception:
                pass

        if expected.lower() in current.lower():
            logger.debug("broker refresh: search field verified, value='%s'", current)
            return True, current
        else:
            logger.warning(
                "broker refresh: search field value '%s' does not contain expected '%s'",
                current,
                expected,
            )
            return False, current
    except Exception:
        return False, ""


def _click_find_company(dialog, *, search_input=None) -> str:
    """
    Click the Find your company button.  Returns a strategy label string.

    Priority order:
    1. ``"uia_button"``              — UIA Button by name (most reliable;
                                       Accessibility Insights confirms the button
                                       has Name = "Find your company").
    2. ``"relative_coordinate_button"`` — dialog-relative click at (0.88, 0.22).
    3. ``"keyboard_tab_enter"``      — Tab+Enter; only when *search_input* is not
                                       None (UIA edit was found and is likely
                                       still focused).

    Raises RuntimeError if all three strategies fail.
    """
    # 1. UIA button
    for label in (FIND_COMPANY_BUTTON_TEXT, "Find Your Company"):
        try:
            button = dialog.child_window(title=label, control_type="Button")
            if button.exists(timeout=1):
                button.click_input()
                logger.debug("broker refresh: Find your company clicked via UIA button")
                return "uia_button"
        except Exception:
            continue

    # 2. Coordinate fallback
    try:
        _click_dialog_relative(dialog, 0.88, 0.22)
        logger.debug(
            "broker refresh: Find your company clicked via relative coordinates (0.88, 0.22)"
        )
        return "relative_coordinate_button"
    except Exception as coord_exc:
        logger.debug("broker refresh: coordinate button click failed: %s", coord_exc)

    # 3. Tab+Enter — only when UIA search input was found (still likely focused)
    if search_input is not None:
        try:
            from pywinauto.keyboard import send_keys
            dialog.set_focus()
            send_keys("{TAB}{ENTER}")
            logger.debug("broker refresh: Find your company submitted via Tab+Enter")
            return "keyboard_tab_enter"
        except Exception:
            pass

    raise RuntimeError(
        "Find your company: UIA button, coordinate, and keyboard fallbacks all failed"
    )


def _is_meaningful_cache_change(files_changed: list) -> bool:
    """
    Return True when *files_changed* contains at least one path that is not
    ``config/terminal.ini``.

    MT5 always rewrites ``config/terminal.ini`` during a session regardless of
    whether broker discovery succeeded, so a diff limited only to that file is
    not evidence of a successful cache update.
    """
    for fc in files_changed:
        if hasattr(fc, "path"):
            path = fc.path
        elif isinstance(fc, dict):
            path = fc.get("path", "")
        else:
            path = str(fc)
        path_norm = path.replace("\\", "/").lower()
        if "config/terminal.ini" not in path_norm:
            return True
    return False


def _close_open_account_dialog(dialog):
    for label in ("Cancel", "Close"):
        try:
            button = dialog.child_window(title=label, control_type="Button")
            if button.exists(timeout=1):
                button.click_input()
                return
        except Exception:
            continue
    try:
        from pywinauto.keyboard import send_keys

        dialog.set_focus()
        send_keys("{ESC}")
    except Exception:
        pass


def _is_windows_platform() -> bool:
    return os.name == "nt"


def refresh_broker_server_cache(
    terminal_path: str,
    terminal_data_dir: str | None,
    broker_search_term: str,
    account_id: int | None = None,
    timeout_seconds: int = 60,
    dry_run: bool = False,
    *,
    launch_process: Callable[[str], int] | None = None,
    connect_application: Callable[[int], Any] | None = None,
    collect_window_titles: Callable[[int], list[str]] | None = None,
    terminate_process: Callable[[int | None, str | None], None] | None = None,
) -> RefreshResult:
    started = _utc_now()
    term = str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip() or DEFAULT_BROKER_SEARCH_TERM
    result = RefreshResult(
        attempted=not dry_run,
        dry_run=bool(dry_run),
        broker_search_term=term,
        terminal_path=str(terminal_path or "").strip() or None,
        terminal_data_dir=terminal_data_dir,
        started_at=_iso(started),
        mt5_account_id=account_id,
    )

    if dry_run:
        result.success = True
        result.finished_at = _iso(_utc_now())
        return result

    if not _is_windows_platform():
        result.failed_step = "platform"
        result.error_message = "broker discovery refresh requires Windows"
        result.finished_at = _iso(_utc_now())
        return result

    launch_fn = launch_process or _launch_terminal_process
    connect_fn = connect_application or _connect_application_for_pid
    titles_fn = collect_window_titles or _collect_window_titles_for_pid
    terminate_fn = terminate_process or _terminate_pid

    pid: int | None = None
    before_snapshot: dict[str, dict[str, Any]] = {}
    dialog_rect: dict | None = None
    try:
        if not result.terminal_path:
            raise ValueError("terminal_path is required for broker discovery refresh")
        before_snapshot = snapshot_terminal_data_dir(result.terminal_data_dir)
        pid = launch_fn(result.terminal_path)
        result.pid = pid
        result.window_titles_seen = titles_fn(pid)
        _wait_for_pid_window(pid, timeout_seconds=min(timeout_seconds, 30))
        result.window_titles_seen = titles_fn(pid)

        app = connect_fn(pid)
        open_result = _open_account_dialog_from_main(
            app, pid, timeout_seconds=timeout_seconds
        )
        dialog = open_result.dialog
        result.dialog_already_open = open_result.already_open
        result.open_dialog_strategy = open_result.strategy
        result.file_menu_found = open_result.file_menu_found
        result.open_account_menu_item_found = open_result.open_account_item_found
        result.open_account_menu_item_access_key = open_result.open_account_item_access_key
        result.open_account_menu_item_invoke_available = open_result.open_account_item_invoke_available
        result.window_titles_before_open = open_result.titles_before
        result.window_titles_after_open = open_result.titles_after
        result.window_titles_seen = titles_fn(pid)
        dialog_rect = _get_dialog_rect(dialog)
        result.dialog_rect = dialog_rect
        logger.debug(
            "broker refresh: dialog obtained pid=%s already_open=%s strategy=%s rect=%s titles=%s",
            pid,
            open_result.already_open,
            open_result.strategy,
            dialog_rect,
            result.window_titles_seen,
        )

        search_input, strategy = _find_company_search_input(dialog)
        result.search_input_strategy = strategy

        if search_input is not None:
            # Collect control-level debug info before we touch it.
            result.search_input_help_text = _get_help_text(search_input) or None
            result.search_input_rect = _get_control_rect(search_input)
            result.search_input_keyboard_focusable = _is_keyboard_focusable(search_input)

            verified, value_after = _fill_company_search_input(search_input, term)
            result.search_input_verified = verified
            result.search_input_value_after_type = value_after or None
        else:
            # UIA exposed no Edit control — collect descendants for debug, then
            # fall back to dialog-relative coordinate click.
            result.dialog_controls_debug = _collect_dialog_controls_debug(dialog)
            result.search_input_strategy = "relative_coordinate_input"
            logger.warning(
                "broker refresh: no Edit found via UIA, using coordinate fallback. "
                "pid=%s dialog_rect=%s controls=%s",
                pid,
                dialog_rect,
                result.dialog_controls_debug[:10],
            )
            _fill_search_via_coordinates(dialog, term)
            result.search_input_verified = False

        result.search_button_strategy = _click_find_company(
            dialog, search_input=search_input
        )
        wait_seconds = min(max(timeout_seconds / 4, 10), 20)
        time.sleep(wait_seconds)
        result.window_titles_seen = titles_fn(pid)

        _close_open_account_dialog(dialog)
        after_snapshot = snapshot_terminal_data_dir(result.terminal_data_dir)
        result.files_changed = diff_terminal_snapshots(before_snapshot, after_snapshot)
        result.meaningful_cache_changed = _is_meaningful_cache_change(result.files_changed)

        input_verified = result.search_input_verified or False
        meaningful_change = result.meaningful_cache_changed or False

        if input_verified or meaningful_change:
            result.success = True
        else:
            # Flow completed but neither input verification nor a meaningful file
            # change can confirm success.
            result.success = False
            result.success_uncertain = True
            result.failed_step = "success_verification"
            logger.warning(
                "broker refresh: flow completed but success uncertain — "
                "input_verified=%s meaningful_cache_changed=%s files=%s pid=%s",
                input_verified,
                meaningful_change,
                [f.path for f in result.files_changed],
                pid,
            )
    except Exception as exc:
        result.success = False
        if result.failed_step is None:
            step_name = getattr(exc, "failed_step", None)
            result.failed_step = step_name or _infer_failed_step(str(exc))
        result.error_message = str(exc)
        if pid is not None:
            result.window_titles_seen = titles_fn(pid)
            result.screenshot_path = _capture_pid_screenshot(
                pid, failed_step=result.failed_step or "error"
            )
        logger.warning(
            "broker refresh: failed pid=%s terminal_path=%s failed_step=%s "
            "titles=%s dialog_already_open=%s dialog_rect=%s strategy=%s "
            "input_verified=%s meaningful_cache_changed=%s "
            "controls_debug_count=%d error=%s",
            pid,
            result.terminal_path,
            result.failed_step,
            result.window_titles_seen,
            result.dialog_already_open,
            dialog_rect,
            result.search_input_strategy,
            result.search_input_verified,
            result.meaningful_cache_changed,
            len(result.dialog_controls_debug),
            result.error_message,
        )
    finally:
        terminate_fn(pid, terminal_path=result.terminal_path)
        result.finished_at = _iso(_utc_now())

    return result


def execute_broker_discovery_refresh_job(
    *,
    task_id=None,
    worker_hostname=None,
    target_vm_id=None,
    broker_search_term=DEFAULT_BROKER_SEARCH_TERM,
    dry_run=False,
    mt5_account_id=None,
    terminal_path=None,
    terminal_data_dir=None,
    admin_user_id=None,
):
    """Worker-side broker refresh execution after wrong-VM guard has passed."""
    from helpers.app_settings import (
        MT5_BROKER_DISCOVERY_REFRESH_ENABLED_KEY,
        get_bool_app_setting,
    )
    from helpers.mt5_dispatch import mt5_setup_queue, routing_vm_id
    from celery_workers.cache import (
        MT5_GLOBAL_LOCK_SETUP_TTL,
        MT5_GUI_BROKER_REFRESH_LOCK_TTL,
        acquire_mt5_global_lock,
        claim_lock,
        mt5_gui_broker_refresh_lock_key,
        release_lock,
        release_mt5_global_lock,
        set_mt5_broker_refresh_result,
    )
    from celery_workers.worker_monitor import get_vm_id

    mt5_base_path = (
        os.environ.get("MT5_BASE_PATH", r"C:\Program Files\MetaTrader 5").strip()
        or r"C:\Program Files\MetaTrader 5"
    )

    resolved_vm_id = routing_vm_id(target_vm_id)
    queue_name = mt5_setup_queue(resolved_vm_id) if resolved_vm_id else "mt5_setup"
    started_at = _utc_now()

    def _store_result(result: RefreshResult):
        payload = result.to_dict()
        payload["status"] = "completed"
        if task_id:
            set_mt5_broker_refresh_result(task_id, payload)

    feature_enabled = get_bool_app_setting(MT5_BROKER_DISCOVERY_REFRESH_ENABLED_KEY, default=False)
    if not dry_run and not feature_enabled:
        result = RefreshResult(
            attempted=False,
            dry_run=False,
            success=False,
            failed_step="feature_disabled",
            error_message="mt5_broker_discovery_refresh_enabled is disabled",
            broker_search_term=str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip()
            or DEFAULT_BROKER_SEARCH_TERM,
            terminal_path=terminal_path,
            terminal_data_dir=terminal_data_dir,
            started_at=_iso(started_at),
            finished_at=_iso(_utc_now()),
            queue_name=queue_name,
            vm_id=resolved_vm_id,
            vm_name=resolved_vm_id,
            worker_hostname=worker_hostname,
            job_id=task_id,
            mt5_account_id=mt5_account_id,
            admin_user_id=admin_user_id,
        )
        _store_result(result)
        return result.to_dict()

    lock_key = mt5_gui_broker_refresh_lock_key(resolved_vm_id)
    lock_token = f"broker_refresh:{task_id or 'unknown'}:{resolved_vm_id or 'unknown'}"
    lock_acquired = claim_lock(lock_key, lock_token, MT5_GUI_BROKER_REFRESH_LOCK_TTL)
    if not lock_acquired:
        result = RefreshResult(
            attempted=False,
            dry_run=bool(dry_run),
            success=False,
            failed_step="lock_unavailable",
            error_message="Another broker discovery refresh is already running on this VM",
            broker_search_term=str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip()
            or DEFAULT_BROKER_SEARCH_TERM,
            terminal_path=terminal_path,
            terminal_data_dir=terminal_data_dir,
            started_at=_iso(started_at),
            finished_at=_iso(_utc_now()),
            queue_name=queue_name,
            vm_id=resolved_vm_id,
            vm_name=resolved_vm_id,
            worker_hostname=worker_hostname,
            job_id=task_id,
            mt5_account_id=mt5_account_id,
            admin_user_id=admin_user_id,
        )
        _store_result(result)
        return result.to_dict()

    global_lock_token = f"broker_refresh_global:{task_id or 'unknown'}"
    global_lock_acquired = False
    try:
        if dry_run:
            result = RefreshResult(
                attempted=True,
                dry_run=True,
                success=True,
                broker_search_term=str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip()
                or DEFAULT_BROKER_SEARCH_TERM,
                terminal_path=terminal_path,
                terminal_data_dir=terminal_data_dir,
                started_at=_iso(started_at),
                finished_at=_iso(_utc_now()),
                queue_name=queue_name,
                vm_id=resolved_vm_id,
                vm_name=resolved_vm_id,
                worker_hostname=worker_hostname,
                job_id=task_id,
                mt5_account_id=mt5_account_id,
                admin_user_id=admin_user_id,
            )
            _store_result(result)
            logger.info(
                "MT5 broker discovery refresh dry-run task_id=%s vm_id=%s queue=%s admin_user_id=%s term=%s",
                task_id,
                resolved_vm_id,
                queue_name,
                admin_user_id,
                result.broker_search_term,
            )
            return result.to_dict()

        global_lock_acquired = acquire_mt5_global_lock(
            global_lock_token,
            MT5_GLOBAL_LOCK_SETUP_TTL,
            wait_seconds=0,
        )
        if not global_lock_acquired:
            result = RefreshResult(
                attempted=False,
                dry_run=False,
                success=False,
                failed_step="mt5_global_lock_busy",
                error_message="MT5 global runtime lock is busy on this VM",
                broker_search_term=str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip()
                or DEFAULT_BROKER_SEARCH_TERM,
                terminal_path=terminal_path,
                terminal_data_dir=terminal_data_dir,
                started_at=_iso(started_at),
                finished_at=_iso(_utc_now()),
                queue_name=queue_name,
                vm_id=resolved_vm_id,
                vm_name=resolved_vm_id,
                worker_hostname=worker_hostname,
                job_id=task_id,
                mt5_account_id=mt5_account_id,
                admin_user_id=admin_user_id,
            )
            _store_result(result)
            return result.to_dict()

        resolved_terminal_path = str(terminal_path or "").strip()
        if not resolved_terminal_path:
            resolved_terminal_path = os.path.join(mt5_base_path, "terminal64.exe")

        resolved_data_dir = terminal_data_dir
        if not resolved_data_dir:
            appdata_hash = None
            if mt5_account_id is not None:
                from models import MT5Account, db

                account = db.session.get(MT5Account, mt5_account_id)
                if account is not None:
                    appdata_hash = getattr(account, "appdata_hash", None)
            resolved_data_dir = resolve_terminal_data_dir(
                resolved_terminal_path,
                appdata_hash=appdata_hash,
            )

        automation_result = refresh_broker_server_cache(
            terminal_path=resolved_terminal_path,
            terminal_data_dir=resolved_data_dir,
            broker_search_term=str(broker_search_term or DEFAULT_BROKER_SEARCH_TERM).strip()
            or DEFAULT_BROKER_SEARCH_TERM,
            account_id=mt5_account_id,
            timeout_seconds=60,
            dry_run=False,
        )
        automation_result.queue_name = queue_name
        automation_result.vm_id = resolved_vm_id
        automation_result.vm_name = resolved_vm_id
        automation_result.worker_hostname = worker_hostname or get_vm_id()
        automation_result.job_id = task_id
        automation_result.admin_user_id = admin_user_id
        _store_result(automation_result)
        logger.info(
            "MT5 broker discovery refresh finished task_id=%s vm_id=%s success=%s failed_step=%s admin_user_id=%s",
            task_id,
            resolved_vm_id,
            automation_result.success,
            automation_result.failed_step,
            admin_user_id,
        )
        return automation_result.to_dict()
    finally:
        if global_lock_acquired:
            release_mt5_global_lock(global_lock_token)
        release_lock(lock_key, lock_token)


def _infer_failed_step(message: str) -> str:
    lowered = message.lower()
    if "search input" in lowered or "company search" in lowered:
        return "company_search_input"
    if "find your company" in lowered:
        return "find_company_button"
    if "dialog" in lowered:
        return "open_account_dialog"
    if "company" in lowered:
        return "company_search_input"
    if "find your company" in lowered:
        return "find_company_button"
    if "window" in lowered:
        return "main_window"
    if "terminal" in lowered and "not found" in lowered:
        return "launch_terminal"
    return "automation"
