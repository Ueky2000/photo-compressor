"""Windows desktop entry point."""
import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()

from pathlib import Path
import os
from queue import Empty, Queue
import sys
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from photo_batch import DATABASE, RUN_LOG_NAME, last_folders, run_batch

TITLE = "照片压缩 · 画质优先"
ICON = Path(__file__).with_name("PhotoCompressor.ico")


class Window:
    def __init__(self, root):
        self.root = root
        root.title(TITLE)
        root.iconbitmap(default=str(ICON))
        root.geometry("780x500")
        root.minsize(680, 430)
        root.option_add("*Font", ("Microsoft YaHei UI", 10))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.events = Queue()
        self.stop = Event()
        self.active = False
        self.close_after_run = False
        source, target = last_folders()
        self.source = tk.StringVar(value=source)
        self.target = tk.StringVar(value=target)
        self.status = tk.StringVar(value="选择目录后开始处理")
        self.counter = tk.StringVar(value="")
        self.summary = tk.StringVar(value="保留原始像素尺寸和子目录。JPEG 质量下限为 80，文件可以超过 1 MB。")

        shell = ttk.Frame(root, padding=(24, 20))
        shell.grid(sticky="nsew")
        shell.columnconfigure(1, weight=1)
        shell.rowconfigure(7, weight=1)

        ttk.Label(shell, text=TITLE, font=("Microsoft YaHei UI", 19, "bold")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 16))
        self.path_controls = []
        self.path_row(shell, 1, "原图目录", self.source)
        self.path_row(shell, 2, "输出目录", self.target)

        buttons = ttk.Frame(shell)
        buttons.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 18))
        self.start_button = ttk.Button(buttons, text="开始压缩", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(buttons, text="停止排队", command=self.request_stop, state="disabled")
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="打开输出目录", command=self.open_target).pack(side="right")
        ttk.Button(buttons, text="查看处理日志", command=self.open_log).pack(side="right", padx=(0, 8))

        ttk.Label(shell, textvariable=self.status).grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Label(shell, textvariable=self.counter).grid(row=4, column=2, sticky="e")
        self.bar = ttk.Progressbar(shell, mode="determinate")
        self.bar.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(7, 7))
        ttk.Label(shell, textvariable=self.summary, wraplength=630, justify="left").grid(row=6, column=0, columnspan=3, sticky="w", pady=(0, 10))

        details = ttk.Frame(shell)
        details.grid(row=7, column=0, columnspan=3, sticky="nsew")
        details.columnconfigure(0, weight=1)
        details.rowconfigure(0, weight=1)
        self.details = tk.Text(details, height=6, wrap="word", padx=9, pady=7,
                               relief="solid", borderwidth=1, state="disabled")
        scrollbar = ttk.Scrollbar(details, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scrollbar.set)
        self.details.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        root.after(70, self.drain)

    def path_row(self, frame, row, label, variable):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=(0, 9))
        entry = ttk.Entry(frame, textvariable=variable)
        entry.grid(row=row, column=1, sticky="ew", pady=(0, 9))
        button = ttk.Button(frame, text="浏览…", command=lambda: self.browse(variable))
        button.grid(row=row, column=2, padx=(8, 0), pady=(0, 9))
        self.path_controls.extend((entry, button))

    def browse(self, variable):
        current = Path(variable.get())
        initial = current if current.is_dir() else current.parent
        location = filedialog.askdirectory(parent=self.root, initialdir=str(initial))
        if location:
            variable.set(location)

    def open_target(self):
        target = self.target.get().strip()
        if target and Path(target).is_dir():
            os.startfile(target)
        else:
            messagebox.showinfo(TITLE, "输出目录尚未创建。", parent=self.root)

    def open_log(self):
        try:
            os.startfile(DATABASE.with_name(RUN_LOG_NAME))
        except FileNotFoundError:
            messagebox.showinfo(TITLE, "完成一次处理后即可查看日志。", parent=self.root)
        except OSError as error:
            messagebox.showerror(TITLE, f"无法打开处理日志\n{error}", parent=self.root)

    def edit_details(self, change):
        self.details.configure(state="normal")
        change()
        self.details.configure(state="disabled")

    def append_detail(self, text):
        self.edit_details(lambda: self.details.insert("end", text + "\n"))
        self.details.see("end")

    def start(self):
        source = self.source.get().strip()
        target = self.target.get().strip()
        if not source or not target:
            messagebox.showinfo(TITLE, "请选择原图目录和输出目录。", parent=self.root)
            return
        self.active = True
        self.stop.clear()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        for control in self.path_controls:
            control.configure(state="disabled")
        self.edit_details(lambda: self.details.delete("1.0", "end"))
        self.bar.configure(maximum=1, value=0)
        self.counter.set("")
        self.summary.set("")
        self.status.set("正在准备…")
        Thread(target=self.process, args=(source, target)).start()

    def process(self, source, target):
        def emit(event, payload):
            self.events.put((event, payload))
        try:
            result = run_batch(source, target, emit, self.stop)
        except Exception as error:
            emit("fatal", str(error))
        else:
            emit("done", result)

    def request_stop(self):
        self.stop.set()
        self.status.set("正在等待已开始的照片处理完成…")
        self.stop_button.configure(state="disabled")

    def close(self):
        if self.active:
            self.close_after_run = True
            self.request_stop()
        else:
            self.root.destroy()

    def finish(self):
        self.active = False
        if self.close_after_run:
            self.root.destroy()
            return
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        for control in self.path_controls:
            control.configure(state="normal")

    def drain(self):
        try:
            for _ in range(200):
                name, value = self.events.get_nowait()
                if name == "status" and not self.stop.is_set():
                    self.status.set(value)
                elif name == "progress":
                    done, total, _ = value
                    self.bar.configure(maximum=max(1, total), value=done)
                    self.counter.set(f"{done:,} / {total:,}")
                elif name == "detail":
                    self.append_detail(value)
                elif name == "fatal":
                    self.status.set("任务未完成")
                    self.append_detail(value)
                    self.finish()
                elif name == "done":
                    self.status.set("已停止排队" if value.stopped else "处理完成")
                    self.summary.set(
                        f"压缩 {value.compressed:,} 张   直接复制 {value.copied:,} 张   "
                        f"跳过 {value.skipped:,} 张   超出 1 MB {value.oversized:,} 张   "
                        f"异常 {value.failed:,} 张"
                    )
                    self.finish()
                if self.close_after_run and not self.active:
                    return
        except Empty:
            pass
        self.root.after(70, self.drain)


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--batch":
        result = run_batch(sys.argv[2], sys.argv[3], lambda event, text: print(text)
                           if event in ("status", "detail") else None, Event())
        print(f"压缩 {result.compressed}，复制 {result.copied}，跳过 {result.skipped}，异常 {result.failed}")
        return int(bool(result.failed))
    root = tk.Tk()
    Window(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
