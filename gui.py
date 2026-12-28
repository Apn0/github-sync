"""The window on YOUR computer: browse the remote drives, pick files or folders, follow the transfer."""
import ctypes
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import receiver
import relay
from receiver import Remote, Transfer

INK, MUTED, LINE, PAPER, ROW = "#1c2733", "#5d6b7a", "#d5dce3", "#ffffff", "#f3f6f9"
SENT, SAVED, GOOD, WARN = "#a9cbe8", "#1668a8", "#23804a", "#b3421e"


def size_text(n):
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit in ("B", "kB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"


def time_text(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


class Bar(tk.Canvas):
    """One bar, two stages: light = already on Google Drive, dark = saved on this computer."""

    def __init__(self, parent):
        super().__init__(parent, height=14, bg=LINE, highlightthickness=0)
        self.up = self.create_rectangle(0, 0, 0, 0, fill=SENT, width=0)
        self.down = self.create_rectangle(0, 0, 0, 0, fill=SAVED, width=0)

    def show(self, up, down, colour=SAVED):
        width, height = self.winfo_width(), self.winfo_height()
        self.coords(self.up, 0, 0, width * max(up, down), height)
        self.coords(self.down, 0, 0, width * down, height)
        self.itemconfigure(self.down, fill=colour)


class TransferRow(ttk.Frame):
    def __init__(self, app, parent, job):
        super().__init__(parent, padding=(0, 6))
        self.app, self.job = app, job
        self.columnconfigure(0, weight=1)
        names = [p.rstrip("\\").rsplit("\\", 1)[-1] or p for p in job.paths]
        title = names[0] if len(names) == 1 else f"{names[0]} and {len(names) - 1} more"
        ttk.Label(self, text=f"{title}  →  {job.dest}", style="Bold.TLabel").grid(row=0, column=0, sticky="w")
        self.buttons = ttk.Frame(self)
        self.buttons.grid(row=0, column=1, rowspan=3, sticky="e", padx=(12, 0))
        self.bar = Bar(self)
        self.bar.grid(row=1, column=0, sticky="ew", pady=4)
        self.text = ttk.Label(self, style="Muted.TLabel")
        self.text.grid(row=2, column=0, sticky="w")
        self.shown = None

    def refresh(self):
        job, phase = self.job, self.job.phase
        live = max(job.live, job.saved_bytes)
        share = live / job.total if job.total else float(phase == "done")
        sent = job.up / job.total if job.total else 0
        self.bar.show(sent, share, GOOD if phase == "done" else SAVED)
        amount = f"{share:.0%}   {size_text(live)} of {size_text(job.total)}"
        if phase == "waiting":
            text = "Waiting for the transfer before it"
        elif phase == "scanning":
            text = f"Remote computer is listing files: {job.files} found, {size_text(job.total)}"
        elif phase == "receiving":
            eta = job.eta()
            text = (f"{amount}   {size_text(job.down_speed.value())}/s to this computer"
                    f"   {size_text(job.up_speed.value())}/s from remote to Drive")
            text += f"   {time_text(eta)} left" if eta else ""
        elif phase == "stopped":
            text = f"Stopped at {amount}"
        elif phase == "error":
            text = f"Stopped at {amount}. {job.message}"
        else:
            text = f"Done. {job.files} files, {size_text(job.total)}"
            if job.skipped:
                text += f". {len(job.skipped)} could not be copied"
        if job.message and phase in ("scanning", "receiving"):
            text += f"   ({job.message})"
        bad = phase == "error" or (phase == "done" and job.skipped)
        self.text.configure(text=text, style="Warn.TLabel" if bad else "Muted.TLabel")
        if phase != self.shown:
            self.shown = phase
            self.show_buttons(phase)

    def show_buttons(self, phase):
        for child in self.buttons.winfo_children():
            child.destroy()
        choices = {"waiting": [("Remove", self.app.remove)],
                   "scanning": [("Stop", self.app.stop)], "receiving": [("Stop", self.app.stop)],
                   "stopped": [("Resume", self.app.resume), ("Remove", self.app.remove)],
                   "error": [("Resume", self.app.resume), ("Remove", self.app.remove)],
                   "done": [("Open folder", self.app.open_folder), ("Clear", self.app.clear)]}[phase]
        if phase == "done" and self.job.report_path:
            choices.insert(0, ("Show what's missing", self.app.open_report))
        for text, action in choices:
            ttk.Button(self.buttons, text=text, command=lambda a=action: a(self)).pack(side="left", padx=(6, 0))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.settings_path = receiver.HOME / "settings.json"
        self.settings = {"remote": "gdrive", "folder": relay.DEFAULT_FOLDER, "dest": ""}
        try:
            self.settings.update(json.loads(self.settings_path.read_text("utf-8")))
        except (OSError, ValueError):
            pass
        shutil.rmtree(receiver.HOME / "tmp", ignore_errors=True)
        self.rc = relay.Rclone(f"{self.settings['remote']}:{self.settings['folder']}", receiver.HOME / "tmp")
        self.remote = Remote(self.rc)
        self.results = queue.Queue()
        self.rows, self.entries = [], {}
        self.path, self.roots, self.online = None, [], False
        self.cache, self.asked = {}, set()  # folder listings, and which folders we asked for ourselves
        self.ticket = 0  # only the newest listing may fill the table
        self.sort_by, self.sort_down = "name", False
        self.build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        for job in Transfer.unfinished(self.rc):
            self.add_row(job)
        self.after(100, self.tick)
        self.connect()

    # ---- layout

    def build(self):
        self.title("GitHub sync")
        scale = self.winfo_fpixels("1i") / 96
        self.geometry(f"{int(980 * scale)}x{int(700 * scale)}")
        self.minsize(int(720 * scale), int(480 * scale))
        self.configure(bg=PAPER)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=PAPER, foreground=INK,
                        bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER, focuscolor=SAVED)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Warn.TLabel", foreground=WARN)
        style.configure("Good.TLabel", foreground=GOOD)
        style.configure("Bold.TLabel", font=("Segoe UI Semibold", 10))
        style.configure("TButton", padding=(12, 5), background=ROW)
        style.map("TButton", background=[("disabled", PAPER), ("active", LINE)],
                  foreground=[("disabled", "#9aa6b2")])
        style.configure("Main.TButton", background=SAVED, foreground=PAPER, font=("Segoe UI Semibold", 10))
        style.map("Main.TButton", background=[("disabled", LINE), ("active", "#0f4f82")],
                  foreground=[("disabled", MUTED)])
        style.configure("Treeview", rowheight=int(26 * scale), fieldbackground=PAPER, background=PAPER)
        style.map("Treeview", background=[("selected", SAVED)], foreground=[("selected", PAPER)])
        style.configure("Treeview.Heading", background=ROW, padding=(8, 5), relief="flat")

        page = ttk.Frame(self, padding=16)
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        top = ttk.Frame(page)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.state_label = ttk.Label(top, text="Connecting…", style="Muted.TLabel")
        self.state_label.pack(side="left")
        self.pair_button = ttk.Button(top, text="Pair remote computer…", command=self.pair)
        self.pair_button.pack(side="right")
        self.connect_button = ttk.Button(top, text="Connect again", command=self.connect)
        self.connect_button.pack(side="right", padx=6)

        nav = ttk.Frame(page)
        nav.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        nav.columnconfigure(1, weight=1)
        self.up_button = ttk.Button(nav, text="Up", command=self.go_up)
        self.up_button.grid(row=0, column=0, padx=(0, 6))
        self.path_box = ttk.Entry(nav)
        self.path_box.grid(row=0, column=1, sticky="ew", ipady=4)
        self.path_box.bind("<Return>", lambda e: self.open(self.path_box.get().strip()))
        ttk.Button(nav, text="Refresh", command=self.refresh).grid(row=0, column=2, padx=(6, 0))

        table = ttk.Frame(page)
        table.grid(row=2, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=("size", "date"), selectmode="extended")
        for column, text, width, anchor in (("#0", "Name", 520, "w"), ("size", "Size", 120, "e"),
                                            ("date", "Changed", 160, "w")):
            key = "name" if column == "#0" else column
            self.tree.heading(column, text=text, anchor=anchor, command=lambda k=key: self.sort(k))
            self.tree.column(column, width=int(width * scale), anchor=anchor, stretch=column == "#0")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", self.on_open)
        self.tree.bind("<Return>", self.on_open)
        self.tree.bind("<BackSpace>", lambda e: self.go_up())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_selection())

        bottom = ttk.Frame(page)
        bottom.grid(row=3, column=0, sticky="ew", pady=(10, 4))
        bottom.columnconfigure(1, weight=1)
        ttk.Label(bottom, text="Save in").grid(row=0, column=0, padx=(0, 8))
        self.dest_label = ttk.Label(bottom, style="Bold.TLabel")
        self.dest_label.grid(row=0, column=1, sticky="w")
        ttk.Button(bottom, text="Change…", command=self.choose_dest).grid(row=0, column=2, padx=6)
        self.go_button = ttk.Button(bottom, text="Transfer", style="Main.TButton", command=self.transfer)
        self.go_button.grid(row=0, column=3)

        self.panel = ttk.Frame(page)
        self.panel.grid(row=4, column=0, sticky="ew")
        self.show_dest()
        self.show_selection()

    # ---- background work: slow calls run in threads, results come back through a queue

    def work(self, action, done):
        def job():
            try:
                self.results.put((done, action(), None))
            except Exception as e:
                self.results.put((done, None, e))
        threading.Thread(target=job, daemon=True).start()

    def tick(self):
        while True:
            try:
                done, value, error = self.results.get_nowait()
            except queue.Empty:
                break
            done(value, error)
        active = [r for r in self.rows if r.job.phase in ("scanning", "receiving")]
        waiting = [r for r in self.rows if r.job.phase == "waiting"]
        if waiting and not active:
            waiting[0].job.phase = "scanning"
            waiting[0].job.start()
        for row in self.rows:
            row.refresh()
        self.after(400, self.tick)

    # ---- connection and browsing

    def connect(self):
        self.connect_button.state(["disabled"])
        self.state_label.configure(text="Connecting to the remote computer through Google Drive…",
                                   style="Muted.TLabel")
        self.work(lambda: self.remote.ask("hello"), self.connected)

    def connected(self, reply, error):
        self.connect_button.state(["!disabled"])
        self.online = error is None
        if error:
            self.state_label.configure(text=f"Not connected. {error}", style="Warn.TLabel")
            return
        self.roots = reply["roots"]
        self.asked.clear()
        self.cache = reply["folders"]
        self.state_label.configure(text=f"Connected to {reply['computer']}", style="Good.TLabel")
        ready = [r for r in self.roots if "error" not in r]
        if self.path:
            self.open(self.path)
        elif len(ready) == 1:
            self.open(ready[0]["path"])
        else:
            self.open(None)

    def open(self, path):
        self.ticket += 1
        ticket = self.ticket
        if not path:
            self.path = None
            self.fill([[r["path"], True, r.get("free", 0), 0] for r in self.roots])
            return
        known = self.cache.get(path)
        self.show_path(path)
        if isinstance(known, list):
            self.fill(known)
            if path in self.asked or all(self.full(e[0]) in self.cache for e in known if e[1]):
                return  # its subfolders are here too, so the next click is instant
        else:
            self.note("Loading…")

        def done(reply, error):
            if error is None:
                self.asked.add(reply["path"])
                self.cache.update(reply["folders"])
            if ticket != self.ticket:
                return
            if error:
                if not isinstance(known, list):
                    self.note(f"Can't open this folder. {error}")
                return
            self.path = reply["path"]
            if self.cache[self.path] != known:
                self.fill(self.cache[self.path])
        self.work(lambda: self.remote.ask("list", path=path), done)

    def refresh(self):
        if self.path:
            for folder in [f for f in self.cache if f == self.path or f.startswith(self.path.rstrip("\\") + "\\")]:
                del self.cache[folder]
                self.asked.discard(folder)
        self.open(self.path)

    def note(self, text):
        self.entries = {}
        self.tree.delete(*self.tree.get_children())
        self.tree.insert("", "end", text=text)
        self.show_selection()

    def show_path(self, path):
        self.path = path
        self.path_box.delete(0, "end")
        self.path_box.insert(0, path or "")

    def fill(self, entries):
        self.listing = entries
        self.show_path(self.path)
        key = {"name": lambda e: e[0].lower(), "size": lambda e: e[2], "date": lambda e: e[3]}[self.sort_by]
        entries = sorted(sorted(entries, key=key, reverse=self.sort_down), key=lambda e: not e[1])
        self.tree.delete(*self.tree.get_children())
        self.entries = {}
        if not entries:
            self.note("This folder is empty")
        for name, is_dir, size, changed in entries:
            amount = "" if is_dir and self.path else size_text(size) + (" free" if not self.path else "")
            date = datetime.fromtimestamp(changed).strftime("%Y-%m-%d %H:%M") if changed > 0 else ""
            row = self.tree.insert("", "end", text=("📁  " if is_dir else "📄  ") + name, values=(amount, date))
            self.entries[row] = (name, is_dir, size)
        self.show_selection()

    def sort(self, key):
        self.sort_down = not self.sort_down if key == self.sort_by else False
        self.sort_by = key
        if self.entries:
            self.fill(self.listing)

    def on_open(self, _event):
        chosen = [self.entries[r] for r in self.tree.selection() if r in self.entries]
        if len(chosen) == 1 and chosen[0][1]:
            self.open(self.full(chosen[0][0]))

    def full(self, name):
        return os.path.join(self.path, name) if self.path else name

    def go_up(self):
        if not self.path:
            return
        tops = [r["path"].rstrip("\\").lower() for r in self.roots]
        self.open(None if self.path.rstrip("\\").lower() in tops else os.path.dirname(self.path.rstrip("\\")))

    # ---- starting a transfer

    def chosen(self):
        return [self.entries[r] for r in self.tree.selection() if r in self.entries]

    def show_selection(self):
        chosen = self.chosen()
        if not chosen:
            text = "Transfer"
        elif len(chosen) == 1:
            text = "Transfer folder" if chosen[0][1] else f"Transfer file ({size_text(chosen[0][2])})"
        else:
            text = f"Transfer {len(chosen)} items"
        self.go_button.configure(text=text)
        self.go_button.state(["!disabled"] if chosen else ["disabled"])

    def show_dest(self):
        dest = self.settings["dest"]
        try:
            text = f"{dest}   ({size_text(shutil.disk_usage(dest).free)} free)" if dest else "No folder chosen yet"
        except OSError:
            text = f"{dest}   (not available)"
        self.dest_label.configure(text=text)

    def choose_dest(self):
        dest = filedialog.askdirectory(title="Save received files in", initialdir=self.settings["dest"] or None)
        if dest:
            self.settings["dest"] = os.path.normpath(dest)
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps(self.settings, indent=1), "utf-8")
            self.show_dest()
        return bool(dest)

    def transfer(self):
        paths = [self.full(name) for name, _, _ in self.chosen()]
        if not paths or (not os.path.isdir(self.settings["dest"]) and not self.choose_dest()):
            return
        self.add_row(Transfer(self.rc, paths, self.settings["dest"]))

    def add_row(self, job):
        row = TransferRow(self, self.panel, job)
        row.pack(fill="x")
        self.rows.append(row)

    # ---- buttons on a transfer

    def stop(self, row):
        row.job.message = "Stopping"
        row.job.cancel.set()

    def resume(self, row):
        row.job.join(0.1)
        if row.job.is_alive():
            return
        row.job = row.job.again()

    def remove(self, row):
        job = row.job
        if job.phase != "waiting":
            if not messagebox.askyesno("Remove transfer", "Remove this transfer and its half-received files? "
                                       "Files that already arrived completely stay."):
                return
            self.work(job.discard, lambda value, error: None)
        self.clear(row)

    def clear(self, row):
        self.rows.remove(row)
        row.destroy()

    def open_folder(self, row):
        names = list(row.job.names.values())
        path = os.path.join(row.job.dest, names[0]) if names else row.job.dest
        subprocess.Popen(f'explorer /select,"{path}"')

    def open_report(self, row):
        os.startfile(row.job.report_path)

    # ---- pairing

    def pair(self):
        if not messagebox.askokcancel("Pair remote computer", (
                "Your browser opens Google's sign-in. Use the Google account this computer uses for "
                f"'{self.settings['remote']}'.\n\n"
                "It creates a separate, limited login for the remote computer. The pairing code is then on "
                "your clipboard. Treat it like a password: paste it only into the window on the remote "
                "computer, never into a chat.")):
            return
        self.pair_button.state(["disabled"])
        self.pair_button.configure(text="Waiting for Google sign-in…")
        cancel = threading.Event()

        def done(code, error):
            self.pair_button.state(["!disabled"])
            self.pair_button.configure(text="Pair remote computer…")
            if error:
                messagebox.showerror("Pairing failed", str(error))
                return
            self.clipboard_clear()
            self.clipboard_append(code)
            messagebox.showinfo("Pairing code copied", (
                "On the remote computer, in this tool's folder, run\n\n    python agent.py pair\n\n"
                "and paste the code there. Press OK here afterwards; that clears it from this clipboard."))
            self.clipboard_clear()
        self.work(lambda: receiver.make_pairing_code(self.settings["remote"], self.settings["folder"], cancel), done)

    def on_close(self):
        active = [r.job for r in self.rows if r.job.phase in ("scanning", "receiving")]
        if active and not messagebox.askokcancel("Close GitHub sync", "The running transfer stops. "
                                                 "You can resume it next time."):
            return
        self.withdraw()
        for job in active:
            job.cancel.set()
        deadline = time.monotonic() + 15
        for job in active:
            job.join(max(0, deadline - time.monotonic()))
        self.rc.close()
        self.destroy()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    App().mainloop()
