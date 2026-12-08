"""Tkinter front end."""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from tkinter import font as tkfont
from tkinter import messagebox, ttk

from . import __version__
from .drives import VentoyDrive, find_ventoy_drives
from .isos import CheckResult, Status, check_images, scan_images
from .providers import Release, all_providers
from .updater import UpdateOptions, update_image
from .util import Cancelled, clear_http_cache, display_version, human_size
from .ventoy import VentoyRelease, latest_ventoy, update_ventoy

CHECK_ON, CHECK_OFF, CHECK_NA = "☑", "☐", ""


class Progress:
    """Thread-side progress reporter that throttles UI updates."""

    def __init__(self, post, label: str):
        self.post, self.label = post, label
        self.last = 0.0
        self.t0 = time.time()

    def __call__(self, done, total):
        now = time.time()
        if now - self.last < 0.15 and (total is None or done < total):
            return
        self.last = now
        rate = done / max(now - self.t0, 0.001)
        if total and total > 100:
            text = f"{self.label}: {human_size(done)} / {human_size(total)}  ({human_size(rate)}/s)"
        elif total:
            text = f"{self.label}: {done}%"
        else:
            text = f"{self.label}: {human_size(done)}"
        self.post("progress", (done / total * 100) if total else None, text)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.cancel = threading.Event()
        self.drives: list[VentoyDrive] = []
        self.drive: VentoyDrive | None = None
        self.results: dict[str, CheckResult] = {}
        self.override: dict[str, Release] = {}
        self.selected: set[str] = set()
        self.ventoy_rel: VentoyRelease | None = None
        self.providers, provider_errors = all_providers()

        root.title(f"Ventoy Updater {__version__}")
        root.minsize(900, 560)
        self._build()
        for e in provider_errors:
            self.log(f"providers.json: {e}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._pump)
        self.rescan()

    # ------------------------------------------------------------ layout

    def _build(self):
        r = self.root
        base = tkfont.nametofont("TkDefaultFont")
        style = ttk.Style(r)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Treeview", rowheight=int(base.metrics("linespace") * 1.6))
        style.configure("Title.TLabel", font=(base.actual("family"), base.actual("size") + 1, "bold"))

        pad = dict(padx=8, pady=4)
        top = ttk.Frame(r)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Stick:").pack(side="left")
        self.drive_var = tk.StringVar()
        self.drive_box = ttk.Combobox(top, textvariable=self.drive_var, state="readonly", width=70)
        self.drive_box.pack(side="left", padx=6, fill="x", expand=True)
        self.drive_box.bind("<<ComboboxSelected>>", lambda e: self.on_drive_selected())
        self.btn_rescan = ttk.Button(top, text="Rescan sticks", command=self.rescan)
        self.btn_rescan.pack(side="left", padx=2)
        self.btn_check = ttk.Button(top, text="Check for updates", command=self.check)
        self.btn_check.pack(side="left", padx=2)

        self.info_var = tk.StringVar(value="Looking for Ventoy sticks...")
        ttk.Label(r, textvariable=self.info_var, foreground="#555").pack(fill="x", padx=10)

        vf = ttk.LabelFrame(r, text="Ventoy bootloader")
        vf.pack(fill="x", **pad)
        self.ventoy_var = tk.StringVar(value="-")
        ttk.Label(vf, textvariable=self.ventoy_var).pack(side="left", padx=8, pady=6)
        self.ventoy_sel = tk.BooleanVar(value=False)
        self.ventoy_chk = ttk.Checkbutton(vf, text="Update Ventoy (your images are not touched)",
                                          variable=self.ventoy_sel, state="disabled", command=self._refresh_buttons)
        self.ventoy_chk.pack(side="right", padx=8)

        tf = ttk.LabelFrame(r, text="Images on the stick  (click ☐ to select, double-click to pick another edition)")
        tf.pack(fill="both", expand=True, **pad)
        cols = ("sel", "file", "product", "installed", "available", "size", "status")
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", selectmode="browse")
        widths = dict(sel=34, file=330, product=130, installed=110, available=300, size=80, status=200)
        heads = dict(sel="", file="File", product="Product", installed="Installed", available="Available",
                     size="Size", status="Status")
        for c in cols:
            self.tree.heading(c, text=heads[c])
            self.tree.column(c, width=widths[c], stretch=c in ("file", "available", "status"),
                             anchor="center" if c == "sel" else ("e" if c == "size" else "w"))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("update", foreground="#0a5d00")
        self.tree.tag_configure("muted", foreground="#777")
        self.tree.tag_configure("error", foreground="#a00000")
        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<Double-1>", self.on_tree_double)
        self.tree.bind("<Button-3>", self.on_tree_menu)

        of = ttk.Frame(r)
        of.pack(fill="x", **pad)
        self.opt_major = tk.BooleanVar(value=False)
        self.opt_delete = tk.BooleanVar(value=True)
        self.opt_json = tk.BooleanVar(value=True)
        self.opt_keep = tk.BooleanVar(value=False)
        ttk.Checkbutton(of, text="Allow major upgrades (e.g. 24.04 → 26.04)", variable=self.opt_major,
                        command=self.on_major_toggled).pack(side="left")
        ttk.Checkbutton(of, text="Delete old image", variable=self.opt_delete).pack(side="left", padx=10)
        ttk.Checkbutton(of, text="Fix paths in ventoy.json", variable=self.opt_json).pack(side="left")
        ttk.Checkbutton(of, text="Keep downloads on PC", variable=self.opt_keep).pack(side="left", padx=10)
        ttk.Button(of, text="Select none", command=lambda: self.select_all(False)).pack(side="right")
        ttk.Button(of, text="Select all updates", command=lambda: self.select_all(True)).pack(side="right", padx=4)

        bf = ttk.Frame(r)
        bf.pack(fill="x", **pad)
        self.btn_update = ttk.Button(bf, text="Update selected", command=self.start_update, state="disabled")
        self.btn_update.pack(side="left")
        self.btn_cancel = ttk.Button(bf, text="Cancel", command=self.on_cancel, state="disabled")
        self.btn_cancel.pack(side="left", padx=4)
        self.progress = ttk.Progressbar(bf, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=8)
        self.status_var = tk.StringVar(value="")
        ttk.Label(r, textvariable=self.status_var).pack(fill="x", padx=10)

        lf = ttk.Frame(r)
        lf.pack(fill="both", padx=8, pady=(0, 8))
        self.logbox = tk.Text(lf, height=8, wrap="word", state="disabled", font=("Consolas", 9))
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=lsb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # ------------------------------------------------------------ thread plumbing

    def post(self, kind, *args):
        self.q.put((kind, args))

    def run_bg(self, fn, *args):
        self.busy = True
        self.cancel.clear()
        self._refresh_buttons()

        def wrapper():
            try:
                fn(*args)
            except Cancelled:
                self.post("log", "Cancelled.")
            except Exception as e:  # noqa: BLE001
                self.post("log", f"ERROR: {e}")
                self.post("log", traceback.format_exc().rstrip())
            finally:
                self.post("idle")

        threading.Thread(target=wrapper, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, args = self.q.get_nowait()
                getattr(self, f"_on_{kind}")(*args)
        except queue.Empty:
            pass
        self.root.after(100, self._pump)

    def log(self, text):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", time.strftime("%H:%M:%S  ") + text + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _on_log(self, text):
        self.log(text)

    def _on_status(self, text):
        self.status_var.set(text)

    def _on_progress(self, pct, text):
        if pct is None:
            self.progress.configure(mode="indeterminate")
            self.progress.step(2)
        else:
            self.progress.configure(mode="determinate", value=pct)
        self.status_var.set(text)

    def _on_idle(self):
        self.busy = False
        self.progress.configure(mode="determinate", value=0)
        self._refresh_buttons()

    # ------------------------------------------------------------ drives

    def rescan(self):
        if self.busy:
            return
        self.status_var.set("Looking for Ventoy sticks...")
        self.run_bg(self._bg_rescan)

    def _bg_rescan(self):
        self.post("drives", find_ventoy_drives())

    def _on_drives(self, drives: list[VentoyDrive]):
        prev = self.drive.identity if self.drive else None
        self.drives = drives
        self.drive_box["values"] = [d.describe() for d in drives]
        if not drives:
            self.drive = None
            self.drive_var.set("")
            self.info_var.set("No Ventoy stick found. Plug one in and click “Rescan sticks”.")
            self.ventoy_var.set("-")
            self._clear_tree()
            self.status_var.set("")
            return
        idx = next((i for i, d in enumerate(drives) if d.identity == prev), 0)
        self.drive_box.current(idx)
        self.on_drive_selected(auto_check=True)

    def on_drive_selected(self, auto_check=True):
        i = self.drive_box.current()
        if i < 0 or i >= len(self.drives):
            return
        d = self.drive = self.drives[i]
        sb = {True: "on", False: "off", None: "?"}[d.secure_boot]
        info = (f"{d.data_label or 'Ventoy'} ({d.data_fs}) · {human_size(d.data_free)} free of "
                f"{human_size(d.data_size)} · {d.partition_style} · Secure Boot {sb} · disk {d.disk_number}")
        if d.notes:
            info += "  ⚠ " + " ".join(d.notes)
        self.info_var.set(info)
        self.ventoy_var.set(f"Installed: {d.version or 'unknown'}")
        self.ventoy_sel.set(False)
        self.ventoy_chk.configure(state="disabled")
        self._clear_tree()
        if auto_check and not self.busy:
            self.check()
        elif auto_check:
            self.root.after(300, lambda: self.on_drive_selected(auto_check=True) if self.drive is d else None)

    # ------------------------------------------------------------ checking

    def check(self):
        if self.busy or not self.drive:
            return
        clear_http_cache()
        self._clear_tree()
        self.run_bg(self._bg_check, self.drive)

    def _bg_check(self, drive: VentoyDrive):
        self.post("status", "Checking for Ventoy updates...")
        try:
            self.post("ventoy", latest_ventoy())
        except Exception as e:  # noqa: BLE001
            self.post("log", f"Could not check the latest Ventoy release: {e}")
        if not drive.root:
            self.post("status", "The data partition has no drive letter - cannot scan images.")
            return
        self.post("status", f"Scanning {drive.root} ...")
        images = scan_images(drive.root, self.providers)
        self.post("images", images)
        done = [0]

        def on_result(res):
            done[0] += 1
            self.post("result", res)
            self.post("progress", done[0] / max(len(images), 1) * 100, f"Checked {done[0]} of {len(images)} images")

        results = check_images(images, on_result=on_result)
        n = sum(1 for r in results if r.status == Status.UPDATE)
        self.post("status", f"Check finished: {len(images)} images, {n} with updates.")

    def _on_ventoy(self, rel: VentoyRelease):
        self.ventoy_rel = rel
        d = self.drive
        if not d:
            return
        if rel.newer_than(d.version):
            self.ventoy_var.set(f"Installed: {d.version or 'unknown'}   →   Latest: {rel.version}")
            self.ventoy_chk.configure(state="normal")
            self.ventoy_sel.set(d.version is not None)
        else:
            self.ventoy_var.set(f"Installed: {d.version}   (latest: {rel.version}, up to date)")
        self._refresh_buttons()

    def _on_images(self, images):
        self._clear_tree()
        for i, img in enumerate(images):
            iid = f"i{i}"
            self.tree.insert("", "end", iid=iid, values=(
                CHECK_NA, img.relpath, img.provider.name if img.provider else "",
                display_version(img.version, img.rev) if img.version else "", "",
                human_size(img.size), "Checking..."), tags=("muted",))
        self._image_iids = {img.path: f"i{i}" for i, img in enumerate(images)}

    def _on_result(self, res: CheckResult):
        iid = self._image_iids.get(res.image.path)
        if not iid:
            return
        self.results[iid] = res
        if res.status == Status.UPDATE and res.target(self.opt_major.get()):
            self.selected.add(iid)
        self._render_row(iid)
        self._refresh_buttons()

    def _target(self, iid) -> Release | None:
        if iid in self.override:
            return self.override[iid]
        res = self.results.get(iid)
        return res.target(self.opt_major.get()) if res else None

    def _render_row(self, iid):
        res = self.results[iid]
        tgt = self._target(iid)
        if tgt is None:
            self.selected.discard(iid)
        sel = (CHECK_ON if iid in self.selected else CHECK_OFF) if tgt else CHECK_NA
        if iid in self.override:
            status = "Replace with chosen edition"
        else:
            status = res.describe(self.opt_major.get())
        avail = tgt.filename if tgt else (res.latest.filename if res.latest else "")
        if res.status in (Status.MANUAL, Status.ERROR) and res.message:
            avail = res.message
        elif not tgt and res.status in (Status.EDITION, Status.UNVERSIONED) and res.alternatives:
            avail = f"(double-click to pick one of {len(res.alternatives)} editions)"
        if tgt:
            tag = "update"
        elif res.status == Status.ERROR:
            tag = "error"
        elif res.status in (Status.UNKNOWN, Status.MANUAL):
            tag = "muted"
        else:
            tag = ""
        vals = list(self.tree.item(iid, "values"))
        vals[0], vals[4], vals[6] = sel, avail, status
        self.tree.item(iid, values=vals, tags=(tag,))

    def _clear_tree(self):
        self.tree.delete(*self.tree.get_children())
        self.results.clear()
        self.override.clear()
        self.selected.clear()
        self._image_iids = {}
        self._refresh_buttons()

    # ------------------------------------------------------------ selection

    def on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.tree.identify_row(event.y)
        if self.tree.identify_column(event.x) != "#1" or not iid or self.busy:
            return
        if self._target(iid) is None:
            return
        self.selected.symmetric_difference_update({iid})
        self._render_row(iid)
        self._refresh_buttons()

    def on_tree_double(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and iid in self.results and not self.busy and self.tree.identify_column(event.x) != "#1":
            self.choose_edition(iid)

    def on_tree_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.results:
            return
        self.tree.selection_set(iid)
        res = self.results[iid]
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Choose edition / version...", command=lambda: self.choose_edition(iid),
                      state="normal" if res.alternatives and not self.busy else "disabled")
        if iid in self.override:
            m.add_command(label="Reset to automatic choice", command=lambda: self._reset_override(iid))
        hp = res.image.provider.homepage if res.image.provider else ""
        m.add_command(label="Open download page", command=lambda: webbrowser.open(hp),
                      state="normal" if hp else "disabled")
        m.tk_popup(event.x_root, event.y_root)

    def _reset_override(self, iid):
        self.override.pop(iid, None)
        self._render_row(iid)
        self._refresh_buttons()

    def choose_edition(self, iid):
        res = self.results[iid]
        if not res.alternatives:
            if res.status == Status.MANUAL and res.message:
                if messagebox.askyesno("Manual download", f"{res.product} has no direct download source.\n\n"
                                       f"Open {res.message} in your browser?"):
                    webbrowser.open(res.message)
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Choose replacement")
        dlg.transient(self.root)
        dlg.grab_set()
        ttk.Label(dlg, text=f"Replace  {res.image.filename}  with:", style="Title.TLabel").pack(anchor="w", padx=10, pady=(10, 4))
        lb = tk.Listbox(dlg, width=80, height=min(16, len(res.alternatives)), activestyle="dotbox")
        for rel in res.alternatives:
            lb.insert("end", f"{rel.filename}" + (f"    ({human_size(rel.size)})" if rel.size else ""))
        lb.pack(fill="both", expand=True, padx=10)
        cur = self._target(iid)
        if cur is not None:
            for i, rel in enumerate(res.alternatives):
                if rel.filename == cur.filename:
                    lb.selection_set(i)
                    lb.see(i)

        def ok():
            sel = lb.curselection()
            if sel:
                self.override[iid] = res.alternatives[sel[0]]
                self.selected.add(iid)
                self._render_row(iid)
                self._refresh_buttons()
            dlg.destroy()

        bf = ttk.Frame(dlg)
        bf.pack(fill="x", padx=10, pady=10)
        ttk.Button(bf, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(bf, text="Use selected", command=ok).pack(side="right", padx=6)
        lb.bind("<Double-1>", lambda e: ok())

    def select_all(self, on: bool):
        for iid in self.results:
            if on and self._target(iid):
                self.selected.add(iid)
            else:
                self.selected.discard(iid)
            self._render_row(iid)
        if self.ventoy_chk.instate(["!disabled"]):
            self.ventoy_sel.set(on)
        self._refresh_buttons()

    def on_major_toggled(self):
        for iid, res in self.results.items():
            if res.status == Status.UPDATE and self._target(iid):
                self.selected.add(iid)
            self._render_row(iid)
        self._refresh_buttons()

    def _refresh_buttons(self):
        n = len(self.selected) + (1 if self.ventoy_sel.get() else 0)
        busy = self.busy
        self.btn_update.configure(text=f"Update selected ({n})", state="normal" if n and not busy and self.drive else "disabled")
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        for b in (self.btn_check, self.btn_rescan):
            b.configure(state="disabled" if busy else "normal")
        self.drive_box.configure(state="disabled" if busy else "readonly")

    # ------------------------------------------------------------ updating

    def start_update(self):
        d = self.drive
        if self.busy or not d:
            return
        jobs = [(self.results[iid].image, self._target(iid)) for iid in self.tree.get_children()
                if iid in self.selected and self._target(iid) is not None]
        do_ventoy = bool(self.ventoy_sel.get() and self.ventoy_rel)
        if not jobs and not do_ventoy:
            return
        lines = []
        if do_ventoy:
            lines.append(f"• Update Ventoy on disk {d.disk_number} ({d.model}) from {d.version or '?'} to "
                         f"{self.ventoy_rel.version}. Windows will ask for administrator permission.")
        total = sum(r.size or 0 for _, r in jobs)
        for img, rel in jobs:
            lines.append(f"• {img.relpath}  →  {rel.filename}")
        opts = UpdateOptions(delete_old=self.opt_delete.get(), fix_ventoy_json=self.opt_json.get(),
                             keep_downloads=self.opt_keep.get())
        if jobs:
            lines.append("")
            lines.append(f"Download size: about {human_size(total)}." if total else "")
            lines.append("Old images will be deleted after the new one is verified and copied."
                         if opts.delete_old else "Old images will be kept.")
        if not messagebox.askokcancel("Confirm update", "\n".join(l for l in lines if l is not None)):
            return
        self.run_bg(self._bg_update, d, do_ventoy, jobs, opts)

    def _bg_update(self, drive: VentoyDrive, do_ventoy: bool, jobs, opts: UpdateOptions):
        failures: list[str] = []
        ok = 0
        log = lambda t: self.post("log", t)  # noqa: E731
        # Images first: Ventoy2Disk may briefly remount the stick's volumes, so it runs last.
        for n, (img, rel) in enumerate(jobs, 1):
            if self.cancel.is_set():
                raise Cancelled()
            self.post("status", f"[{n}/{len(jobs)}] {rel.filename}")
            try:
                update_image(drive.root, img, rel, opts, log=log,
                             progress=Progress(self.post, f"[{n}/{len(jobs)}] {rel.filename}"), cancel=self.cancel)
                ok += 1
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                failures.append(f"{img.relpath}: {e}")
                log(f"FAILED {img.relpath}: {e}")
        if do_ventoy:
            if self.cancel.is_set():
                raise Cancelled()
            try:
                update_ventoy(drive, self.ventoy_rel, log=log,
                              progress=Progress(self.post, f"Ventoy {self.ventoy_rel.version}"), cancel=self.cancel)
                ok += 1
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                failures.append(f"Ventoy: {e}")
                log(f"Ventoy update FAILED: {e}")
        self.post("finished", ok, failures)

    def _on_finished(self, ok: int, failures: list[str]):
        if failures:
            messagebox.showwarning("Update finished with errors",
                                   f"{ok} item(s) updated, {len(failures)} failed:\n\n" + "\n".join(failures[:10]))
        else:
            messagebox.showinfo("Update finished", f"{ok} item(s) updated successfully.")
        self.root.after(200, self.rescan)

    def on_cancel(self):
        if self.busy:
            self.cancel.set()
            self.status_var.set("Cancelling after the current step... (a running Ventoy update cannot be interrupted)")

    def on_close(self):
        if self.busy and not messagebox.askyesno("Quit", "An operation is running. Cancel it and quit?"):
            return
        self.cancel.set()
        self.root.destroy()


def main():
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()
