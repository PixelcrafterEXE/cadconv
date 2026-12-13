"""Files (Nautilus) context menu: "Convert to" for CAD files, using cadconv.

Right-click one or more CAD files -> Convert to -> STEP / IGES / BREP / STL /
OBJ / 3MF / FreeCAD. The result is written next to each file (an existing
result is never overwritten: the file is skipped and the notification says
so). SolidWorks parts converted to FreeCAD get their feature history.
Conversion runs in the background; a notification reports the outcome.
"""
import os
import shutil
import subprocess
import threading

from gi.repository import GObject, Nautilus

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


def _convert(fmt, paths):
    exe = shutil.which("cadconv")
    if not exe:
        _notify("Conversion failed", "cadconv is not installed", "dialog-error")
        return
    n = len(paths)
    what = os.path.basename(paths[0]) if n == 1 else f"{n} files"
    _notify(f"Converting {what} to {fmt.upper()}", "This runs in the background.", "emblem-synchronizing")
    try:
        r = subprocess.run([exe, "-t", fmt, *paths], capture_output=True, text=True, errors="replace")
    except Exception as e:
        _notify("Conversion failed", str(e), "dialog-error")
        return
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("cadconv:")]
    ok = [ln for ln in lines if ln.startswith("cadconv: OK")]
    fail = [ln[len("cadconv: FAIL "):] for ln in lines if ln.startswith("cadconv: FAIL")]
    skip = [ln for ln in lines if ln.startswith("cadconv: SKIP")]
    notes = [ln.split("sw: ", 1)[1] for ln in lines if "sw: history " in ln]
    body = []
    if ok:
        body.append(f"{len(ok)} converted")
    if skip:
        body.append(f"{len(skip)} skipped (result exists)")
    for ln in fail[:3]:
        body.append("Failed: " + ln.replace(os.path.dirname(paths[0]) + "/", ""))
    body += notes[:3]
    _notify(f"{what} → {fmt.upper()}" + (" failed" if fail and not ok else ""),
            "\n".join(body) or "nothing to do", "dialog-error" if fail and not ok else "document-save")


class CadconvMenu(GObject.GObject, Nautilus.MenuProvider):
    def _activate(self, _item, fmt, paths):
        threading.Thread(target=_convert, args=(fmt, paths), daemon=True).start()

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
