# Runs inside freecadcmd. Args come via CADCONV_ARGS (JSON).
import os, sys, json, traceback
args = json.loads(os.environ["CADCONV_ARGS"])
import FreeCAD

GUI_MODULES = {"importerIL"}          # importers that need FreeCADGui
gui_up = False
def ensure_gui():
    global gui_up
    if gui_up: return
    from PySide import QtWidgets
    global _qapp
    _qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication(['cadconv'])
    import FreeCADGui
    FreeCADGui.setupWithoutGUI()
    class _Stub: ActiveView = None
    if not hasattr(FreeCADGui, 'ActiveDocument'): FreeCADGui.ActiveDocument = _Stub()
    if not hasattr(FreeCADGui, 'SendMsgToActiveView'): FreeCADGui.SendMsgToActiveView = lambda *a: None
    gui_up = True
    # InventorLoader: never ask, always use the ACIS (SAT) B-rep data
    try:
        import importerUtils, Import_IPT, importerSAT
        S = importerUtils.STRATEGY_SAT
        for m in (importerUtils, Import_IPT):
            m.chooseImportStrategy = lambda: (importerUtils.setStrategy(S), S)[1]
        for m in (importerUtils, importerSAT):
            m.chooseImportStrategyAcis = lambda: (importerUtils.setStrategy(S), S)[1]
        import importerF3D; importerF3D.chooseImportStrategyAcis = importerSAT.chooseImportStrategyAcis
    except Exception: traceback.print_exc()

def file_ext(path):
    """Lower-case extension; Creo/Pro-E version suffixes (part.prt.5) are skipped."""
    base = os.path.basename(path).lower()
    parts = base.split(".")
    while len(parts) > 2 and parts[-1].isdigit():
        parts.pop()
    return parts[-1] if len(parts) > 1 else ""

def modules(kind, ext):
    fn = FreeCAD.getImportType if kind == "in" else FreeCAD.getExportType
    r = fn(ext)
    return [r] if isinstance(r, str) else list(r or [])

# ---------------------------------------------------------------------------
# ACIS route: Inventor .ipt (incl. 2027+ zstd segments) and .sat/.sab
#   ipt -> extract embedded ACIS SAB blobs -> InventorLoader Acis2Step -> solids
# ---------------------------------------------------------------------------
import re, tempfile, zlib
ACIS_END = re.compile(rb"\x0e\x03End\x0e\x02of\x0e[\x03\x04](?:ASM|ACIS)\x0d\x04data")

def _segments(path):
    import olefile
    ole = olefile.OleFileIO(path)
    for s in ole.listdir():
        d = ole.openstream(s).read()
        i = d.find(b"\x28\xb5\x2f\xfd")                      # zstd (Inventor 2027+)
        if i >= 0:
            try:
                from compression import zstd
                yield zstd.decompress(d[i:]); continue
            except Exception: pass
        if b"BinaryFile" in d:                                # stored raw
            yield d; continue
        for j in range(min(len(d) - 2, 512)):                # zlib (older Inventor)
            if d[j] == 0x78 and d[j+1] in (0x01, 0x5e, 0x9c, 0xda):
                try: yield zlib.decompressobj().decompress(d[j:]); break
                except Exception: pass

def extract_sab(path, tmp):
    blobs = []
    for x in _segments(path):
        for m in re.finditer(rb"(?:ACIS BinaryFile|ASM BinaryFile[48])", x):
            e = ACIS_END.search(x, m.start())
            if not e: continue
            f = os.path.join(tmp, f"body{len(blobs)}.sab")
            open(f, "wb").write(x[m.start():e.end()]); blobs.append(f)
    return blobs

def acis_to_shapes(sabfile):
    ensure_gui()
    import Part, importerSAT, Acis, Acis2Step
    ok = importerSAT.readText(sabfile) if sabfile.lower().endswith(".sat") else importerSAT.readBinary(sabfile)
    if not ok: raise RuntimeError("ACIS reader failed")
    acis = Acis.getReader()
    stp = Acis2Step.export(acis.name, acis.header, importerSAT.resolveNodes(acis))
    Acis.releaseMemory()
    s = Part.read(stp)
    solids = list(s.Solids)
    for sh in s.Shells:
        if sh.isClosed() and not any(sh.isSame(x) for so in solids for x in so.Shells):
            so = Part.Solid(sh)
            if so.Volume < 0: so.reverse()
            if so.isValid(): solids.append(so)
    return solids, s

def load_acis(path):
    import Part
    tmp = tempfile.mkdtemp(prefix="cadconv_")
    ext = os.path.splitext(path)[1][1:].lower()
    if ext == "ipt":
        sabs = extract_sab(path, tmp)
    else:   # copy so the addon's dump folder lands in tmp, not next to the input
        import shutil; sabs = [shutil.copy(path, os.path.join(tmp, "body0." + ext))]
    try:
        return _load_acis(path, sabs)
    finally:
        import shutil; shutil.rmtree(tmp, True)

def _load_acis(path, sabs):
    import Part
    if not sabs: raise RuntimeError("no ACIS geometry found in file")
    solids, loose = [], []
    for f in sabs:
        try:
            so, raw = acis_to_shapes(f)
            solids += so
            if not so: loose.append(raw)
        except Exception as e:
            if args.get("verbose"): traceback.print_exc()
    doc = FreeCAD.newDocument("cadconv")
    name = os.path.splitext(os.path.basename(path))[0]
    if solids:      # the real part body; drop sketch/work-surface blobs
        for k, so in enumerate(solids):
            doc.addObject("Part::Feature", name if len(solids) == 1 else f"{name}_{k+1}").Shape = so
    elif loose:
        doc.addObject("Part::Feature", name).Shape = Part.Compound(loose)
    else:
        raise RuntimeError("ACIS geometry could not be converted")
    doc.recompute()
    return doc

# ---------------------------------------------------------------------------
# Inventor assemblies (.iam): occurrences from UFRxDoc + placements from the
# masked Transformation3D records in the assembly segments; parts loaded
# recursively (sub-assemblies supported) and placed.
# ---------------------------------------------------------------------------
import struct, math

def _iam_segments(path):
    import olefile
    ole = olefile.OleFileIO(path)
    for s in ole.listdir():
        if s[0] != "RSeStorage" or not s[-1].startswith("B"): continue
        d = ole.openstream(s).read()
        i = d.find(b"\x28\xb5\x2f\xfd")
        if i >= 0:
            from compression import zstd; d = zstd.decompress(d[i:])
        elif d[18:19] == b"\x78":
            d = zlib.decompressobj().decompress(d[18:])
        yield s[-1], d

def _decode_tr(d, i):
    """Inventor Transformation3D: u16 values-mask, u16 zero/sign-mask, then float64s. cm."""
    d1, d2 = struct.unpack_from("<HH", d, i); i += 4
    for j in (12, 13, 14):                       # last row must be 0 0 0 1
        if not (d2 & (1 << j)) or d1 & (1 << j): return None
    if not (d1 & (1 << 15)) or d2 & (1 << 15): return None
    m = [[0.0] * 4 for _ in range(4)]
    for r in range(4):
        for c in range(4):
            b = 1 << (c + 4 * r)
            if d2 & b: v = -1.0 if d1 & b else 0.0
            elif d1 & b: v = 1.0
            else:
                if i + 8 > len(d): return None
                v = struct.unpack_from("<d", d, i)[0]; i += 8
                if not math.isfinite(v) or abs(v) > 1e5: return None
            m[r][c] = v
    R = [m[r][:3] for r in range(3)]
    for a in range(3):
        if abs(sum(x * x for x in R[a]) - 1) > 1e-6: return None
        for b in range(a + 1, 3):
            if abs(sum(R[a][k] * R[b][k] for k in range(3))) > 1e-6: return None
    return m, i

def _iam_transforms(path):
    out = []
    for name, d in _iam_segments(path):
        trs, off = [], 0
        while off < len(d) - 4:
            r = _decode_tr(d, off)
            if r: trs.append(r[0]); off = r[1]
            else: off += 1
        out.append((name, trs))
    return out

def _iam_occurrences(path):
    """[(document name, referenced file path)] in occurrence order, from UFRxDoc."""
    import olefile
    u = olefile.OleFileIO(path).openstream("UFRxDoc").read()
    def strings(tag):
        res = []
        for m in re.finditer(re.escape(bytes([0x01, tag, 0x01, 0, 0, 0, tag])), u):
            n = struct.unpack_from("<I", u, m.end())[0]
            if 0 < n < 1024:
                res.append((m.start(), u[m.end()+4:m.end()+4+2*n].decode("utf-16-le", "replace")))
        return res
    paths = []
    for m in re.finditer(rb"((?:[\x20-\x7e]\x00){4,})", u):
        s = m.group(1).decode("utf-16-le")
        if re.search(r"\.(ipt|iam)$", s, re.I) and s.lower() not in [p.lower() for p in paths]:
            paths.append(s)
    paths = [p for p in paths[1:]] if paths and re.search(r"\.iam$", paths[0], re.I) else paths  # [0] = itself
    by_stem = {}
    for p in paths:
        by_stem.setdefault(re.split(r"[\\/]", p)[-1].rsplit(".", 1)[0].lower(), p)
    occ = [(name, by_stem[name.lower()]) for _, name in strings(0x05) if name.lower() in by_stem]
    return occ, paths

def _find_local(ref, base):
    fn = re.split(r"[\\/]", ref)[-1].lower()
    for root, _, files in os.walk(base):
        for f in files:
            if f.lower() == fn: return os.path.join(root, f)
    return None

_shape_cache = {}
def part_shape(path):
    """Shape (compound of solids) for any input file, cached."""
    import Part
    key = os.path.abspath(path)
    if key in _shape_cache: return _shape_cache[key]
    ext = os.path.splitext(path)[1][1:].lower()
    if ext == "iam":
        shapes = [s for _, s in assemble(path)]
    else:
        doc = load(path)
        shapes = [o.Shape for o in roots(doc) if hasattr(o, "Shape")]
        FreeCAD.closeDocument(doc.Name)
    sh = shapes[0] if len(shapes) == 1 else Part.Compound(shapes)
    _shape_cache[key] = sh
    return sh

def assemble(path, depth=0):
    if depth > 10: raise RuntimeError("assembly nesting too deep")
    occ, refs = _iam_occurrences(path)
    if not occ: raise RuntimeError("no component occurrences found in assembly")
    segs = _iam_transforms(path)
    trs = next((t for _, t in segs if len(t) == len(occ)), None)
    if trs is None:
        raise RuntimeError(f"found {len(occ)} occurrences but no matching placement table "
                           f"(transform counts per segment: {[len(t) for _, t in segs if t]})")
    base = os.path.dirname(os.path.abspath(path))
    missing = sorted({r for _, r in occ if not _find_local(r, base)})
    if missing:
        raise RuntimeError("referenced files not found under " + base + ": " +
                           ", ".join(re.split(r"[\\/]", r)[-1] for r in missing))
    result, count = [], {}
    for (name, ref), m in zip(occ, trs):
        sh = part_shape(_find_local(ref, base)).copy()
        mat = FreeCAD.Matrix(m[0][0], m[0][1], m[0][2], m[0][3] * 10.0,   # cm -> mm
                             m[1][0], m[1][1], m[1][2], m[1][3] * 10.0,
                             m[2][0], m[2][1], m[2][2], m[2][3] * 10.0,
                             0, 0, 0, 1)
        sh.transformShape(mat)
        count[name] = count.get(name, 0) + 1
        result.append((f"{name}:{count[name]}", sh))
    return result

def load_iam(path):
    doc = FreeCAD.newDocument("cadconv")
    asm = doc.addObject("App::Part", "Assembly")
    asm.Label = os.path.splitext(os.path.basename(path))[0]
    for name, sh in assemble(path):
        o = doc.addObject("Part::Feature", "Part")
        o.Label = name; o.Shape = sh
        asm.addObject(o)
    doc.recompute()
    return doc

def load_solidworks(path, ext):
    """SolidWorks via cadmpeg: a part with its design history when the target
    is FreeCAD (geometry otherwise); an assembly as its exact geometry."""
    sys.path.insert(0, os.environ.get("CADCONV_LIB") or os.path.expanduser("~/.local/share/cadconv"))
    import sw_history
    if ext == "sldprt":
        if args["fmt"] == "fcstd" and not args.get("no_history"): step("rebuilding the feature history")
        return sw_history.load_sldprt(path, history=args["fmt"] == "fcstd" and not args.get("no_history"),
                                      verbose=args.get("verbose"))
    name = os.path.splitext(os.path.basename(path))[0]
    return sw_history.geometry_doc(path, name)

# ---------------------------------------------------------------------------
# cadmpeg fallback: formats FreeCAD has no importer for (CATIA, NX/Creo, Solid
# Edge, IronCAD, Alibre, Rhino, Fusion, eDrawings, PVZ, Onshape, USD, ...) or
# whose FreeCAD import fails: cadmpeg converts them to STEP, FreeCAD reads that.
# ---------------------------------------------------------------------------
_cadmpeg_exts = None
def cadmpeg_exts():
    """Extensions cadmpeg reads (from `cadmpeg formats`); empty without cadmpeg."""
    global _cadmpeg_exts
    if _cadmpeg_exts is None:
        _cadmpeg_exts = set()
        import shutil, subprocess
        exe = os.environ.get("CADCONV_CADMPEG") or shutil.which("cadmpeg")
        if exe:
            try:
                r = subprocess.run([exe, "formats"], capture_output=True, text=True, timeout=60)
                for ln in r.stdout.splitlines():
                    m = re.match(r"\s*(\S+)\s+(yes|no)\s+(yes|no)\s+(.+)", ln)
                    if m and m.group(2) == "yes" and m.group(1) not in ("cadir", "fcstd"):
                        _cadmpeg_exts |= {e.strip().lower() for e in m.group(4).split(",")}
            except Exception:
                pass
    return _cadmpeg_exts

def cadmpeg_available():
    import shutil
    return bool(os.environ.get("CADCONV_CADMPEG") or shutil.which("cadmpeg"))

def load_cadmpeg(path):
    import shutil, subprocess
    exe = os.environ.get("CADCONV_CADMPEG") or shutil.which("cadmpeg")
    if not exe:
        raise RuntimeError("cadmpeg not found (AUR: cadmpeg-bin)")
    tmp = tempfile.mkdtemp(prefix="cadconv_cm_")
    try:
        step = os.path.join(tmp, "model.step")
        src = path
        if not path.lower().endswith("." + file_ext(path)):     # part.prt.5: give cadmpeg part.prt
            src = os.path.join(tmp, os.path.basename(path).rsplit("." + file_ext(path), 1)[0] + "." + file_ext(path))
            os.symlink(os.path.abspath(path), src)
        r = subprocess.run([exe, "convert", src, "-o", step], capture_output=True, text=True,
                           errors="replace", timeout=max(60, int(args.get("timeout", 600)) - 30))
        if r.returncode != 0 or not os.path.isfile(step) or os.path.getsize(step) == 0:
            msg = (r.stderr or r.stdout).strip().splitlines()
            raise RuntimeError("cadmpeg: " + (msg[-1] if msg else f"exit {r.returncode}"))
        import Import
        doc = FreeCAD.newDocument("cadconv")
        Import.insert(step, doc.Name)
        doc.recompute()
        if not has_geometry(doc):
            raise RuntimeError("cadmpeg: no geometry in the converted model")
        return doc
    finally:
        shutil.rmtree(tmp, True)

def has_geometry(doc):
    for o in doc.Objects:
        try:
            if hasattr(o, "Mesh") and o.Mesh.CountPoints > 0:
                return True
            if hasattr(o, "Shape") and not o.Shape.isNull() and (o.Shape.Faces or o.Shape.Edges):
                return True
        except Exception:
            pass
    return False

def close_all():
    for d in list(FreeCAD.listDocuments()): FreeCAD.closeDocument(d)

def load(path):
    """Load path into a document; the native route first, cadmpeg as fallback."""
    ext = file_ext(path)
    try:
        doc = load_native(path)
        if not has_geometry(doc):
            raise RuntimeError("imported no geometry")
        return doc
    except Exception as e:
        # cadmpeg detects formats by content, also some it does not list
        if ext in ("sldprt", "sldasm", "fcstd") or not cadmpeg_available():
            raise
        close_all()
        if not str(e).startswith("no FreeCAD importer"):
            print(f"cadconv: note: FreeCAD import failed ({e}), trying cadmpeg", flush=True)
            if args.get("verbose"): traceback.print_exc()
        try:
            return load_cadmpeg(path)
        except Exception as e2:
            if ext not in cadmpeg_exts() and "unrecognized format" in str(e2):
                raise RuntimeError(f"{e}; cadmpeg does not read .{ext} either") from None
            raise RuntimeError(f"{e}; {e2}") from None

def load_native(path):
    ext = file_ext(path)
    if ext in ("sldprt", "sldasm"):
        return load_solidworks(path, ext)
    if ext == "fcstd":
        return FreeCAD.openDocument(path)
    if ext == "iam":
        return load_iam(path)
    if ext in ("ipt", "sat", "sab"):
        try:
            return load_acis(path)
        except Exception as e:
            print(f"cadconv: note: ACIS route failed ({e}), trying InventorLoader importer", flush=True)
            if args.get("verbose"): traceback.print_exc()
    mods = modules("in", ext)
    if not mods: raise RuntimeError(f"no FreeCAD importer for .{ext}")
    errs = []
    for mname in mods:
        try:
            if mname in GUI_MODULES: ensure_gui()
            mod = __import__(mname)
            doc = FreeCAD.newDocument("cadconv")
            if hasattr(mod, "insert"):
                mod.insert(path, doc.Name)
            else:
                FreeCAD.closeDocument(doc.Name); mod.open(path)
            doc = FreeCAD.ActiveDocument
            doc.recompute()
            if doc.Objects: return doc
            errs.append(f"{mname}: imported nothing")
        except Exception as e:
            errs.append(f"{mname}: {e}")
            if args.get("verbose"): traceback.print_exc()
        for d in list(FreeCAD.listDocuments()): FreeCAD.closeDocument(d)
    raise RuntimeError("; ".join(errs))

def roots(doc):
    def geo(o):
        return (hasattr(o, "Shape") and not o.Shape.isNull()) or hasattr(o, "Mesh")
    objs = [o for o in doc.Objects if geo(o) and not [p for p in o.InList if geo(p)]]
    if not objs: objs = [o for o in doc.Objects if geo(o)]
    return objs

BREP_TARGETS = {"step", "stp", "stpz", "iges", "igs", "brep", "brp"}

def mesh_to_shape(o):
    """A Part shape from a mesh object's triangles (a solid if they close)."""
    import Part
    sh = Part.Shape()
    sh.makeShapeFromMesh(o.Mesh.Topology, 0.05)
    try:
        shell = Part.Shell(sh.Faces)
        if shell.isClosed():
            so = Part.Solid(shell)
            if so.Volume < 0: so.reverse()
            return so
        return shell
    except Exception:
        return sh

def export_objects(doc, ext):
    objs = roots(doc)
    if not objs: raise RuntimeError("no geometry found after import")
    if ext in BREP_TARGETS:
        conv = []
        for o in objs:
            if hasattr(o, "Mesh") and not hasattr(o, "Shape"):
                f = doc.addObject("Part::Feature", o.Name + "_shape")
                f.Label = o.Label; f.Shape = mesh_to_shape(o)
                conv.append(f)
            else:
                conv.append(o)
        objs = conv
    nonempty = False
    for o in objs:
        try:
            if hasattr(o, "Shape") and not o.Shape.isNull() and (o.Shape.Faces or o.Shape.Edges):
                nonempty = True
            elif hasattr(o, "Mesh") and o.Mesh.CountFacets > 0:
                nonempty = True
        except Exception:
            pass
    if not nonempty:
        raise RuntimeError("the imported model has no geometry to write")
    return objs

def save(doc, out):
    """Write doc to out via a hidden temporary file next to it: a failed export never
    leaves an empty or partial file (nor removes an existing one)."""
    ext = os.path.splitext(out)[1][1:].lower()
    stem, dot_ext = os.path.splitext(out)
    tmp = os.path.join(os.path.dirname(stem), f".{os.path.basename(stem)}.cadconv-tmp-{os.getpid()}{dot_ext}")
    try:
        if ext == "fcstd":
            if not has_geometry(doc): raise RuntimeError("the imported model has no geometry to write")
            doc.saveAs(tmp)
        else:
            mods = modules("out", ext)
            if not mods: raise RuntimeError(f"no FreeCAD exporter for .{ext}")
            objs = export_objects(doc, ext)
            last = None
            for mname in mods:
                try:
                    __import__(mname).export(objs, tmp)
                    if os.path.isfile(tmp) and os.path.getsize(tmp) > 0: break
                    last = RuntimeError(f"{mname} wrote nothing")
                except Exception as e: last = e
            else:
                raise RuntimeError(str(last))
        if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            raise RuntimeError("export wrote an empty file")
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass

if args.get("list"):
    for k, fn in (("Import", FreeCAD.getImportType), ("Export", FreeCAD.getExportType)):
        print(f"== {k} formats ==")
        for f in sorted(fn().keys()): print("  " + f)
    sys.stdout.flush(); os._exit(0)

def step(what):
    """Tell the front end what is going on."""
    print(f"cadconv: STEP {what}", flush=True)

fails = 0
for src in args["files"]:
    base = os.path.basename(src)
    sext = "." + file_ext(src)
    stem = base[:base.lower().rindex(sext)] if sext.lower() in base.lower() else os.path.splitext(base)[0]
    # an assembly and its main part often share a name: don't let them overwrite each other
    if sext.lower() == ".iam" and any(os.path.exists(os.path.join(os.path.dirname(src), stem + e))
                                      for e in (".ipt", ".IPT")):
        stem += "_asm"
    out = os.path.join(args["outdir"] or os.path.dirname(src), stem + "." + args["fmt"])
    if os.path.exists(out) and not args["force"]:
        print(f"cadconv: SKIP {src} ({out} exists, use -f)", flush=True); continue
    try:
        step("reading")
        doc = load(src)
        step(f"writing {args['fmt'].upper()}")
        save(doc, out)
        info = ""
        try:
            sh = [o.Shape for o in doc.Objects if o.isDerivedFrom("Part::Feature") and not o.InList] or \
                 [o.Shape for o in doc.Objects if o.isDerivedFrom("Part::Feature")]
            sh = [x for o in doc.Objects if o.TypeId == "App::Part" for x in [g.Shape for g in o.Group if g.isDerivedFrom("Part::Feature")]] or sh
            info = f"  [{sum(len(s.Solids) for s in sh)} solid(s), vol {sum(s.Volume for s in sh):.1f} mm³]"
            tri = sum(o.Mesh.CountFacets for o in doc.Objects if o.isDerivedFrom("Mesh::Feature"))
            if tri and not any(s.Solids for s in sh):
                info = f"  [mesh, {tri} triangles]"
        except Exception: pass
        print(f"cadconv: OK   {src} -> {out}{info}", flush=True)
    except Exception as e:
        fails += 1
        print(f"cadconv: FAIL {src}: {e}", flush=True)
        if args["verbose"]: traceback.print_exc()
    close_all()
sys.stdout.flush()
os._exit(1 if fails else 0)
