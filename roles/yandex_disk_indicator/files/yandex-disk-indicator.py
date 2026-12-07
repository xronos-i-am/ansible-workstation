#!/usr/bin/env python3
"""Индикатор Яндекс.Диска в трее: статус демона, синхронизация и список ошибок."""

import json
import os
import shutil
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")

from gi.repository import AyatanaAppIndicator3, Gdk, GLib, Gtk  # noqa: E402

try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify  # noqa: E402

    HAVE_NOTIFY = Notify.init("yandex-disk-indicator")
except (ImportError, ValueError, GLib.Error):
    HAVE_NOTIFY = False

REFRESH_SECONDS = 5
# Отчёт об ошибках дороже статуса: хвост журнала читается не чаще раза в 15 секунд.
ERRORS_REFRESH_SECONDS = 15
CORE_LOG = os.path.expanduser("~/.yandex-disk/.sync/core.log")
DISK_DIR = os.path.expanduser("~/.yandex-disk")
MAX_MENU_ERRORS = 10

# Ключ — статус ядра из первой строки `yandex-disk status`.
SYNC_STATES = {
    "idle": ("emblem-ok-symbolic", "синхронизировано"),
    "busy": ("emblem-synchronizing-symbolic", "идёт обмен"),
    "index": ("emblem-synchronizing-symbolic", "индексация"),
    "paused": ("media-playback-pause-symbolic", "пауза"),
    "no internet access": ("network-wired-disconnected-symbolic", "нет соединения"),
    "error": ("emblem-important-symbolic", "ошибка"),
}
UNKNOWN_ICON = "dialog-question-symbolic"


def run_status():
    """Вывод `yandex-disk status`. LC_ALL=C — иначе ответ приходит на языке сессии и не парсится."""
    env = dict(os.environ, LC_ALL="C")
    try:
        done = subprocess.run(
            ["yandex-disk", "status"],
            capture_output=True, text=True, timeout=10, env=env,
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        return ""
    return (done.stdout or done.stderr).strip()


def read_state():
    """→ (иконка, строка про демон, строка про синхронизацию, статус ядра, причина)."""
    out = run_status()
    if out is None:
        return UNKNOWN_ICON, "yandex-disk не установлен", "—", "", None
    if not out:
        return "dialog-error-symbolic", "не отвечает", "—", "", None
    if "daemon not started" in out:
        return "action-unavailable-symbolic", "остановлен", "—", "", None

    # С версии 0.1.6.1081 перед статусом печатается строка «Sync progress: …»,
    # поэтому ищем строку по метке, а не берём первую.
    core = ""
    reason = None
    for line in out.splitlines():
        if line.startswith("Synchronization core status:"):
            core = line.split(":", 1)[1].strip().lower()
        elif line.startswith("Error:"):
            reason = line.split(":", 1)[1].strip()
    icon, text = SYNC_STATES.get(core, (UNKNOWN_ICON, core or "неизвестно"))
    return icon, "запущен", text, core, reason


def errors_command():
    """Команда `yandex-disk-errors`: рядом с индикатором или в PATH."""
    here = os.path.dirname(os.path.realpath(__file__))
    for name in ("yandex-disk-errors", "yandex-disk-errors.py"):
        candidate = os.path.join(here, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("yandex-disk-errors")


def command_env():
    return dict(os.environ, PYTHONIOENCODING="utf-8", LC_ALL="C.UTF-8")


def plural(count, one, few, many):
    if count % 10 == 1 and count % 100 != 11:
        return one
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return few
    return many


def shorten(text, width=60):
    if len(text) <= width:
        return text
    head = width * 2 // 3
    return text[:head] + "…" + text[-(width - head - 1):]


class Indicator:
    def __init__(self):
        self._report = None
        self._report_at = 0.0
        self._errors_signature = ()
        self._notified_signature = None
        self._fixing = False

        self.indicator = AyatanaAppIndicator3.Indicator.new(
            "yandex-disk-indicator",
            UNKNOWN_ICON,
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title("Яндекс.Диск")

        self.daemon_item = Gtk.MenuItem(label="Демон: …")
        self.sync_item = Gtk.MenuItem(label="Синхронизация: …")
        self.daemon_item.set_sensitive(False)
        self.sync_item.set_sensitive(False)

        self.errors_item = Gtk.MenuItem(label="Ошибки синхронизации")
        self.errors_menu = Gtk.Menu()
        self.errors_item.set_submenu(self.errors_menu)
        self.fix_item = None

        open_item = Gtk.MenuItem(label="Открыть папку")
        open_item.connect("activate", self.on_open)
        refresh_item = Gtk.MenuItem(label="Обновить")
        refresh_item.connect("activate", lambda _: self.refresh(force_report=True))
        quit_item = Gtk.MenuItem(label="Выйти")
        quit_item.connect("activate", lambda _: Gtk.main_quit())

        menu = Gtk.Menu()
        for item in (
            self.daemon_item, self.sync_item, self.errors_item,
            Gtk.SeparatorMenuItem(),
            open_item, refresh_item, Gtk.SeparatorMenuItem(), quit_item,
        ):
            menu.append(item)
        menu.show_all()
        self.errors_item.hide()
        self.indicator.set_menu(menu)

        self.refresh()
        GLib.timeout_add_seconds(REFRESH_SECONDS, self.refresh)

    def on_open(self, _item):
        subprocess.Popen(["xdg-open", DISK_DIR])

    def refresh(self, force_report=False):
        icon, daemon, sync, core, reason = read_state()

        if core == "error" and not self._fixing:
            report = self.load_report(force_report)
        elif core == "error":
            report = self._report
        else:
            report = None
            self._report = None

        self._apply(icon, daemon, sync, core, reason, report)
        return True  # таймер продолжает тикать

    def load_report(self, force=False):
        now = time.monotonic()
        if not force and self._report is not None and now - self._report_at < ERRORS_REFRESH_SECONDS:
            return self._report

        self._report_at = now
        self._report = None
        command = errors_command()
        if not command:
            return None

        try:
            done = subprocess.run(
                [command, "--json"],
                capture_output=True, text=True, timeout=10, env=command_env(),
            )
            self._report = json.loads(done.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            self._report = None
        return self._report

    def _apply(self, icon, daemon, sync, core, reason, report):
        title = f"Яндекс.Диск: {sync}"
        if core == "error" and reason:
            title = f"Яндекс.Диск: ошибка — {reason}"
        self.indicator.set_icon_full(icon, title)
        self.indicator.set_title(title)

        self.daemon_item.set_label(f"Демон: {daemon}")
        sync_text = f"Синхронизация: {sync}"
        if core == "error" and reason:
            sync_text += f" — {reason}"
        self.sync_item.set_label(sync_text)

        self._update_errors(report if core == "error" else None)
        self._notify_transition(core, reason, report)

    def _update_errors(self, report):
        errors = report.get("errors", []) if report else []
        signature = tuple((item["path"], item["code"]) for item in errors)
        if signature == self._errors_signature:
            return
        self._errors_signature = signature

        for child in self.errors_menu.get_children():
            self.errors_menu.remove(child)

        if not errors:
            self.errors_item.hide()
            return

        header = Gtk.MenuItem(
            label=f"Не синхронизируется: {len(errors)} "
                  f"{plural(len(errors), 'файл', 'файла', 'файлов')}",
        )
        header.set_sensitive(False)
        self.errors_menu.append(header)

        for item in errors[:MAX_MENU_ERRORS]:
            details = []
            if item.get("reason"):
                details.append(item["reason"])
            if item.get("code"):
                details.append(f"HTTP {item['code']}")
            if item.get("time"):
                details.append(item["time"])
            path_item = Gtk.MenuItem(label=shorten(item["path"]))
            path_item.set_tooltip_text(
                item["path"] + ("\n" + ", ".join(details) if details else "")
            )
            path_item.set_sensitive(False)
            self.errors_menu.append(path_item)

        if len(errors) > MAX_MENU_ERRORS:
            more = Gtk.MenuItem(label=f"…ещё {len(errors) - MAX_MENU_ERRORS}")
            more.set_sensitive(False)
            self.errors_menu.append(more)

        self.errors_menu.append(Gtk.SeparatorMenuItem())

        fixable = [item for item in errors if item.get("fixable")]
        if fixable:
            self.fix_item = Gtk.MenuItem(
                label=f"Исправить {len(fixable)} "
                      f"{plural(len(fixable), 'файл', 'файла', 'файлов')}",
            )
            self.fix_item.set_sensitive(not self._fixing)
            self.fix_item.connect("activate", self.on_fix)
            self.errors_menu.append(self.fix_item)

        copy_item = Gtk.MenuItem(label="Скопировать список")
        copy_item.connect("activate", self.on_copy)
        self.errors_menu.append(copy_item)

        log_item = Gtk.MenuItem(label="Открыть журнал")
        log_item.connect("activate", self.on_open_log)
        self.errors_menu.append(log_item)

        self.errors_menu.show_all()
        self.errors_item.set_label(f"Ошибки синхронизации ({len(errors)})")
        self.errors_item.show()

    def on_fix(self, _item):
        command = errors_command()
        if not command or self._fixing:
            return
        self._fixing = True
        if self.fix_item is not None:
            self.fix_item.set_label("Исправление…")
            self.fix_item.set_sensitive(False)
        threading.Thread(target=self._fix_worker, args=(command,), daemon=True).start()

    def _fix_worker(self, command):
        ok = False
        try:
            done = subprocess.run(
                [command, "--fix"],
                capture_output=True, text=True, timeout=600, env=command_env(),
            )
            ok = done.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        GLib.idle_add(self._fix_done, ok)

    def _fix_done(self, ok):
        self._fixing = False
        self._report = None
        self._report_at = 0.0
        if ok:
            self._send_notification("Яндекс.Диск", "Проблемные файлы залиты заново")
        else:
            self._send_notification(
                "Яндекс.Диск", "Автоматически исправить не удалось, смотри журнал",
            )
        self.refresh(force_report=True)
        GLib.timeout_add_seconds(8, self._reload_report)
        return False

    def _reload_report(self):
        self.refresh(force_report=True)
        return False

    def on_copy(self, _item):
        command = errors_command()
        if not command:
            return
        try:
            done = subprocess.run(
                [command], capture_output=True, text=True, timeout=15, env=command_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text((done.stdout or done.stderr).strip(), -1)
        clipboard.store()

    def on_open_log(self, _item):
        subprocess.Popen(["xdg-open", CORE_LOG])

    def _notify_transition(self, core, reason, report):
        if not HAVE_NOTIFY:
            return
        errors = report.get("errors", []) if report else []
        signature = None
        if core == "error":
            signature = (reason, tuple(item["path"] for item in errors))
        if signature == self._notified_signature:
            return

        if core == "error":
            if errors:
                body = f"{reason or 'синхронизация остановилась'}. " \
                       f"Не синхронизируется файлов: {len(errors)}"
            else:
                body = reason or "синхронизация остановилась"
            self._send_notification("Ошибка синхронизации Яндекс.Диска", body)
        elif self._notified_signature is not None:
            self._send_notification("Яндекс.Диск", "Синхронизация восстановлена")
        self._notified_signature = signature

    def _send_notification(self, title, body):
        if not HAVE_NOTIFY:
            return
        try:
            notification = Notify.Notification.new(title, body, "emblem-important-symbolic")
            notification.set_urgency(Notify.Urgency.NORMAL)
            notification.show()
        except GLib.Error:
            pass


if __name__ == "__main__":
    Indicator()
    Gtk.main()
