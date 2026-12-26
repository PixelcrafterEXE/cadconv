"""Files (Nautilus) context menu: "Convert to" for CAD files, using cadconv.

Right-click one or more CAD files -> Convert to -> STEP / IGES / BREP / STL /
OBJ / 3MF / FreeCAD. The result is written next to each file (an existing
result is never overwritten: the file is skipped and the notification says
so). SolidWorks parts converted to FreeCAD get their feature history.
Conversion runs in the background. Meanwhile the window shows a spinner, the
current step and a Cancel button; a message or notification tells the outcome.
"""
import os
import shutil
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk, Nautilus, Pango  # noqa: E402

PROGRESS = "cadconv: PROGRESS "

# what cadconv reads: FreeCAD importers, InventorLoader (Inventor, ACIS), and
# cadmpeg (SolidWorks; and as fallback CATIA, NX/Creo, Solid Edge, IronCAD,
# Alibre, Rhino, Fusion 360, eDrawings, PVZ, USD)
INPUTS = {
    "step", "stp", "stpz", "iges", "igs", "brep", "brp", "stl", "obj", "3mf", "ply", "off",
    "fcstd", "glb", "gltf", "dae",
    "ipt", "iam", "sat", "sab", "smt", "smb",
    "sldprt", "sldasm", "eprt", "easm",
    "catpart", "prt", "par", "psm", "asm", "ics", "ad_prt", "ad_asm", "3dm", "f3d", "f3z", "pvz",
    "usd", "usda", "usdc", "usdz",
}
SOLID_ONLY = {"stl", "obj", "3mf", "ply", "off", "glb", "gltf", "dae"}   # meshes: no B-rep to write
TARGETS = [  # (extension, label)
    ("step", "STEP (.step)"),
    ("iges", "IGES (.iges)"),
    ("brep", "OpenCASCADE BREP (.brep)"),
    ("stl", "STL mesh (.stl)"),
    ("obj", "OBJ mesh (.obj)"),
    ("3mf", "3MF (.3mf)"),
    ("fcstd", "FreeCAD (.FCStd)"),
]
SAME = {"stp": "step", "igs": "iges", "brp": "brep", "stpz": "step"}


def _path(f):
    loc = f.get_location()
    return loc.get_path() if loc else None


def _ext(p):
    """Lower-case extension; Creo version suffixes (part.prt.5) are skipped."""
    parts = os.path.basename(p).lower().split(".")
    while len(parts) > 2 and parts[-1].isdigit():
        parts.pop()
    return parts[-1] if len(parts) > 1 else ""


def _notify(title, body, icon="document-save"):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "Files", "-i", icon, title, body])


def _find(widget, kind):
    """The first widget of that kind inside another one."""
    if isinstance(widget, kind):
        return widget
    child = widget.get_first_child()
    while child:
        found = _find(child, kind)
        if found:
            return found
        child = child.get_next_sibling()
    return None


class Job:
    """One conversion. While it runs, the Files window shows a spinner, what is
    being done, the elapsed time and a Cancel button. If that isn't possible, or
    the window is closed meanwhile, a notification tells the outcome."""

    def __init__(self, fmt, paths):
        self.fmt, self.paths = fmt, paths
        n = len(paths)
        self.what = os.path.basename(paths[0]) if n == 1 else f"{n} files"
        self.proc = None
        self.cancelled = False
        self.step = "starting"
        self.began = time.monotonic()
        self.app = Gtk.Application.get_default()
        self.window = self.app.get_active_window() if self.app else None
        self.overlay = self.toast = self.label = None
        if self.app:
            self.app.hold()                 # Files must not quit before it is done
        try:
            self._show()
        except Exception as e:              # Files may have changed: never fail because of this
            print(f"cadconv: {e}")
            self.toast = None
        if not self.toast:
            _notify(f"Converting {self.what} to {fmt.upper()}", "This runs in the background.", "emblem-synchronizing")
        self.timer = GLib.timeout_add(250, self._tick)
        threading.Thread(target=self._run, daemon=True).start()

    def _show(self):
        self.overlay = _find(self.window, Adw.ToastOverlay) if self.window else None
        if not self.overlay:
            return
        box = Gtk.Box(spacing=12)
        spinner = Gtk.Spinner(spinning=True)
        self.label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, css_classes=["numeric"])
        box.append(spinner)
        box.append(self.label)
        self.toast = Adw.Toast(custom_title=box, timeout=0, button_label="Cancel", priority=Adw.ToastPriority.HIGH)
        self.toast.connect("button-clicked", lambda _t: self.cancel())
        self.toast.connect("dismissed", self._on_dismissed)
        self._tick()
        self.overlay.add_toast(self.toast)

    def _on_dismissed(self, _toast):
        self.toast = None                   # it goes on, a notification tells the outcome

    def _tick(self):
        if self.label:
            s = int(time.monotonic() - self.began)
            self.label.set_label(f"{self.what} → {self.fmt.upper()}: {self.step} … {s // 60}:{s % 60:02}")
        return True

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def _run(self):
        """In a thread: nothing here may touch the window."""
        lines, error = [], None
        try:
            exe = shutil.which("cadconv")
            if not exe:
                raise RuntimeError("cadconv is not installed")
            self.proc = subprocess.Popen([exe, "--progress", "-t", self.fmt, *self.paths], text=True, errors="replace",
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if self.cancelled:
                self.proc.terminate()
            for line in self.proc.stdout:
                line = line.rstrip("\n")
                if line.startswith(PROGRESS):
                    count, step = line[len(PROGRESS):].split(" ", 1)
                    self.step = step if len(self.paths) == 1 else f"{count.replace('/', ' of ')}, {step}"
                else:
                    lines.append(line)
            self.proc.wait()
        except Exception as e:
            error = str(e)
        GLib.idle_add(self._done, lines, error)

    def _done(self, lines, error):
        GLib.source_remove(self.timer)
        shown = self.toast is not None and self.window.get_mapped()
        if self.toast:
            self.toast.dismiss()
        try:
            self._report(lines, error, shown)
        finally:
            if self.app:
                self.app.release()
        return False

    def _report(self, lines, error, shown):
        lines = [ln for ln in lines if ln.startswith("cadconv:")]
        ok = [ln for ln in lines if ln.startswith("cadconv: OK")]
        fail = [ln[len("cadconv: FAIL "):] for ln in lines if ln.startswith("cadconv: FAIL")]
        skip = [ln for ln in lines if ln.startswith("cadconv: SKIP")]
        notes = [ln.split("sw: ", 1)[1] for ln in lines if "sw: history " in ln]
        if self.cancelled:
            body = ["Cancelled"] + ([f"{len(ok)} converted before that"] if ok else [])
        elif error:
            body = ["Failed: " + error]
        else:
            body = []
            if ok:
                body.append(f"{len(ok)} converted" if len(self.paths) > 1 else "converted")
            if skip:
                body.append(f"{len(skip)} skipped (result exists)" if len(self.paths) > 1 else "skipped, the result exists")
            for ln in fail[:3]:
                body.append("Failed: " + ln.replace(os.path.dirname(self.paths[0]) + "/", ""))
            body += notes[:3]
        bad = bool(error or fail) and not self.cancelled
        # a short result fits into the window, unless the user looks at something else
        if shown and self.window.is_active() and not bad and not notes:
            toast = Adw.Toast(title=f"{self.what} → {self.fmt.upper()}: {', '.join(body) or 'nothing to do'}", use_markup=False)
            self.overlay.add_toast(toast)
            return
        if self.cancelled:
            return
        _notify(f"{self.what} → {self.fmt.upper()}" + (" failed" if bad and not ok else ""),
                "\n".join(body) or "nothing to do", "dialog-error" if bad and not ok else "document-save")


class CadconvMenu(GObject.GObject, Nautilus.MenuProvider):
    def _activate(self, _item, fmt, paths):
        Job(fmt, paths)

    def get_file_items(self, *args):
        files = args[-1]
        paths = []
        for f in files:
            if f.is_directory():
                return []
            p = _path(f)
            if not p or _ext(p) not in INPUTS:
                return []
            paths.append(p)
        if not paths or not shutil.which("cadconv"):
            return []
        exts = {SAME.get(_ext(p), _ext(p)) for p in paths}
        top = Nautilus.MenuItem(name="Cadconv::ConvertTo", label="Convert to")
        sub = Nautilus.Menu()
        top.set_submenu(sub)
        meshes_only = exts <= SOLID_ONLY
        for fmt, label in TARGETS:
            if exts == {fmt}:
                continue                   # converting to its own format
            if meshes_only and fmt in ("step", "iges", "brep"):
                label += " – as mesh faces"
            if fmt == "fcstd" and exts & {"sldprt"}:
                label = "FreeCAD (.FCStd) with feature history"
            item = Nautilus.MenuItem(name=f"Cadconv::To::{fmt}", label=label)
            item.connect("activate", self._activate, fmt, paths)
            sub.append_item(item)
        return [top]
