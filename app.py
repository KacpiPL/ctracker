#!/usr/bin/env python3
"""
ctracker — Claude Code usage in the macOS menu bar.
Shows session (5h window) and weekly token utilization %.
"""

import rumps
import os
import logging
import threading
from PyObjCTools import AppHelper
from api import get_usage, get_extra_usage, format_resets_in

# Write the log to a per-user, writable location — never inside the .app bundle.
# A bundle in /Applications can be owned by another user (or root) and is then
# read-only for us; writing the log inside it would crash the app at startup.
LOG_DIR = os.path.expanduser("~/Library/Logs/ctracker")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "error.log")
logging.basicConfig(filename=LOG_PATH, level=logging.ERROR,
                    format="%(asctime)s %(levelname)s %(message)s")


# Prefs live in the user's home dir, not inside the .app bundle — the bundle
# can be read-only in multi-user installs (same reason as the log above).
PREFS_DIR = os.path.expanduser("~/Library/Application Support/ctracker")
PREFS_PATH = os.path.join(PREFS_DIR, ".ctracker_prefs")

CURRENCY_SYMBOLS = {
    "USD": "$", "EUR": "€", "GBP": "£", "PLN": "zł",
    "JPY": "¥", "CHF": "CHF", "CAD": "CA$", "AUD": "A$",
}


def pct(value):
    """Round to 1 decimal, drop .0 if whole number."""
    if value is None:
        return "?"
    v = round(float(value), 1)
    return f"{int(v)}%" if v == int(v) else f"{v}%"


def format_cost(amount, currency="USD"):
    """Format amount to a readable currency string."""
    symbol = CURRENCY_SYMBOLS.get(currency, currency + " ")
    if currency in ("PLN",):
        return f"{amount:.2f} {symbol}"
    return f"{symbol}{amount:.2f}"


def scoped_weekly_limit(data, model_name="Fable"):
    """Extract the per-model weekly limit (e.g. Fable on Max plans) from the
    `limits` array. Returns dict with percent/resets_at or None if absent."""
    for lim in data.get("limits") or []:
        if lim.get("kind") != "weekly_scoped":
            continue
        scope = lim.get("scope") or {}
        model = (scope.get("model") or {}).get("display_name")
        if model == model_name:
            return {"percent": lim.get("percent"), "resets_at": lim.get("resets_at") or ""}
    return None


def _load_pref_show_cost():
    try:
        with open(PREFS_PATH, "r") as f:
            return f.read().strip() == "1"
    except Exception:
        return False


def _save_pref_show_cost(enabled):
    try:
        os.makedirs(PREFS_DIR, exist_ok=True)
        with open(PREFS_PATH, "w") as f:
            f.write("1" if enabled else "0")
    except Exception:
        pass


class CTrackerApp(rumps.App):
    def __init__(self):
        super().__init__("CC …", quit_button=None)

        self.session_item = rumps.MenuItem("Sesja: ładowanie…")
        self.week_item = rumps.MenuItem("Tydzień: ładowanie…")
        self.fable_item = rumps.MenuItem("Fable: —")
        self.cost_item = rumps.MenuItem("Extra usage: —")
        self.show_cost_item = rumps.MenuItem(
            "Pokaż extra usage",
            callback=self._toggle_show_cost,
        )
        self.refresh_item = rumps.MenuItem("Odśwież", callback=self.refresh)
        self.quit_item = rumps.MenuItem("Zamknij", callback=rumps.quit_application)

        self._show_cost = _load_pref_show_cost()
        self.show_cost_item.state = self._show_cost
        self._last_cost_text = ""

        self.menu = [
            self.session_item,
            self.week_item,
            self.fable_item,
            None,
            self.cost_item,
            self.show_cost_item,
            None,
            self.refresh_item,
            None,
            self.quit_item,
        ]

        self._last_error = None
        # Only one fetch at a time: timer ticks and "Odśwież" must not overlap.
        self._fetch_lock = threading.Lock()
        self._timer = rumps.Timer(self._tick, 120)
        self._timer.start()
        # First fetch immediately in background
        threading.Thread(target=self._fetch_and_update, daemon=True).start()

    def _toggle_show_cost(self, sender):
        self._show_cost = not self._show_cost
        sender.state = self._show_cost
        _save_pref_show_cost(self._show_cost)
        # Update title immediately
        self._update_title()

    def _update_title(self):
        base = self._base_title if hasattr(self, '_base_title') else "CC …"
        if self._show_cost and self._last_cost_text:
            self.title = f"{base}  {self._last_cost_text}"
        else:
            self.title = base

    def _tick(self, _sender):
        threading.Thread(target=self._fetch_and_update, daemon=True).start()

    def _fetch_and_update(self):
        """Worker thread: network + cookie I/O only, never touches AppKit.

        AppKit (NSStatusItem / NSMenuItem) is not thread-safe. Setting titles
        from a background thread races with the main thread's menu-bar layout
        and deadlocks or crashes the app (reproduced on macOS 26). The results
        are handed to the main thread via AppHelper.callAfter.
        """
        if not self._fetch_lock.acquire(blocking=False):
            return  # a fetch is already running
        try:
            ui = self._collect()
        finally:
            self._fetch_lock.release()
        AppHelper.callAfter(self._apply, ui)

    def _collect(self):
        ui = {}
        try:
            data = get_usage()

            session = data.get("five_hour", {}) or {}
            week = data.get("seven_day", {}) or {}

            s_pct = pct(session.get("utilization"))
            w_pct = pct(week.get("utilization"))

            s_resets = format_resets_in(session.get("resets_at", ""))
            w_resets = format_resets_in(week.get("resets_at", ""))

            # Per-model weekly limit (Fable — plany Max)
            fable = scoped_weekly_limit(data, "Fable")

            # Base title (without cost)
            ui["base_title"] = f"S:{s_pct} W:{w_pct}"
            if fable:
                ui["base_title"] += f" F:{pct(fable['percent'])}"

            # Dropdown details
            ui["session"] = f"Sesja (5h):  {s_pct} — reset za {s_resets}"
            ui["week"] = f"Tydzień:     {w_pct} — reset za {w_resets}"
            if fable:
                f_resets = format_resets_in(fable["resets_at"])
                ui["fable"] = f"Fable (tydz.): {pct(fable['percent'])} — reset za {f_resets}"
            else:
                ui["fable"] = "Fable (tydz.): brak limitu"

            ui["error"] = None

        except Exception as e:
            logging.error("Fetch failed: %s", e)
            ui["base_title"] = "CC ⚠"
            ui["session"] = f"Błąd: {e}"
            ui["week"] = "Sprawdź połączenie z claude.ai"
            ui["error"] = str(e)

        # Fetch extra usage (separate try — usage still works if this fails)
        try:
            extra = get_extra_usage()
            if extra and extra["enabled"]:
                used_str = format_cost(extra["used"], extra["currency"])
                limit_str = format_cost(extra["limit"], extra["currency"])
                ui["cost"] = f"Extra usage: {used_str} / {limit_str}"
                ui["cost_text"] = used_str
            elif extra and not extra["enabled"]:
                ui["cost"] = "Extra usage: wyłączone"
                ui["cost_text"] = ""
            else:
                ui["cost"] = "Extra usage: niedostępne"
                ui["cost_text"] = ""
        except Exception:
            ui["cost"] = "Extra usage: niedostępne"
            ui["cost_text"] = ""

        return ui

    def _apply(self, ui):
        """Main thread only: push collected values into the menu bar UI."""
        try:
            self._base_title = ui["base_title"]
            self.session_item.title = ui["session"]
            self.week_item.title = ui["week"]
            if "fable" in ui:
                self.fable_item.title = ui["fable"]
            self._last_error = ui["error"]
            self.cost_item.title = ui["cost"]
            self._last_cost_text = ui["cost_text"]
            self._update_title()
        except Exception as e:
            # An exception escaping a callAfter callback would kill the app.
            logging.error("UI update failed: %s", e)

    def refresh(self, _sender):
        self.title = "CC …"
        threading.Thread(target=self._fetch_and_update, daemon=True).start()


if __name__ == "__main__":
    CTrackerApp().run()
