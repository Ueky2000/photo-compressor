"""Folder processing and the durable per-file ledger."""
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import ctypes
import json
import msvcrt
import multiprocessing
import os
from pathlib import Path
import sqlite3
import uuid

import jpeg_codec as codec

STATE_DIR = Path(os.environ.get("PHOTO_COMPRESSOR_STATE_DIR") or (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PhotoCompressor"))
DATABASE = STATE_DIR / "history.sqlite3"
RUN_LOG_NAME = "处理日志.txt"


def default_worker_count():
    ram = ctypes.c_ulonglong()
    found = ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(ram))
    memory_workers = max(1, ram.value // (4 * 1024 * 1024)) if found else 3
    return min(7, max(1, (os.cpu_count() or 2) // 2), memory_workers)


def stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return [stat.st_size, stat.st_mtime_ns]


def key(path):
    return os.path.normcase(str(path))


@contextmanager
def single_run(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("另一个压缩任务正在运行。") from error
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def connect(database=DATABASE):
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    try:
        connection.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS files (
                src TEXT NOT NULL, dst TEXT NOT NULL, name TEXT NOT NULL,
                details TEXT NOT NULL, PRIMARY KEY (src, dst, name)
            );
            CREATE TABLE IF NOT EXISTS pending (
                src TEXT NOT NULL, dst TEXT NOT NULL, name TEXT NOT NULL,
                details TEXT NOT NULL, PRIMARY KEY (src, dst, name)
            );
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
        """)
        yield connection
    finally:
        connection.close()


def last_folders(database=DATABASE):
    with connect(database) as connection:
        row = connection.execute("SELECT value FROM settings WHERE name = 'folders'").fetchone()
    return tuple(json.loads(row[0])) if row else ("", "")


def save_folders(connection, source, target):
    connection.execute("INSERT OR REPLACE INTO settings VALUES ('folders', ?)",
                       (json.dumps([str(source), str(target)], ensure_ascii=False),))


def store_record(connection, pair, relative, record):
    connection.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)",
                       (*pair, key(relative), json.dumps(record, ensure_ascii=False)))


def file_records(connection, pair):
    return {name: json.loads(value) for name, value in connection.execute(
        "SELECT name, details FROM files WHERE src = ? AND dst = ?", pair
    )}


def safe_output(root, relative):
    output = root / relative
    if not output.parent.resolve().is_relative_to(root) or output.is_symlink():
        raise ValueError("目标路径包含指向其他位置的链接")
    return output


def publish(stage, output, before):
    if stamp(output) != before:
        raise ValueError("目标文件在处理期间发生变化")
    if before is None:
        os.rename(stage, output)
    else:
        os.replace(stage, output)


def finish_pending(connection, pair, relative, record=None):
    with connection:
        if record is not None:
            store_record(connection, pair, relative, record)
        connection.execute("DELETE FROM pending WHERE src = ? AND dst = ? AND name = ?",
                           (*pair, key(relative)))


def recover_pending(connection, pair, source, target):
    rows = connection.execute("SELECT details FROM pending WHERE src = ? AND dst = ?", pair).fetchall()
    for (details,) in rows:
        item = json.loads(details)
        relative = Path(item["relative"])
        record = item["record"]
        output = safe_output(target, relative)
        stage = output.with_name(item["stage"])
        # A staged file still present means the atomic rename did not yet happen.
        if stamp(stage) == record["output"]:
            if stamp(output) == item["before"] and stamp(source / relative) == record["source"]:
                publish(stage, output, item["before"])
                finish_pending(connection, pair, relative, record)
                yield relative
                continue
            stage.unlink()
        elif not stage.exists() and stamp(output) == record["output"]:
            finish_pending(connection, pair, relative, record)
            continue
        finish_pending(connection, pair, relative)


def install(connection, pair, relative, source, target, before, original, data, kind, note):
    output = safe_output(target, relative)
    if stamp(source) != original:
        raise ValueError("原文件在处理期间发生变化")
    output.parent.mkdir(parents=True, exist_ok=True)
    output = safe_output(target, relative)
    stage = output.with_name(f".photo-compressor-{uuid.uuid4().hex}.part")
    prepared = False
    try:
        with stage.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        stage_stat = stage.stat()
        os.utime(stage, ns=(stage_stat.st_atime_ns, original[1]))
        record = {"source": original, "output": stamp(stage), "kind": kind, "note": note}
        item = {"relative": str(relative), "stage": stage.name, "before": before, "record": record}
        with connection:
            connection.execute("INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?)",
                               (*pair, key(relative), json.dumps(item, ensure_ascii=False)))
        prepared = True
        publish(stage, output, before)
        finish_pending(connection, pair, relative, record)
        return record
    finally:
        if not prepared and stage.exists():
            stage.unlink()


def source_files(root):
    def fail(error):
        raise error
    for folder, dirs, names in os.walk(root, onerror=fail):
        dirs.sort(key=str.casefold)
        for name in sorted(names, key=str.casefold):
            if Path(name).suffix.lower() in codec.JPEG_EXTENSIONS:
                yield (Path(folder) / name).relative_to(root)


def compress_one(path, original_size):
    data, kind, note = codec.compress(path, original_size)
    if len(data) >= original_size and kind == "compressed":
        data = Path(path).read_bytes()
        kind = "copied"
        note = "保留原文件，重新编码未能缩小体积"
    return data, kind, note


@dataclass
class Summary:
    total: int = 0
    skipped: int = 0
    copied: int = 0
    compressed: int = 0
    oversized: int = 0
    failed: int = 0
    warnings: int = 0
    stopped: bool = False
    recovered: int = 0
    folders: Counter = field(default_factory=Counter)

    @property
    def done(self):
        return self.skipped + self.copied + self.compressed + self.failed


def append_run_log(path, source, target, summary):
    timestamp = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")
    status = "已停止" if summary.stopped else "已完成"
    folders = "；".join(
        f"{folder}（{summary.folders[folder]} 张）"
        for folder in sorted(summary.folders, key=str.casefold)
    ) or "无"
    with path.open("a", encoding="utf-8-sig") as log:
        log.write(
            f"{timestamp} | {status} | 原图目录 {source} | 输出目录 {target} | "
            f"压缩 {summary.compressed} | 复制 {summary.copied} | 恢复写入 {summary.recovered} | "
            f"跳过 {summary.skipped} | 异常 {summary.failed} | 写入照片的文件夹 {folders}\n"
        )


def progress(emit, summary, relative=None):
    emit("progress", (summary.done, summary.total, None if relative is None else str(relative)))


def report(emit, summary, relative, record):
    output_bytes = record["output"][0]
    if output_bytes > codec.LIMIT:
        summary.oversized += 1
        emit("detail", f"{relative}  {output_bytes / codec.LIMIT:.2f} MB，已保留原始像素尺寸")
    if record["note"]:
        summary.warnings += 1
        emit("detail", f"{relative}  {record['note']}")


def run_batch(source, target, emit, stop, database=DATABASE, workers=None):
    source, target = Path(source).expanduser().resolve(strict=True), Path(target).expanduser().resolve()
    if not source.is_dir():
        raise ValueError("原图目录不存在")
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("原图目录和输出目录不能相同或互相包含")
    if target.exists() and not target.is_dir():
        raise ValueError("输出位置不是目录")
    pair = key(source), key(target)
    summary = Summary()
    with single_run(database.parent), connect(database) as connection:
        with connection:
            save_folders(connection, source, target)
        for relative in recover_pending(connection, pair, source, target):
            summary.recovered += 1
            summary.folders[str(relative.parent)] += 1
        history = file_records(connection, pair)
        emit("status", "正在扫描 JPG / JPEG 文件…")
        photos = list(source_files(source))
        summary.total = len(photos)
        progress(emit, summary)
        work = []
        for relative in photos:
            if stop.is_set():
                break
            try:
                original = stamp(source / relative)
                if original is None:
                    raise FileNotFoundError("原文件已移走")
                existing = stamp(safe_output(target, relative))
                known = history.get(key(relative))
                if known and known["source"] == original and known["output"] == existing:
                    summary.skipped += 1
                    report(emit, summary, relative, known)
                    if summary.skipped % 50 == 0:
                        progress(emit, summary, relative)
                    continue
                if existing is not None and (not known or known["output"] != existing):
                    raise ValueError("目标已有未登记或被修改的文件，已保留")
                work.append((relative, original, existing))
            except (OSError, ValueError) as error:
                summary.failed += 1
                emit("detail", f"{relative}  {error}")
        progress(emit, summary)
        if work and not stop.is_set():
            run_workers(work, source, target, pair, connection, summary, emit, stop,
                        workers or default_worker_count())
        summary.stopped = stop.is_set()
        log_path = database.with_name(RUN_LOG_NAME)
        try:
            append_run_log(log_path, source, target, summary)
        except OSError as error:
            emit("detail", f"处理日志写入失败（{log_path}） {error}")
    return summary


def run_workers(work, source, target, pair, connection, summary, emit, stop, workers):
    context = multiprocessing.get_context("spawn")
    emit("status", f"正在处理新照片和发生变化的照片（{workers} 路并行）…")
    with ProcessPoolExecutor(max_workers=workers, mp_context=context, initializer=codec.initialize_worker,
                             initargs=(context.BoundedSemaphore(min(2, workers)),)) as pool:
        jobs = {}
        remaining = iter(work)

        def refill():
            while len(jobs) < workers and not stop.is_set():
                item = next(remaining, None)
                if item is None:
                    break
                relative, original, _ = item
                future = pool.submit(compress_one, source / relative, original[0])
                jobs[future] = item

        refill()
        while jobs:
            done, _ = wait(jobs, return_when=FIRST_COMPLETED)
            for future in done:
                relative, original, existing = jobs.pop(future)
                try:
                    try:
                        data, kind, note = future.result()
                    except Exception as error:
                        raise RuntimeError(str(error)) from error
                    record = install(connection, pair, relative, source / relative, target,
                                     existing, original, data, kind, note)
                except (OSError, ValueError, RuntimeError) as error:
                    summary.failed += 1
                    emit("detail", f"{relative}  {error}")
                else:
                    summary.folders[str(relative.parent)] += 1
                    if kind == "copied":
                        summary.copied += 1
                    else:
                        summary.compressed += 1
                    report(emit, summary, relative, record)
                progress(emit, summary, relative)
            refill()
