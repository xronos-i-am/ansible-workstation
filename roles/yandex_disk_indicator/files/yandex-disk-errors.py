#!/usr/bin/env python3
"""Ошибки синхронизации Яндекс.Диска: отчёт и принудительная перезаливка файлов.

`yandex-disk status` показывает только первую ошибку и её причину, а полный список
застрявших файлов есть лишь в журнале демона (`~/.yandex-disk/.sync/core.log`)
строками вида `PUT "путь" 500`. Команда собирает этот список и умеет лечить
известный баг демона 0.1.6.1082: правка файла уходит на сервер дельтой, сервер
отвечает 500, и демон бесконечно повторяет ту же дельту. Пересоздание файла
заставляет демон залить его целиком.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

DISK_DIR = os.path.expanduser("~/.yandex-disk")
CORE_LOG = os.path.join(DISK_DIR, ".sync", "core.log")
# Резервные копии на время пересоздания: вне каталога Диска, чтобы не синхронизировались.
CACHE_DIR = os.path.expanduser("~/.cache/yandex-disk-errors")

# Больше пяти мегабайт хвоста журнала не нужно: ошибки повторяются раз в пару минут.
LOG_TAIL_BYTES = 5 * 1024 * 1024

STATUS_TIMEOUT = 10
DELETE_TIMEOUT = 30
UPLOAD_TIMEOUT = 120
MAX_ERRORS = 100

RE_PUT_RESULT = re.compile(r'^PUT "(.*)" (\d{3})$')
RE_PUT_OK = re.compile(r'^PUT "(.*)" (?:(?:\d{3}) (?:Hardlink )?OK|OK)$')
RE_DELETE_OK = re.compile(r'^"(.*)" DELETE OK$')
RE_CORE_ERROR = re.compile(r'^Core ERROR \("(.*)"\) at "(.*)"$')
RE_PUT_STATUS_ERROR = re.compile(r'^PUT "(.*)" status error \((.*)\)$')
RE_UPLOAD_MODE = re.compile(r'^PUT "(.*)" (delta|gzip)$')
RE_TIME = re.compile(r"^\d{5}-(\d{2})(\d{2})(\d{2})\.\d{3} ")
RE_PREFIX = re.compile(r"^\d{5}-\d{6}\.\d{3} ")

# Причина из ответа сервера понятна только по коду; текст ниже — для людей.
HTTP_REASONS = {
    401: "нужен новый токен",
    403: "нет доступа",
    404: "сервер не нашёл файл",
    413: "файл слишком большой",
    429: "слишком много запросов",
    500: "ошибка сервера",
    503: "сервер недоступен",
    507: "на Диске не хватает места",
}

STATE_TEXT = {
    "idle": "всё синхронизировано",
    "busy": "идёт обмен",
    "index": "индексация",
    "paused": "пауза",
    "no internet access": "нет соединения",
    "error": "ошибка",
}


def run_status():
    """Вывод `yandex-disk status` или None, если CLI не установлен."""
    if shutil.which("yandex-disk") is None:
        return None
    # LC_ALL=C — иначе ответ приходит на языке сессии и не парсится.
    env = dict(os.environ, LC_ALL="C")
    try:
        done = subprocess.run(
            ["yandex-disk", "status"],
            capture_output=True, text=True, timeout=STATUS_TIMEOUT, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout or done.stderr).strip()


def daemon_info():
    """→ (демон, статус ядра, причина, путь из статуса)."""
    out = run_status()
    if out is None:
        return "missing", "", None, None
    if not out:
        return "unresponsive", "", None, None
    if "daemon not started" in out:
        return "stopped", "", None, None

    core = ""
    reason = None
    status_path = None
    for line in out.splitlines():
        if line.startswith("Synchronization core status:"):
            core = line.split(":", 1)[1].strip().lower()
        elif line.startswith("Error:"):
            reason = line.split(":", 1)[1].strip()
        elif line.startswith("Path:"):
            status_path = line.split(":", 1)[1].strip().strip("'")
    return "running", core, reason, status_path


def line_time(line):
    match = RE_TIME.match(line)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return f"{hours}:{minutes}:{seconds}"


def strip_prefix(line):
    """Убирает «PID-время »: дальше строки идут в формате `PUT "путь" 500`."""
    return RE_PREFIX.sub("", line, count=1)


def read_log_tail():
    try:
        with open(CORE_LOG, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            data = handle.read()
    except OSError:
        return []
    if size > LOG_TAIL_BYTES:
        data = data.split(b"\n", 1)[-1]  # первая строка обрезана посередине
    return data.decode("utf-8", "replace").splitlines()


def collect_errors(lines):
    """Последний известный результат по каждому пути; успешные пути выпадают."""
    errors = {}
    modes = {}
    for raw in lines:
        stamp = line_time(raw)
        line = strip_prefix(raw)
        match = RE_UPLOAD_MODE.match(line)
        if match:
            modes[match.group(1)] = match.group(2)
            continue

        match = RE_PUT_RESULT.match(line)
        if match:
            path, code = match.group(1), int(match.group(2))
            if code >= 400:
                errors[path] = {
                    "path": path,
                    "code": code,
                    "reason": HTTP_REASONS.get(code),
                    "time": stamp,
                    "mode": modes.get(path),
                }
            else:
                errors.pop(path, None)
            continue

        match = RE_PUT_OK.match(line)
        if match:
            errors.pop(match.group(1), None)
            continue

        match = RE_DELETE_OK.match(line)
        if match:
            errors.pop(match.group(1), None)
            continue

        match = RE_CORE_ERROR.match(line)
        if match:
            reason, path = match.group(1), match.group(2)
            item = errors.setdefault(path, {
                "path": path, "code": None, "reason": None,
                "time": stamp, "mode": modes.get(path),
            })
            item["reason"] = reason
            item["time"] = item["time"] or stamp
            continue

        match = RE_PUT_STATUS_ERROR.match(line)
        if match:
            path, reason = match.group(1), match.group(2).strip('"')
            errors[path] = {
                "path": path, "code": None, "reason": reason,
                "time": stamp, "mode": modes.get(path),
            }
    return errors


def local_file(path):
    return os.path.join(DISK_DIR, path)


def is_fixable(path, code, reason=None):
    full = local_file(path)
    if not os.path.isfile(full) or os.path.islink(full):
        return False
    if code is not None:
        return code == 500
    # «server failure» — тот же HTTP 500, просто код не попал в хвост журнала.
    return bool(reason and "server failure" in reason.lower())


def build_report():
    daemon, core, reason, status_path = daemon_info()
    report = {
        "daemon": daemon,
        "state": core,
        "reason": reason,
        "errors": [],
    }
    if daemon != "running" or core != "error":
        return report

    found = collect_errors(read_log_tail())
    items = []
    for path, item in found.items():
        # Путь из статуса показываем всегда, остальные — только если файл ещё есть.
        if path != status_path and not os.path.lexists(local_file(path)):
            continue
        items.append({
            "path": path,
            "code": item["code"],
            "reason": item["reason"] or HTTP_REASONS.get(item["code"]),
            "time": item["time"],
            "mode": item["mode"],
            "fixable": is_fixable(path, item["code"], item["reason"]),
        })

    # Журнал мог прокрутиться — тогда остаётся хотя бы путь из `yandex-disk status`.
    if status_path and not any(item["path"] == status_path for item in items):
        items.append({
            "path": status_path,
            "code": None,
            "reason": reason,
            "time": None,
            "mode": None,
            "fixable": is_fixable(status_path, None, reason),
        })

    items.sort(key=lambda item: item["path"])
    report["errors"] = items[:MAX_ERRORS]
    return report


def format_text(report):
    daemon = report["daemon"]
    if daemon == "missing":
        return "yandex-disk не установлен"
    if daemon == "stopped":
        return "Демон Яндекс.Диска остановлен"
    if daemon == "unresponsive":
        return "yandex-disk не отвечает"

    state = report["state"] or "неизвестно"
    if state != "error":
        return f"Синхронизация: {STATE_TEXT.get(state, state)}\nОшибок нет."

    lines = ["Синхронизация: ошибка"]
    if report["reason"]:
        lines.append(f"Причина: {report['reason']}")
    lines.append("")
    lines.append(f"Не синхронизируется файлов: {len(report['errors'])}")

    for item in report["errors"]:
        details = []
        if item["code"]:
            details.append(f"HTTP {item['code']}")
        if item["mode"]:
            details.append(item["mode"])
        if item["time"]:
            details.append(item["time"])
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"  • {item['path']}{suffix}")

    fixable = sum(1 for item in report["errors"] if item["fixable"])
    if fixable:
        lines.append("")
        lines.append(f"Исправить: yandex-disk-errors --fix (файлов: {fixable})")
    return "\n".join(lines)


def log_position():
    try:
        return os.path.getsize(CORE_LOG)
    except OSError:
        return 0


def wait_for_line(pattern, path, offset, timeout):
    """Ждёт в дописанной части журнала строку, где pattern.group(1) == path."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(CORE_LOG, "rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                if size < offset:  # журнал успели пересоздать
                    offset = 0
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            time.sleep(0.5)
            continue
        if chunk:
            text = chunk.decode("utf-8", "replace")
            for raw in text.splitlines():
                match = pattern.match(strip_prefix(raw))
                if match and match.group(1) == path:
                    return raw
            # Недописанную последнюю строку оставляем на следующий заход.
            if text.endswith("\n"):
                offset += len(chunk)
            else:
                tail = text.rsplit("\n", 1)[-1]
                offset += len(chunk) - len(tail.encode())
        time.sleep(0.5)
    return None


def remove_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def backup_name(path):
    digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]
    return os.path.join(CACHE_DIR, f"{digest}-{os.path.basename(path) or 'file'}")


def write_back(full, data, mode):
    try:
        with open(full, "wb") as handle:
            handle.write(data)
        os.chmod(full, mode)
    except OSError:
        return False
    return True


def fix_one(item):
    """Удаляет файл и записывает обратно: демон заливает его целиком, без дельты."""
    path = item["path"]
    full = local_file(path)
    if not item["fixable"]:
        return False, "этот вид ошибки так не лечится"

    try:
        with open(full, "rb") as handle:
            data = handle.read()
        stat = os.stat(full)
    except OSError as exc:
        return False, f"не прочитать: {exc.strerror}"

    mode = stat.st_mode & 0o7777
    backup = backup_name(path)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(backup, "wb") as handle:
            handle.write(data)
        os.chmod(backup, mode)
    except OSError as exc:
        return False, f"не сделать резервную копию: {exc.strerror}"

    offset = log_position()
    try:
        os.unlink(full)
    except OSError as exc:
        remove_quiet(backup)
        return False, f"не удалить: {exc.strerror}"

    if wait_for_line(RE_DELETE_OK, path, offset, DELETE_TIMEOUT) is None:
        if write_back(full, data, mode):
            remove_quiet(backup)
        return False, "демон не подтвердил удаление, файл возвращён на место"

    if os.path.lexists(full):
        remove_quiet(backup)
        return False, "файл пересоздан другим процессом, не трогаю"

    offset = log_position()
    try:
        with open(full, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(full, mode)
    except OSError as exc:
        return False, f"не записать: {exc.strerror}, копия: {backup}"

    if wait_for_line(RE_PUT_OK, path, offset, UPLOAD_TIMEOUT) is None:
        remove_quiet(backup)
        return False, "демон не подтвердил загрузку, смотри журнал"

    remove_quiet(backup)
    return True, "залит заново"


def run_fix(report):
    fixed, failed, skipped = [], [], []
    for item in report["errors"]:
        if not item["fixable"]:
            skipped.append(item["path"])
            continue
        ok, message = fix_one(item)
        if ok:
            fixed.append(item["path"])
        else:
            failed.append({"path": item["path"], "reason": message})

    remaining = build_report()["errors"]
    return {
        "fixed": fixed,
        "failed": failed,
        "skipped": skipped,
        "remaining": len(remaining),
    }


def main():
    parser = argparse.ArgumentParser(
        description="Показать ошибки синхронизации Яндекс.Диска и перезалить застрявшие файлы.",
    )
    parser.add_argument("--json", action="store_true", help="вывести отчёт в JSON")
    parser.add_argument(
        "--fix", action="store_true",
        help="пересоздать файлы с ошибкой сервера (обход бага дельта-загрузки)",
    )
    args = parser.parse_args()

    report = build_report()
    has_errors = report["daemon"] == "running" and report["state"] == "error"

    if args.fix:
        if not has_errors:
            if args.json:
                print(json.dumps(
                    {"fixed": [], "failed": [], "skipped": [], "remaining": 0},
                    ensure_ascii=False, indent=2,
                ))
            else:
                print(format_text(report))
            return 2 if report["daemon"] != "running" else 0

        result = run_fix(report)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            for path in result["fixed"]:
                print(f"исправлен: {path}")
            for item in result["failed"]:
                print(f"не удалось: {item['path']} — {item['reason']}")
            for path in result["skipped"]:
                print(f"пропущен: {path}")
            if not (result["fixed"] or result["failed"]):
                if result["skipped"]:
                    print("Нет файлов, которые можно исправить автоматически.")
                else:
                    print("Исправлять нечего.")
            if result["remaining"]:
                print(f"Осталось ошибок: {result['remaining']}")
        return 1 if result["failed"] or result["remaining"] else 0

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_text(report))

    if report["daemon"] != "running":
        return 2
    return 1 if has_errors else 0


if __name__ == "__main__":
    sys.exit(main())
