# SolidWorks .sldprt -> FreeCAD PartDesign history, from cadmpeg's CADIR.
#
# cadmpeg (https://github.com/cadmpeg/cadmpeg) decodes the part: its exact
# Parasolid bodies (exported as STEP) and its design intent (sketches with
# their relations and dimensions, typed features, parameters) as CADIR JSON.
# This module replays that design as a PartDesign Body:
#
#   * every parameter a feature or sketch uses becomes a cell of the
#     "Parameters" spreadsheet, and the feature/constraint is bound to it;
#   * sketches get their geometry, the coincidences of their end points and
#     the typed relations cadmpeg decodes, each kept only if the sketch still
#     solves with the geometry where SolidWorks put it;
#   * extrudes, revolves, holes, fillets, chamfers and linear/circular
#     patterns become Pad/Pocket, Revolution/Groove, Hole, Fillet, Chamfer,
#     LinearPattern/PolarPattern.
#
# Where the file leaves an interpretation open (an unread start offset, an
# "up to" end condition, a hole direction, a pattern's seed, a fillet's
# edges) the candidates are scored against the exact solid and the best is
# kept. At the end the rebuilt bodies are compared with the exact ones: if
# they agree the history is the result; otherwise the exact solid is added
# as the visible result and the history is kept beside it, hidden.
import json, math, os, re, shutil, subprocess, tempfile, time

import FreeCAD as App
import Part
import Sketcher

V = App.Vector
GEO_TOL = 1e-5          # mm: a constraint must not move geometry more than this
DEBUG = bool(os.environ.get("CADCONV_DEBUG"))
DRESS_BUDGET = 120      # s: edge search per fillet/chamfer set
BAD_SCORE = 0.2         # a feature agreeing less than this with the exact solid is left out
FIT_BUDGET = 60         # s: sketch plane fitting per sketch
MATCH_TOL = 1e-4        # symmetric difference / exact volume for "history == exact"


def log(msg):
    print(f"cadconv: sw: {msg}", flush=True)


# ---------------------------------------------------------------------------
# cadmpeg
# ---------------------------------------------------------------------------
def cadmpeg_exe():
    exe = os.environ.get("CADCONV_CADMPEG") or shutil.which("cadmpeg")
    if not exe:
        raise RuntimeError("cadmpeg not found (install cadmpeg-bin or set CADCONV_CADMPEG)")
    return exe


def cadmpeg(*argv, timeout=900):
    r = subprocess.run([cadmpeg_exe(), *argv], capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise RuntimeError("cadmpeg " + argv[0] + ": " + (msg[-1] if msg else f"exit {r.returncode}"))
    return r


def exact_shape(path, tmp):
    """The part's exact bodies, as cadmpeg writes them to STEP."""
    step = os.path.join(tmp, "exact.step")
    cadmpeg("convert", path, "-o", step)
    sh = Part.read(step)
    solids = list(sh.Solids)
    return solids, sh


def read_cadir(path, tmp):
    out = os.path.join(tmp, "part.cadir.json")
    cadmpeg("dump", path, "-o", out)
    with open(out) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def picks(sel):
    """Targets of a CADIR selection ({at, picks:{kind:named,value:[...]}})."""
    if not isinstance(sel, dict):
        return []
    p = sel.get("picks", {})
    return [x.get("target", {}) for x in p.get("value", [])] if p.get("kind") == "named" else []


def vec(d):
    return V(d["x"], d["y"], d["z"])


def frame_placement(origin, x, y):
    z = x.cross(y)
    m = App.Matrix(x.x, y.x, z.x, origin.x,
                   x.y, y.y, z.y, origin.y,
                   x.z, y.z, z.z, origin.z,
                   0, 0, 0, 1)
    return App.Placement(m)


# SolidWorks' principal planes in its own (Y-up) model frame, as sketch frames
PRINCIPAL = {
    "xy_plane": (V(1, 0, 0), V(0, 1, 0)),      # Front
    "xz_plane": (V(1, 0, 0), V(0, 0, -1)),     # Top
    "yz_plane": (V(0, 0, -1), V(0, 1, 0)),     # Right
}


def ident(text, used):
    s = re.sub(r"\W+", "_", text).strip("_") or "p"
    if not s[0].isalpha():
        s = "p_" + s
    base, n = s, 2
    while s in used:
        s, n = f"{base}_{n}", n + 1
    used.add(s)
    return s


def vol(sh):
    try:
        return abs(sh.Volume)
    except Exception:
        return 0.0


_ADDSUB_LOCAL = None
def addsub_is_local():
    """Whether PartDesign's AddSubShape is in the feature's own frame (it is in
    FreeCAD 1.x: the feature Placement is not applied to it). Probed once."""
    global _ADDSUB_LOCAL
    if _ADDSUB_LOCAL is None:
        d = App.newDocument("cadconv_probe")
        try:
            b = d.addObject("PartDesign::Body", "Body")
            sk = b.newObject("Sketcher::SketchObject", "S")
            sk.MapMode = "Deactivated"
            sk.Placement = App.Placement(V(100, 0, 0), App.Rotation())
            sk.addGeometry(Part.Circle(V(0, 0, 0), V(0, 0, 1), 1))
            pad = b.newObject("PartDesign::Pad", "P")
            pad.Profile = sk; pad.Length = 1
            d.recompute()
            _ADDSUB_LOCAL = pad.AddSubShape.BoundBox.XMin < 50
        except Exception:
            _ADDSUB_LOCAL = True
        finally:
            App.closeDocument(d.Name)
    return _ADDSUB_LOCAL


def tool_shape(feat):
    """The material a PartDesign add/sub feature adds or removes, in global coordinates."""
    sh = feat.AddSubShape
    if sh.isNull():
        return sh
    if addsub_is_local() and not feat.Placement.isIdentity():
        sh = sh.copy()
        sh.Placement = feat.Placement.multiply(sh.Placement)
    return sh


# ---------------------------------------------------------------------------
# the builder
# ---------------------------------------------------------------------------
class Builder:
    def __init__(self, doc, ir, exact, name):
        self.doc, self.ir, self.name = doc, ir, name
        d = ir["design"]
        self.design = d
        self.exact = exact                                   # list of solids
        self.exact_c = Part.makeCompound(exact) if exact else None
        # boundary of the exact solid: distToShape against a solid is 0 inside it
        self.exact_faces = Part.makeCompound([fc for so in exact for fc in so.Faces]) if exact else None
        self.exact_edges = Part.makeCompound([e for so in exact for e in so.Edges]) if exact else None
        self.features = {f["id"]: f for f in d["features"]}
        self.params = {p["id"]: p for p in d["parameters"]}
        self.sketch_ir = {s["id"]: s for s in d["sketches"]}
        self.ents = {}
        for e in d["sketch_entities"]:
            self.ents.setdefault(e["sketch"], []).append(e)
        self.ent_by_id = {e["id"]: e for e in d["sketch_entities"]}
        self.cons = {}
        for c in d["sketch_constraints"]:
            self.cons.setdefault(c["sketch"], []).append(c)
        self.sheet = None
        self.aliases, self.used_alias, self.row = {}, set(), 2
        self.sketches = {}       # sketch id -> SketchObject
        self.sk_maps = {}        # sketch id -> {entity id: geo ref}
        self.bodies = []
        self.body = None
        self.last_solid = None   # last solid feature (for pattern seeds)
        self.report = []         # (feature, kind, status, note)
        self.from_exact = set()  # features whose depth was read off the exact solid
        self.trial_sketches = set()
        self._frames = None
        self.frame_notes = {}
        self.cyl_axes = [(fc.Surface.Center, fc.Surface.Axis) for so in exact for fc in so.Faces
                         if fc.Surface.__class__.__name__ == "Cylinder"]

    def add_report(self, entry):
        """(feature, kind, status, note); printed at once, so a crash shows where."""
        self.report.append(entry)
        n, k, st, nt = entry
        log(f"  {n} [{k}]: {st}" + (f" — {nt}" if nt else ""))

    # -- parameters ---------------------------------------------------------
    def owner_name(self, p):
        o = p.get("owner", {})
        if o.get("kind") == "feature" and o.get("value") in self.features:
            return self.features[o["value"]]["name"]
        return ""

    def param(self, ref):
        """(value, expression or None) for a CADIR value ref."""
        if not isinstance(ref, dict):
            return None, None
        if ref.get("kind") == "parameter":
            p = self.params.get(ref["value"])
            if p is None:
                return None, None
            val = p.get("value", {}).get("value")
            if p["definition"].get("kind") == "driven":
                return val, None
            return val, self.cell(p)
        if ref.get("kind") in ("literal", "number"):
            return ref.get("value"), None
        return None, None

    def cell(self, p):
        if p["id"] in self.aliases:
            return "Parameters." + self.aliases[p["id"]]
        if self.sheet is None:
            self.sheet = self.doc.addObject("Spreadsheet::Sheet", "Parameters")
            self.sheet.set("A1", "SolidWorks name"); self.sheet.set("B1", "Value")
            self.sheet.set("C1", "Expression in SolidWorks")
        own = self.owner_name(p)
        alias = ident(f"{p['name']}_{own}" if own else p["name"], self.used_alias)
        val = p.get("value", {}).get("value")
        kind = p.get("kind", {})
        text = None
        dfn = p.get("definition", {})
        if dfn.get("kind") == "expression":
            v = dfn.get("value", {}).get("value")
            text = v.get("text") if isinstance(v, dict) else None
        content = None
        m = re.fullmatch(r"\s*([-+0-9.eE]+)\s*\[(mm|cm|m|in|ft|deg|rad)\]\s*", text or "")
        if m:
            content = f"={m.group(1)} {m.group(2)}"
        elif kind.get("kind") == "integer" or isinstance(val, int):
            content = str(int(val))
        elif kind.get("kind") == "quantity" and kind["value"].get("angle"):
            content = f"={math.degrees(val)} deg"
        elif kind.get("kind") == "quantity" and kind["value"].get("length"):
            content = f"={val} mm"
        else:
            content = str(val)
        r = self.row; self.row += 1
        self.sheet.set(f"A{r}", f"{p['name']}@{own}" if own else p["name"])
        self.sheet.set(f"B{r}", content)
        self.sheet.set(f"C{r}", text or "")
        self.sheet.setAlias(f"B{r}", alias)
        self.aliases[p["id"]] = alias
        return "Parameters." + alias

    def bind(self, obj, prop, ref, value_prop=None, fallback=None, scale=None):
        """Set obj.prop from a CADIR value ref; bind it to its parameter cell."""
        val, expr = self.param(ref)
        if val is None:
            val = fallback
        if val is None:
            return None
        if scale == "deg":
            setattr(obj, prop, math.degrees(val))
        else:
            setattr(obj, prop, val)
        if expr:
            try:
                self.doc.recompute()       # the sheet must have the value first
                obj.setExpression(prop, expr)
            except Exception as e:
                log(f"  expression {expr} on {obj.Label}.{prop}: {e}")
        return val

    # -- bodies ---------------------------------------------------------------
    def new_body(self):
        b = self.doc.addObject("PartDesign::Body", "Body")
        b.Label = self.name if not self.bodies else f"{self.name}_{len(self.bodies) + 1}"
        self.bodies.append(b)
        self.body = b
        return b

    def target_body(self, boolean):
        if boolean == "new_body":
            if self.body is None or self.body_has_solid(self.body):
                self.new_body()
        elif self.body is None:
            self.new_body()
        return self.body

    @staticmethod
    def body_has_solid(b):
        return b.Tip is not None and not b.Shape.isNull() and b.Shape.Volume > 1e-9

    # -- sketches -------------------------------------------------------------
    def sketch_frame(self, s):
        pl = s.get("plane", {})
        r = pl.get("resolved")
        if r:
            return frame_placement(vec(r["origin"]), vec(r["x_axis"]), vec(r["y_axis"]))
        for inp in pl.get("inputs", []):
            for t in picks(inp.get("reference", {}).get("value")):
                if t.get("kind") == "principal":
                    ent = t["value"].get("entity")
                elif t.get("kind") == "datum":
                    f = self.features.get(t["value"].get("feature"), {})
                    ent = None
                    el = f.get("definition", {}).get("operation", {}).get("value", {}).get("element", {})
                    for i2 in el.get("value", {}).get("inputs", []) if isinstance(el.get("value"), dict) else []:
                        for t2 in picks(i2.get("reference", {}).get("value")):
                            if t2.get("kind") == "principal":
                                ent = t2["value"].get("entity")
                else:
                    ent = None
                if ent in PRINCIPAL:
                    x, y = PRINCIPAL[ent]
                    return frame_placement(V(0, 0, 0), x, y)
        return None

    # -- sketch planes cadmpeg does not resolve, or resolves wrongly --------------
    def sketch_points(self, sid):
        """(points on the sketch's curves, free points) in sketch coordinates."""
        on, free = [], []
        P = lambda d: V(d["u"], d["v"], 0)
        for e in self.ents.get(sid, []):
            if e.get("construction"):
                continue
            g = e["definition"].get("value", {}); k, v = g.get("kind"), g.get("value")
            if k == "line":
                a, b = P(v["start"]), P(v["end"])
                on += [a, b, (a + b) * 0.5]
            elif k in ("circle", "arc"):
                c, r = P(v["center"]), v["radius"]
                if k == "circle":
                    on += [c + V(r, 0, 0), c + V(0, r, 0), c - V(r, 0, 0)]
                else:
                    a0, a1 = v["start"], v["end"]
                    m = 0.5 * (a0 + (a1 if a1 > a0 else a1 + 2 * math.pi))
                    on.append(c + V(r * math.cos(m), r * math.sin(m), 0))
                free.append(c)
            elif k == "point" and not e.get("roles"):
                free.append(P(v))
        uniq = lambda ps: list({(round(q.x, 6), round(q.y, 6)): q for q in ps}.values())
        return uniq(on)[:30], uniq(free)[:30]

    def frame_score(self, pts, pl, beat=-1.0):
        """Share of the sketch's points that land on the exact solid: points of
        curves on its boundary, centres and free points on a cylinder's axis.
        Stops early (returning a lower bound) once it cannot exceed beat."""
        on, free = pts
        n = len(on) + len(free)
        if not n:
            return 0
        bb = self.exact_c.BoundBox
        bb = App.BoundBox(bb.XMin - 1e-3, bb.YMin - 1e-3, bb.ZMin - 1e-3, bb.XMax + 1e-3, bb.YMax + 1e-3, bb.ZMax + 1e-3)
        hit = done = 0
        for q in on:
            p = pl.multVec(q)
            if bb.isInside(p) and self.exact_faces.distToShape(Part.Vertex(p))[0] < 1e-3:
                hit += 1
            done += 1
            if (hit + n - done) / n <= beat:
                return hit / n
        for q in free:
            p = pl.multVec(q)
            if any(((p - c) - a * (p - c).dot(a)).Length < 1e-3 for c, a in self.cyl_axes):
                hit += 1
            done += 1
            if (hit + n - done) / n <= beat:
                return hit / n
        return hit / n

    def frame_candidates(self):
        if self._frames is not None:
            return self._frames
        fr = []
        for x, y in PRINCIPAL.values():
            for sx, sy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                fr.append((V(0, 0, 0), x * sx, y * sy))
        for s in self.design["sketches"]:
            r = s.get("plane", {}).get("resolved")
            if r:
                fr.append((vec(r["origin"]), vec(r["x_axis"]), vec(r["y_axis"])))
        for f in self.design["features"]:
            el = f.get("definition", {}).get("operation", {}).get("value", {})
            el = el.get("element", {}) if isinstance(el, dict) else {}
            r = el.get("value", {}).get("resolved") if isinstance(el.get("value"), dict) else None
            if r and "x_axis" in r and "y_axis" in r:
                fr.append((vec(r["origin"]), vec(r["x_axis"]), vec(r["y_axis"])))
        # principal frames moved onto each planar face of the exact solid
        planes = set()
        for so in self.exact:
            for fc in so.Faces:
                if fc.Surface.__class__.__name__ == "Plane":
                    a = fc.Surface.Axis
                    planes.add((round(a.x, 6), round(a.y, 6), round(a.z, 6),
                                round(fc.Surface.Position.dot(a), 6)))
        for ax, ay, az, d in planes:
            nrm = V(ax, ay, az)
            for x, y in PRINCIPAL.values():
                if abs(abs(x.cross(y).dot(nrm)) - 1) < 1e-6:
                    for sx, sy in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                        fr.append((nrm * d, x * sx, y * sy))
        out, seen = [], set()
        for o, x, y in fr:
            key = tuple(round(c, 4) for c in (o.x, o.y, o.z, x.x, x.y, x.z, y.x, y.y, y.z))
            if key not in seen:
                seen.add(key); out.append(frame_placement(o, x, y))
        self._frames = out
        return out

    def retry_frames(self, feat, sk, cands, additive, sc):
        """A feature that agrees poorly: try its sketch on the frames the sketch
        fits best (cadmpeg's frame can be wrong); keep the best result."""
        if not self.exact or any(o != feat and o.isDerivedFrom("PartDesign::FeatureAddSub")
                                 and getattr(o, "Profile", None) and o.Profile[0] == sk for o in sk.InList):
            return sc
        sid = next((k for k, v in self.sketches.items() if v == sk), None)
        if sid is None:
            return sc
        pts = self.sketch_points(sid)
        orig = sk.Placement
        ranked = []
        t0 = time.monotonic()
        for cand in self.frame_candidates():
            if time.monotonic() - t0 > FIT_BUDGET:
                break
            fs = self.frame_score(pts, cand, beat=0.9)
            if fs >= 0.9:
                ranked.append((fs, cand))
        ranked.sort(key=lambda x: -x[0])
        best, bpl = sc, orig
        for _, cand in ranked[:4]:
            sk.Placement = cand
            sk.recompute()
            s2 = self.choose(feat, cands, additive)
            if s2 > best + 0.05:
                best, bpl = s2, cand
        sk.Placement = bpl
        sk.recompute()
        if bpl != orig:
            self.choose(feat, cands, additive)
            self.frame_notes[sid] = "decoded plane gives a feature that does not fit; plane fitted to the exact solid"
            self.last_note_extra = ((self.last_note_extra + "; ") if self.last_note_extra else "") + \
                "sketch plane fitted to the exact solid"
        else:
            self.choose(feat, cands, additive)
        return best

    def fit_frame(self, sid, pl):
        """The sketch frame, checked against the exact solid; a better fitting
        candidate frame replaces a missing or wrong one."""
        if not self.exact:
            return pl
        pts = self.sketch_points(sid)
        if not pts[0] and not pts[1]:
            return pl
        cur = self.frame_score(pts, pl) if pl is not None else -1
        # a decoded frame is only replaced when hardly any of the sketch fits it
        # (a sketch inside the body, e.g. for a two-way cut, fits no boundary)
        if cur >= 0.25:
            return pl
        best, bs = None, cur
        t0 = time.monotonic()
        for cand in self.frame_candidates():
            if time.monotonic() - t0 > FIT_BUDGET:
                break
            sc = self.frame_score(pts, cand, beat=max(bs, 0.5))
            if sc > bs:
                best, bs = cand, sc
                if sc >= 0.999:
                    break
        if best is not None and bs >= (0.5 if pl is None else 0.9):
            self.frame_notes[sid] = ("plane not decoded" if pl is None else "decoded plane does not fit") + \
                f", plane fitted to the exact solid ({bs * 100:.0f}% of the sketch on it)"
            return best
        return pl

    def get_sketch(self, sid, label=None):
        if sid in self.sketches:
            return self.sketches[sid]
        s = self.sketch_ir.get(sid)
        if s is None:
            raise RuntimeError(f"sketch {sid} not decoded")
        pl = self.fit_frame(sid, self.sketch_frame(s))
        if pl is None:
            raise RuntimeError("sketch plane not resolved")
        if self.body is None:
            self.new_body()
        owner = self.features.get(s.get("owner"), {})
        sk = self.body.newObject("Sketcher::SketchObject", "Sketch")
        sk.Label = label or owner.get("name") or "Sketch"
        sk.MapMode = "Deactivated"
        sk.Placement = pl
        self.fill_sketch(sk, sid)
        self.sketches[sid] = sk
        return sk

    def fill_sketch(self, sk, sid):
        ents = self.ents.get(sid, [])
        geo = {}          # entity id -> geo index (curves and standalone points)
        pts = {}          # point entity id -> [(geo, pos)]
        P = lambda d: V(d["u"], d["v"], 0)
        curves = [e for e in ents if e["definition"].get("kind") == "free"
                  and e["definition"]["value"].get("kind") in ("line", "arc", "circle")]
        for e in curves:
            g = e["definition"]["value"]; k, v = g["kind"], g["value"]
            try:
                if k == "line":
                    if (P(v["start"]) - P(v["end"])).Length < 1e-9:
                        continue
                    shape = Part.LineSegment(P(v["start"]), P(v["end"]))
                elif k == "circle":
                    shape = Part.Circle(P(v["center"]), V(0, 0, 1), v["radius"])
                else:
                    shape = Part.ArcOfCircle(Part.Circle(P(v["center"]), V(0, 0, 1), v["radius"]),
                                             v["start"], v["end"])
            except Exception:
                continue
            geo[e["id"]] = sk.addGeometry(shape, bool(e.get("construction")))
        # end points: which curve ends each point entity is, by position
        for e in ents:
            g = e["definition"].get("value", {})
            if g.get("kind") != "point":
                continue
            p = P(g["value"])
            refs = []
            for r in e.get("roles", []):
                gi = geo.get(r.get("of"))
                if gi is None:
                    continue
                pos = self.nearest_pos(sk, gi, p)
                if pos:
                    refs.append((gi, pos))
            pts[e["id"]] = refs
        self.sk_maps[sid] = (geo, pts, P, {e["id"]: e for e in ents})
        n_ok = n_all = 0
        for e_id, refs in pts.items():
            for r in refs[1:]:
                n_all += 1
                n_ok += self.try_constraint(sk, Sketcher.Constraint("Coincident", refs[0][0], refs[0][1], r[0], r[1]))
        for c in self.cons.get(sid, []):
            con = self.map_constraint(sk, sid, c)
            if con is None:
                continue
            n_all += 1
            cons, expr = con
            ok = self.try_constraint(sk, cons)
            n_ok += ok
            if ok and expr:
                try:
                    self.doc.recompute()
                    sk.setExpression(f"Constraints[{sk.ConstraintCount - 1}]", expr)
                except Exception as ex:
                    log(f"  {sk.Label}: expression {expr}: {ex}")
        sk.recompute()
        self.sk_stats = (n_ok, n_all, len(self.cons.get(sid, [])))

    # -- profiles cadmpeg does not type (ellipses, parabolas, splines, ...) --------
    def exact_edges_in_plane(self, pl):
        """Edges of the exact solid that lie in the plane of placement pl."""
        n = pl.Rotation.multVec(V(0, 0, 1)); o = pl.Base
        out = []
        for so in self.exact:
            for fc in so.Faces:
                srf = fc.Surface
                if srf.__class__.__name__ != "Plane":
                    continue
                fn = srf.Axis
                if fn.cross(n).Length < 1e-7 and abs((srf.Position - o).dot(n)) < 1e-5:
                    out += fc.Edges
        if not out and self.exact_c is not None:
            bb = self.exact_c.BoundBox
            size = 4 * (bb.DiagonalLength + (bb.Center - o).Length) + 1
            r = pl.Rotation
            face = Part.makePlane(size, size, o - r.multVec(V(size / 2, size / 2, 0)), n)
            try:
                out = self.exact_c.section(face).Edges
            except Exception:
                out = []
        return out

    @staticmethod
    def sketch_curve(e):
        """Sketcher geometry (in the sketch's xy plane, normal +z) for a local edge."""
        c = e.Curve
        name = c.__class__.__name__
        a, b = e.valueAt(e.FirstParameter), e.valueAt(e.LastParameter)
        m = e.valueAt(0.5 * (e.FirstParameter + e.LastParameter))
        flat = lambda q: V(q.x, q.y, 0)
        a, b, m = flat(a), flat(b), flat(m)
        if name in ("Line", "LineSegment"):
            return Part.LineSegment(a, b)
        if name in ("Circle", "Ellipse"):
            ctr = flat(c.Center)
            if name == "Circle":
                base = Part.Circle(ctr, V(0, 0, 1), c.Radius)
            else:
                xa = c.XAxis if c.Axis.z > 0 else c.XAxis
                d = flat(xa); d.normalize()
                s1 = ctr + d * c.MajorRadius
                s2 = ctr + V(-d.y, d.x, 0) * c.MinorRadius
                base = Part.Ellipse(s1, s2, ctr)
            if e.isClosed():
                return base
            u1, u2, um = base.parameter(a), base.parameter(b), base.parameter(m)
            tw = 2 * math.pi
            if (um - u1) % tw > (u2 - u1) % tw:
                u1, u2 = u2, u1
            if u2 <= u1:
                u2 += tw
            return (Part.ArcOfCircle if name == "Circle" else Part.ArcOfEllipse)(base, u1, u2)
        bs = c.toBSpline(e.FirstParameter, e.LastParameter) if hasattr(c, "toBSpline") else \
            e.toNurbs().Edges[0].Curve
        poles = [flat(q) for q in bs.getPoles()]
        for i, q in enumerate(poles, 1):
            bs.setPole(i, q)
        return bs

    def recover_profile(self, sk):
        """Add the exact solid's edges in the sketch plane that the sketch lacks
        (curves cadmpeg leaves untyped). Returns how many were added."""
        if not self.exact:
            return 0
        pl = sk.Placement
        inv = pl.inverse().toMatrix()
        have = [g.toShape() for g in sk.Geometry if not isinstance(g, Part.Point)]
        added = 0
        for e in self.exact_edges_in_plane(pl):
            le = e.copy(); le.transformShape(inv)
            mid = le.valueAt(0.5 * (le.FirstParameter + le.LastParameter))
            if any(abs(le.valueAt(t).z) > 1e-4 for t in (le.FirstParameter, le.LastParameter)) or abs(mid.z) > 1e-4:
                continue
            mid = V(mid.x, mid.y, 0)
            if any(h.distToShape(Part.Vertex(mid))[0] < 1e-4 for h in have):
                continue
            try:
                g = self.sketch_curve(le)
                sk.addGeometry(g, False)
            except Exception:
                continue
            have.append(g.toShape())
            added += 1
        if added:
            # tie the new curves' ends to the geometry they touch
            n = len(sk.Geometry)
            for i in range(n - added, n):
                for pos in (1, 2):
                    try:
                        p = sk.getPoint(i, pos)
                    except Exception:
                        continue
                    for j in range(n):
                        if j == i:
                            continue
                        for pj in (1, 2):
                            try:
                                if (sk.getPoint(j, pj) - p).Length < 1e-5 and (j < i or j > i and pos < pj):
                                    self.try_constraint(sk, Sketcher.Constraint("Coincident", i, pos, j, pj))
                            except Exception:
                                pass
            sk.recompute()
        return added

    @staticmethod
    def nearest_pos(sk, gi, p):
        best, bpos = 1e-4, None
        g = sk.Geometry[gi]
        cand = []
        if hasattr(g, "StartPoint") and not isinstance(g, Part.Circle):
            cand += [(1, g.StartPoint), (2, g.EndPoint)]
        if hasattr(g, "Center"):
            cand.append((3, g.Center))
        for pos, q in cand:
            d = (q - p).Length
            if d < best:
                best, bpos = d, pos
        return bpos

    @staticmethod
    def snapshot(sk):
        out = []
        for i in range(len(sk.Geometry)):
            for pos in (1, 2, 3):
                try:
                    out.append(sk.getPoint(i, pos))
                except Exception:
                    pass
        return out

    def try_constraint(self, sk, cons):
        """Add cons; keep it only if the sketch solves and nothing moved."""
        before = self.snapshot(sk)
        try:
            idx = sk.addConstraint(cons)
        except Exception:
            return 0
        bad = sk.solve() != 0
        n = idx + 1
        if not bad:
            for lst in (sk.ConflictingConstraints, sk.RedundantConstraints,
                        sk.PartiallyRedundantConstraints, sk.MalformedConstraints):
                if n in lst:
                    bad = True
        if not bad:
            after = self.snapshot(sk)
            bad = len(after) != len(before) or any((a - b).Length > GEO_TOL for a, b in zip(after, before))
        if bad:
            sk.delConstraint(idx)
            sk.solve()
            return 0
        return 1

    def ref(self, sid, op):
        """('pt', geo, pos) or ('curve', geo, kind) for a constraint operand."""
        if not isinstance(op, dict) or op.get("kind") != "entity":
            return None
        geo, pts, P, ents = self.sk_maps[sid]
        eid = op["value"]
        if eid in geo:
            e = ents[eid]
            return ("curve", geo[eid], e["definition"]["value"]["kind"])
        if eid in pts:
            if pts[eid]:
                g, pos = pts[eid][0]
                return ("pt", g, pos)
            e = ents.get(eid)
            if e is None:
                return None
            sk = self.sketches.get(sid) or self._filling
            gi = sk.addGeometry(Part.Point(P(e["definition"]["value"]["value"])), False)
            pts[eid] = [(gi, 1)]
            return ("pt", gi, 1)
        return None

    def map_constraint(self, sk, sid, c):
        self._filling = sk
        rel = c.get("relation", {})
        k, v = rel.get("kind"), rel.get("value", {})
        C = Sketcher.Constraint
        R = lambda op: self.ref(sid, op)
        try:
            if k in ("horizontal", "vertical"):
                a = R(v.get("a"))
                if a and a[0] == "curve" and a[2] == "line":
                    return C(k.capitalize(), a[1]), None
            elif k == "equal":
                m = [R(x) for x in v.get("members", [])]
                if len(m) == 2 and all(x and x[0] == "curve" for x in m):
                    return C("Equal", m[0][1], m[1][1]), None
            elif k in ("tangent", "collinear"):
                a, b = R(v.get("a")), R(v.get("b"))
                if a and b and a[0] == b[0] == "curve":
                    return C("Tangent", a[1], b[1]), None
            elif k == "coincident":
                a, b = R(v.get("a")), R(v.get("b"))
                if a and b:
                    if a[0] == "curve":
                        a, b = b, a
                    if a[0] == "pt" and b[0] == "pt":
                        return C("Coincident", a[1], a[2], b[1], b[2]), None
                    if a[0] == "pt" and b[0] == "curve":
                        return C("PointOnObject", a[1], a[2], b[1]), None
            elif k == "midpoint":
                p = R({"kind": "entity", "value": v.get("point")})
                ln = R(v.get("of"))
                if p and ln and p[0] == "pt" and ln[0] == "curve" and ln[2] == "line":
                    return C("Symmetric", ln[1], 1, ln[1], 2, p[1], p[2]), None
            elif k == "radial":
                g = R({"kind": "entity", "value": v.get("of")})
                val, expr = self.param(v.get("value"))
                if g and g[0] == "curve" and g[2] in ("arc", "circle") and val:
                    if expr is None:
                        return None          # driven: SolidWorks shows it, does not impose it
                    if v.get("measure") == "diameter":
                        return C("Diameter", g[1], val), expr
                    return C("Radius", g[1], val), expr
            elif k == "distance":
                return self.distance(sk, sid, v)
            elif k == "angle":
                bt = v.get("between", {}).get("value", [])
                if len(bt) == 2:
                    a, b = R(bt[0]), R(bt[1])
                    val, expr = self.param(v.get("value"))
                    if a and b and a[0] == b[0] == "curve" and a[2] == b[2] == "line" and val and expr:
                        ga, gb = sk.Geometry[a[1]], sk.Geometry[b[1]]
                        da, db = ga.EndPoint - ga.StartPoint, gb.EndPoint - gb.StartPoint
                        cur = math.atan2(da.cross(db).z, da.dot(db))
                        if abs(abs(cur) - val) < 1e-6:
                            return C("Angle", a[1], b[1], cur), (expr if cur > 0 else f"-({expr})")
                        if abs(math.pi - abs(cur) - val) < 1e-6:
                            # the supplement: measure from the other end of line b
                            return C("Angle", a[1], 1, b[1], 2, math.pi - abs(cur)), expr
        except Exception:
            return None
        return None

    def distance(self, sk, sid, v):
        C = Sketcher.Constraint
        a, b = self.ref(sid, v.get("a")), self.ref(sid, v.get("b"))
        val, expr = self.param(v.get("value"))
        if not (a and b) or val is None or expr is None:
            return None
        along = v.get("along", {}).get("kind", "aligned")

        def point(r):
            if r[0] == "pt":
                return r[1], r[2]
            if r[2] in ("arc", "circle"):
                return r[1], 3
            return None

        pa, pb = point(a), point(b)
        if pa and pb:
            A, B = sk.getPoint(*pa), sk.getPoint(*pb)
            if along == "horizontal":
                d = B.x - A.x
                if abs(abs(d) - val) > 1e-6:
                    return None
                return (C("DistanceX", pa[0], pa[1], pb[0], pb[1], val), expr) if d >= 0 else \
                       (C("DistanceX", pb[0], pb[1], pa[0], pa[1], val), expr)
            if along == "vertical":
                d = B.y - A.y
                if abs(abs(d) - val) > 1e-6:
                    return None
                return (C("DistanceY", pa[0], pa[1], pb[0], pb[1], val), expr) if d >= 0 else \
                       (C("DistanceY", pb[0], pb[1], pa[0], pa[1], val), expr)
            if abs((B - A).Length - val) > 1e-6:
                return None
            return C("Distance", pa[0], pa[1], pb[0], pb[1], val), expr
        # point to line, or line to parallel line (from the first line's start)
        if b[0] == "pt" or (b[0] == "curve" and b[2] in ("arc", "circle")):
            a, b = b, a
        if a[0] == "curve" and a[2] == "line":
            pa = (a[1], 1)
        else:
            pa = point(a)
        if pa and b[0] == "curve" and b[2] == "line":
            return C("Distance", pa[0], pa[1], b[1], val), expr
        return None

    # -- features --------------------------------------------------------------
    def score(self, feat, additive):
        """How well the material feat adds (or removes) agrees with the exact solid."""
        return self.score2(feat, additive)[0]

    def score2(self, feat, additive):
        """(share of the feature's material that agrees with the exact solid,
        volume that agrees): the first is precision, the second breaks ties
        between readings (a too-short pad is as precise as the right one)."""
        try:
            if "AddSubShape" not in feat.PropertiesList:
                return self.score_delta(feat)
            sh = tool_shape(feat)
            if sh.isNull() or vol(sh) < 1e-9:
                return -1, 0
            # only what the feature changes: a pad's tool inside the body so far, or a
            # pocket's tool in the air, says nothing about the reading
            bf = feat.BaseFeature
            base = bf.Shape if bf is not None and not bf.Shape.isNull() and vol(bf.Shape) > 1e-9 else None
            if base is not None:
                sh = sh.cut(base) if additive else sh.common(base)
            v = vol(sh)
            if v < 1e-9:
                return 0, 0                      # changes nothing
            inside = vol(sh.common(self.exact_c))
            return (inside / v, inside) if additive else (1 - inside / v, v - inside)
        except Exception:
            return -1, 0

    def score_delta(self, feat):
        """For features without a tool shape (patterns): the share of the material
        the feature changes (adds or removes) that agrees with the exact solid."""
        bf = feat.BaseFeature
        before = bf.Shape if bf is not None and not bf.Shape.isNull() else None
        after = feat.Shape
        if after.isNull():
            return -1, 0
        if before is None:
            added, removed = after, None
        else:
            added, removed = after.cut(before), before.cut(after)
        va, vr = vol(added), vol(removed) if removed is not None else 0.0
        if va + vr < 1e-9:
            return -1, 0
        good = (vol(added.common(self.exact_c)) if va > 1e-9 else 0.0) + \
               (vr - vol(removed.common(self.exact_c)) if vr > 1e-9 else 0.0)
        return good / (va + vr), good

    def choose(self, feat, candidates, additive, delta=False):
        """Try each candidate setting; keep the one whose material best matches
        (most precise, then most agreeing material)."""
        best, bk = None, None
        for setter in candidates:
            try:
                setter(feat)
                feat.recompute()
                self.doc.recompute()
                if not feat.isValid():
                    continue
                s, good = self.score_delta(feat) if delta else self.score2(feat, additive)
            except Exception:
                continue
            k = (round(s, 4), good)
            if DEBUG:
                log(f"    candidate {feat.Label}: profile {getattr(feat.Profile[0] if isinstance(feat.Profile, tuple) else feat.Profile, 'Label', '?')} "
                    f"{getattr(feat, 'SideType', '')} {getattr(feat, 'Type', '')}/{getattr(feat, 'Type2', '')} rev={getattr(feat, 'Reversed', '')} -> {k}")
            if bk is None or k > bk:
                best, bk = setter, k
        if best is None:
            return -2
        best(feat)
        self.doc.recompute()
        return bk[0]

    def exact_heights(self, sk, limit=40):
        """Distances of the exact solid's vertices from the sketch plane: the
        candidate depths of an end condition the file does not let us read
        (up to vertex / surface / body). Nearest first."""
        n = sk.Placement.Rotation.multVec(V(0, 0, 1)); o = sk.Placement.Base
        hs = set()
        for so in self.exact:
            for v in so.Vertexes:
                h = round(abs((v.Point - o).dot(n)), 6)
                if h > 1e-6:
                    hs.add(h)
        return sorted(hs)[:limit]

    def profile_sketch(self, op):
        for t in picks(op.get("profile")):
            if t.get("kind") == "sketch":
                return self.get_sketch(t["value"])
        raise RuntimeError("profile not decoded")

    def profile_alternatives(self, sk):
        """Other readings of a profile sketch: cadmpeg binds a feature to its
        profile-stream sketch and may also decode the sketch from the feature's
        marker records (sketch#markers:...:N for owner feature ...:N, which is
        sometimes the timeline's sketch feature); the file does not say which
        one is right, the exact solid decides."""
        sid = next((k for k, v in self.sketches.items() if v == sk), None)
        own = (self.sketch_ir.get(sid) or {}).get("owner") or ""
        n = own.rsplit(":", 1)[-1]
        out = []
        self.trial_sketches = set()
        for oid, s in self.sketch_ir.items():
            if oid == sid or "#markers:" not in oid or oid.rsplit(":", 1)[-1] != n:
                continue
            ow = self.features.get(s.get("owner"))
            if ow is not None and ow.get("name") and s.get("owner") != own:
                continue                     # another named feature's sketch
            if oid in self.sketches:
                alt = self.sketches[oid]
            else:
                try:
                    alt = self.get_sketch(oid, sk.Label + " (marker reading)")
                except Exception:
                    continue
                self.trial_sketches.add(alt.Name)
            if any(not isinstance(g, Part.Point) for g in alt.Geometry):
                out.append(alt)
        return out

    def with_profiles(self, feat, sks, cands):
        """Candidates over several profile sketches; returns (candidates, cleanup):
        cleanup() removes the sketches the chosen candidate does not use."""
        if len(sks) == 1:
            return cands, lambda: None
        out = []
        for sk in sks:
            for c in cands:
                def s(o, sk=sk, c=c):
                    o.Profile = sk; c(o)
                out.append(s)

        def cleanup():
            used = feat.Profile[0] if isinstance(feat.Profile, tuple) else feat.Profile
            for sk in sks:
                if sk != used and sk.Name in self.trial_sketches:
                    for k, v in list(self.sketches.items()):
                        if v == sk:
                            del self.sketches[k]
                    try:
                        self.body.removeObject(sk); self.doc.removeObject(sk.Name)
                    except Exception:
                        pass
            if used != sks[0]:
                self.last_note_extra = "profile from cadmpeg's marker reading of the sketch"
        return out, cleanup

    def f_extrude(self, f, op):
        opk = self.boolean_kind(f, op)
        cut = opk == "cut"
        body = self.target_body("new_body" if opk == "new_body" else "join")
        sk = self.profile_sketch(op)
        sks = [sk] + self.profile_alternatives(sk)
        feat = body.newObject("PartDesign::Pocket" if cut else "PartDesign::Pad",
                              f["name"].replace("-", "_"))
        feat.Label = f["name"]
        feat.Profile = sk
        if cut and not self.body_has_solid_before(feat):
            raise RuntimeError("cut with nothing to cut")
        span = op["span"]
        start, end = span.get("start", {}), span.get("end", {})
        rev = bool(op.get("direction", {}).get("reversed", {}).get("value"))
        far = "ThroughAll" if cut else "UpToLast"

        def end_setters(which):
            k = which.get("kind")
            if k == "amount":
                def s(o, ref=which["value"]):
                    o.Type = "Length"; self.bind(o, "Length", ref)
                return [s]
            if k == "through_all" and cut:
                return [lambda o: setattr(o, "Type", far)]
            # a pad through all, up to a vertex / face / native end condition:
            # the far end of the body, or a depth at one of the exact solid's vertices
            out = [lambda o: setattr(o, "Type", far)]
            if k != "through_all":
                out.append(lambda o: setattr(o, "Type", "UpToFirst"))
            for h in self.exact_heights(sk):
                def s(o, h=h):
                    o.Type = "Length"; o.Length = h
                    self.from_exact.add(o.Name)
                out.append(s)
            return out

        ends = end_setters(end)
        cands = []
        if start.get("kind") in ("amount", "through_all"):
            seconds = end_setters(start)
            for e1 in ends:
                for e2 in seconds:
                    for r in (rev, not rev):
                        def s(o, e1=e1, e2=e2, r=r):
                            self.from_exact.discard(o.Name)
                            o.SideType = "Two sides"; e1(o)
                            t = o.Type
                            e2(o); o.Type2 = o.Type;
                            if o.Type2 == "Length":
                                o.Length2 = o.Length
                                if start.get("kind") == "amount":
                                    self.bind(o, "Length2", start["value"])
                            o.Type = t
                            if t == "Length" and end.get("kind") == "amount":
                                self.bind(o, "Length", end["value"])
                            o.Reversed = r
                        cands.append(s)
        else:
            for e1 in ends:
                for r in (rev, not rev):
                    def s(o, e1=e1, r=r):
                        self.from_exact.discard(o.Name)
                        o.SideType = "One side"; o.StartType = "Profile plane"; e1(o); o.Reversed = r
                    cands.append(s)
            if op.get("origin") is None:
                # start offset that cadmpeg does not type: the feature's other dimensions
                for p in self.design["parameters"]:
                    if p.get("owner", {}).get("value") != f["id"]:
                        continue
                    if end.get("kind") == "amount" and end["value"].get("value") == p["id"]:
                        continue
                    for e1 in ends:
                        for r in (rev, not rev):
                            for sg in (1, -1):
                                def s(o, e1=e1, r=r, sg=sg, pid=p["id"]):
                                    self.from_exact.discard(o.Name)
                                    o.SideType = "One side"; e1(o); o.Reversed = r
                                    o.StartType = "Offset"
                                    val, expr = self.param({"kind": "parameter", "value": pid})
                                    o.StartOffset = sg * val
                                    if expr:
                                        o.setExpression("StartOffset", expr if sg > 0 else f"-{expr}")
                                cands.append(s)
        cands, cleanup = self.with_profiles(feat, sks, cands)
        sc = self.choose(feat, cands, additive=not cut)
        cleanup()
        if sc < -1 and self.recover_profile(sk):
            sc = self.choose(feat, cands, additive=not cut)
            self.last_note_extra = "profile curves taken from the exact solid"
        if 0 <= sc < 0.5 or sc < -1:
            prof = feat.Profile[0] if isinstance(feat.Profile, tuple) and feat.Profile else sk
            sc = self.retry_frames(feat, prof, cands, not cut, sc)
        if feat.Name in self.from_exact:
            self.last_note_extra = ((self.last_note_extra + "; ") if self.last_note_extra else "") + \
                "end condition not readable, depth taken from the exact solid"
        return feat, sc

    @staticmethod
    def boolean_kind(f, op):
        """join / cut / new_body; cadmpeg leaves it out for some features: then by name."""
        boolean = (op.get("output") or {}).get("boolean")
        if isinstance(boolean, dict):
            k = boolean.get("op", {}).get("kind", boolean.get("kind"))
            if k:
                return k
        return "cut" if re.match(r"(?i)cut", f.get("name", "")) else "join"

    def has_earlier_solid(self, feat):
        """Whether feat builds on an earlier solid (it is not a body's first feature)."""
        bf = getattr(feat, "BaseFeature", None)
        return bf is not None and not bf.Shape.isNull() and bf.Shape.Volume > 1e-9

    def body_has_solid_before(self, feat):
        b = feat.getParentGeoFeatureGroup()
        bf = feat.BaseFeature
        return bf is not None and not bf.Shape.isNull() and bf.Shape.Volume > 1e-9

    def axis_reference(self, sk, axis_ir):
        """A ReferenceAxis for a revolve: the sketch's centre line, or a datum line."""
        for inp in axis_ir.get("inputs", []):
            for t in picks(inp.get("reference", {}).get("value")):
                if t.get("kind") == "sketch_entity":
                    sid = self.ent_by_id.get(t["value"], {}).get("sketch")
                    geo = self.sk_maps.get(sid, ({},))[0]
                    gi = geo.get(t["value"])
                    if gi is not None and sk.getConstruction(gi):
                        k = sum(1 for i in range(gi) if sk.getConstruction(i)
                                and isinstance(sk.Geometry[i], Part.LineSegment))
                        return (sk, [f"Axis{k}"])
        r = axis_ir.get("resolved")
        if not r:
            raise RuntimeError("revolve axis not resolved")
        return (self.datum_line(vec(r["origin"]), vec(r["direction"])), [""])

    def datum_line(self, origin, d, label="Axis"):
        ln = self.body.newObject("PartDesign::Line", "DatumLine")
        ln.Label = label
        ln.MapMode = "Deactivated"
        ln.Placement = App.Placement(origin, App.Rotation(V(0, 0, 1), d))
        ln.Visibility = False
        return ln

    def f_revolve(self, f, op):
        opk = self.boolean_kind(f, op)
        cut = opk == "cut"
        body = self.target_body("new_body" if opk == "new_body" else "join")
        sk = self.profile_sketch(op)
        sks = [sk] + self.profile_alternatives(sk)
        axis = self.axis_reference(sk, op["axis"])
        feat = body.newObject("PartDesign::Groove" if cut else "PartDesign::Revolution",
                              f["name"].replace("-", "_"))
        feat.Label = f["name"]
        feat.Profile = sk
        feat.ReferenceAxis = axis
        span = op["span"]; start, end = span.get("start", {}), span.get("end", {})
        rev = any(i.get("reversed") for i in op["axis"].get("inputs", []))
        cands = []
        for r in (rev, not rev):
            def s(o, r=r):
                o.Type = "Angle"
                if end.get("kind") == "amount":
                    self.bind(o, "Angle", end["value"], scale="deg")
                else:
                    o.Angle = 360
                if start.get("kind") == "amount":
                    o.SideType = "Two sides"; o.Type2 = "Angle"
                    self.bind(o, "Angle2", start["value"], scale="deg")
                o.Reversed = r
            cands.append(s)
        cands, cleanup = self.with_profiles(feat, sks, cands)
        sc = self.choose(feat, cands, additive=not cut)
        cleanup()
        if sc < -1 and self.recover_profile(sk):
            sc = self.choose(feat, cands, additive=not cut)
            self.last_note_extra = "profile curves taken from the exact solid"
        return feat, sc

    def f_hole(self, f, op):
        body = self.target_body("join")
        pos = op.get("positions", {}).get("value", {})
        sks = []
        for t in picks(pos.get("points")):
            if t.get("kind") == "sketch":
                sks = [self.planar_hole_sketch(t["value"])]
                break
        if not sks:
            p3 = [self.spatial_point(t["value"]) for t in picks(pos.get("points"))
                  if t.get("kind") == "spatial_sketch_entity"]
            p3 = [p for p in p3 if p is not None]
            if not p3:
                raise RuntimeError("hole positions not decoded")
            dia, _ = self.param(op.get("shape", {}).get("diameter"))
            sks = self.spatial_hole_sketches(p3, dia, f["name"])
        made, scores = [], []
        for k, sk in enumerate(sks):
            feat = self.make_hole(body, f, op, sk, "" if len(sks) == 1 else f" ({k + 1})")
            scores.append(self.choose(feat, [lambda o: setattr(o, "Reversed", False),
                                             lambda o: setattr(o, "Reversed", True)], additive=False))
            made.append(feat)
        if len(sks) > 1:
            self.last_note = f"{len(sks)} Hole features (positions on {len(sks)} planes); " \
                             f"agree {min(scores) * 100:.2f}% or better with the exact solid"
        return made[-1], min(scores)

    def planar_hole_sketch(self, sid):
        sk = self.get_sketch(sid)
        # the hole sketch's points must be geometry for Hole to use them
        geo, pts, P, ents = self.sk_maps[sid]
        have = {(round(sk.getPoint(i, 3).x, 6), round(sk.getPoint(i, 3).y, 6))
                for i, g in enumerate(sk.Geometry) if isinstance(g, (Part.Circle, Part.Point))}
        for eid, refs in pts.items():
            if refs:
                continue
            q = P(ents[eid]["definition"]["value"]["value"])
            if (round(q.x, 6), round(q.y, 6)) not in have:
                pts[eid] = [(sk.addGeometry(Part.Point(q), False), 1)]
        sk.recompute()
        return sk

    def spatial_point(self, eid):
        for e in self.design.get("spatial_sketch_entities", []):
            if e["id"] == eid:
                v = e.get("definition", {}).get("value", {})
                if v.get("kind") == "point":
                    return vec(v["value"])
        return None

    def spatial_hole_sketches(self, pts, dia, name):
        """Planar sketches for hole positions given as 3D points (Hole Wizard on a
        3D sketch): each point's axis is the exact solid's cylinder through it;
        points are grouped by plane, one sketch per plane."""
        cyl = []
        for so in self.exact:
            for fc in so.Faces:
                if fc.Surface.__class__.__name__ == "Cylinder":
                    c = fc.Surface
                    cyl.append((c.Center, c.Axis, c.Radius))
        groups = []                      # [(origin, normal, [points])]
        for p in pts:
            best = None
            for c, a, r in cyl:
                d = (p - c) - a * (p - c).dot(a)
                if d.Length < 1e-3:
                    k = abs(r - dia / 2) if dia else 0
                    if best is None or k < best[0]:
                        best = (k, a)
            if best is None:
                continue
            n = V(best[1]); n.normalize()
            for g in groups:
                if (g[1].cross(n)).Length < 1e-6 and abs((p - g[0]).dot(g[1])) < 1e-4:
                    g[2].append(p); break
            else:
                groups.append((p, n, [p]))
        if not groups:
            raise RuntimeError("hole positions are 3D points with no matching hole in the exact solid")
        out = []
        for o, n, ps in groups:
            sk = self.body.newObject("Sketcher::SketchObject", "Sketch")
            sk.Label = f"{name} positions"
            sk.MapMode = "Deactivated"
            sk.Placement = App.Placement(o, App.Rotation(V(0, 0, 1), n))
            inv = sk.Placement.inverse()
            for p in ps:
                q = inv.multVec(p)
                sk.addGeometry(Part.Point(V(q.x, q.y, 0)), False)
            sk.recompute()
            out.append(sk)
        return out

    def make_hole(self, body, f, op, sk, suffix):
        shape = op.get("shape", {})
        feat = body.newObject("PartDesign::Hole", (f["name"].replace("-", "_")[:40] or "Hole"))
        feat.Label = f["name"] + suffix
        feat.Profile = sk
        feat.ThreadType = "None"
        self.bind(feat, "Diameter", shape.get("diameter"))
        head = shape.get("head", {})
        if head.get("kind") == "counterbore":
            feat.HoleCutType = "Counterbore"
            feat.HoleCutCustomValues = True
            self.bind(feat, "HoleCutDiameter", head["value"].get("diameter"))
            self.bind(feat, "HoleCutDepth", head["value"].get("depth"))
        elif head.get("kind") == "countersink":
            feat.HoleCutType = "Countersink"
            feat.HoleCutCustomValues = True
            self.bind(feat, "HoleCutDiameter", head["value"].get("diameter"))
            self.bind(feat, "HoleCutCountersinkAngle", head["value"].get("angle"), scale="deg")
        ext = op.get("extent", {})
        if ext.get("kind") == "through_all":
            feat.DepthType = "ThroughAll"
        else:
            feat.DepthType = "Dimension"
            self.bind(feat, "Depth", ext.get("value"))
        bot = shape.get("bottom", {})
        feat.DrillPoint = "Angled" if bot.get("kind") in ("cone", "angled", "drill_point") else "Flat"
        return feat

    # fillet / chamfer: edges by agreement with the exact solid ------------------
    def dress_size(self, st, chamfer):
        """(kind, first ref, second ref): fillet radius, chamfer equal distance,
        distance and angle, or two distances."""
        for sec in (st.get("section", {}).get("size"), st.get("size")):
            if not isinstance(sec, dict):
                continue
            k, v = sec.get("kind"), sec.get("value")
            if k in ("radius", "distance", "equal_distance", "constant") and isinstance(v, dict):
                return "equal", v, None
            if k == "distance_angle" and isinstance(v, dict):
                return "angle", v.get("distance"), v.get("angle")
            if k in ("distances", "two_distances", "distance_distance") and isinstance(v, dict):
                a, b = [x for x in v.values() if isinstance(x, dict)][:2]
                return "two", a, b
        for k in ("radius", "distance", "size"):
            if isinstance(st.get(k), dict) and st[k].get("kind") in ("parameter", "literal", "number"):
                return "equal", st[k], None
        return None, None, None

    def f_dress(self, f, op, chamfer=False):
        body = self.target_body("join")
        base = body.Tip
        if base is None or base.Shape.isNull():
            raise RuntimeError("nothing to fillet")
        what = "chamfer" if chamfer else "fillet"
        made, notes = [], []
        for st in op.get("sets", []):
            kind, r1, r2 = self.dress_size(st, chamfer)
            v1, _ = self.param(r1)
            v2, _ = self.param(r2) if r2 is not None else (None, None)
            if not v1 or (kind in ("angle", "two") and not v2):
                raise RuntimeError("size not decoded")
            if kind == "angle":
                sizes = (v1, v1 * math.tan(v2))
            elif kind == "two":
                sizes = (v1, v2)
            else:
                sizes = (v1, v1)
            n_picks = len(picks(st.get("edges")))
            shape = (body.Tip if made else base).Shape
            edges = self.find_dressed_edges(shape, sizes, chamfer)
            if not edges:
                raise RuntimeError(f"no edge of the model takes a {what} of {v1:g} mm that the exact solid has")
            feat = body.newObject("PartDesign::Chamfer" if chamfer else "PartDesign::Fillet",
                                  f["name"].replace("-", "_"))
            feat.Label = f["name"] if len(op["sets"]) == 1 else f"{f['name']} ({len(made) + 1})"
            feat.Base = (body.Tip if made else base, [f"Edge{i}" for i in edges])
            if chamfer:
                if kind == "angle":
                    feat.ChamferType = "Distance and Angle"
                    self.bind(feat, "Size", r1); self.bind(feat, "Angle", r2, scale="deg")
                elif kind == "two":
                    feat.ChamferType = "Two distances"
                    self.bind(feat, "Size", r1); self.bind(feat, "Size2", r2)
                else:
                    feat.ChamferType = "Equal distance"
                    self.bind(feat, "Size", r1)
                if kind != "equal":
                    self.choose(feat, [lambda o: setattr(o, "FlipDirection", False),
                                       lambda o: setattr(o, "FlipDirection", True)], False, delta=True)
            else:
                self.bind(feat, "Radius", r1)
            self.doc.recompute()
            if not feat.isValid():
                raise RuntimeError(f"FreeCAD could not {what} the {len(edges)} edges")
            made.append(feat)
            notes.append(f"{len(edges)} edges (SolidWorks: {n_picks} picks)")
        if not made:
            raise RuntimeError(f"no {what} sets decoded")
        self.last_note = "; ".join(notes)
        sc, _ = self.score_delta_from(made[-1], base)
        return made[-1], sc

    def score_delta_from(self, feat, base):
        """score_delta of feat relative to an earlier feature base."""
        try:
            before, after = base.Shape, feat.Shape
            added, removed = after.cut(before), before.cut(after)
            va, vr = vol(added), vol(removed)
            if va + vr < 1e-9:
                return 0, 0
            good = (vol(added.common(self.exact_c)) if va > 1e-9 else 0.0) + \
                   (vr - vol(removed.common(self.exact_c)) if vr > 1e-9 else 0.0)
            return good / (va + vr), good
        except Exception:
            return -1, 0

    def find_dressed_edges(self, shape, sizes, chamfer):
        """Edges of shape that are not in the exact solid and that, dressed with
        sizes, give new faces lying on the exact solid's boundary."""
        exf, exe = self.exact_faces, self.exact_edges
        if exf is None:
            return []
        on = lambda p, tgt, tol: tgt.distToShape(Part.Vertex(p))[0] < tol
        out = []
        reach = 3 * max(sizes)                # a rounded-off edge lies this close to the result
        t0 = time.monotonic()
        for i, e in enumerate(shape.Edges, 1):
            if time.monotonic() - t0 > DRESS_BUDGET:
                log(f"  edge search stopped after {DRESS_BUDGET} s ({i - 1}/{len(shape.Edges)} edges)")
                break
            try:
                pts = [e.valueAt(e.FirstParameter + (e.LastParameter - e.FirstParameter) * t)
                       for t in (0.25, 0.5, 0.75)]
                d = exf.distToShape(Part.Vertex(pts[1]))[0]
                if d > reach:
                    continue                  # far from the final part's boundary
                if d < 1e-4 and all(on(p, exe, 1e-4) for p in pts):
                    continue                  # still a sharp edge in the final part
                ok = False
                for d1, d2 in ({sizes, sizes[::-1]} if chamfer else {sizes}):
                    tried = shape.makeChamfer(d1, d2, [e]) if chamfer else shape.makeFillet(d1, [e])
                    new = [fc for fc in tried.Faces
                           if not any(fc.isSame(g) for g in shape.Faces)
                           and fc.Surface.__class__.__name__ in (("Plane", "Cone", "BSplineSurface") if chamfer else
                                                                 ("Cylinder", "Toroid", "Sphere", "BSplineSurface",
                                                                  "SurfaceOfRevolution", "Cone"))]
                    if not new:
                        continue
                    good = True
                    for fc in new:
                        u0, u1, v0, v1 = fc.ParameterRange
                        c = fc.valueAt(0.5 * (u0 + u1), 0.5 * (v0 + v1))
                        if not on(c, exf, 1e-3):
                            good = False; break
                    if good:
                        ok = True; break
                if ok:
                    out.append(i)
            except Exception:
                continue
        return out

    # patterns: seeds and direction verified by agreement -------------------------
    def seed_sets(self):
        """Candidate seed lists: the last solid feature, then the last 2, 3, ...
        (SolidWorks' seed list is not always decoded)."""
        sol = [o for o in self.body.Group if o.isDerivedFrom("PartDesign::FeatureAddSub")]
        return [sol[-k:] for k in range(1, min(len(sol), 6) + 1)]

    def datum_plane(self, origin, normal, label):
        pl = self.body.newObject("PartDesign::Plane", "DatumPlane")
        pl.Label = label
        pl.MapMode = "Deactivated"
        pl.Placement = App.Placement(origin, App.Rotation(V(0, 0, 1), normal))
        pl.Visibility = False
        return pl

    def f_pattern(self, f, op):
        body = self.target_body("join")
        lay = op.get("layout", {})
        if self.last_solid is None or not self.seed_sets():
            raise RuntimeError("pattern seed not known")
        k = lay.get("kind")
        v = lay.get("value", {})
        if k == "linear":
            feat = body.newObject("PartDesign::LinearPattern", f["name"].replace("-", "_"))
            first = v["first"]
            d = first["direction"].get("resolved")
            if not d:
                raise RuntimeError("pattern direction not resolved")
            feat.Direction = (self.datum_line(V(0, 0, 0), vec(d), f"{f['name']} direction"), [""])
            self.pattern_run(feat, first["run"], "")
            flips = [("Reversed", (False, True))]
            if v.get("second"):
                sec = v["second"]
                if "Direction2" not in feat.PropertiesList:
                    raise RuntimeError("two-direction linear patterns need FreeCAD with Direction2")
                d2 = sec["direction"].get("resolved")
                if d2:
                    dirs = [vec(d2)]
                else:               # not decoded: an axis square to the first direction
                    d1 = vec(d)
                    dirs = [a for a in (V(1, 0, 0), V(0, 1, 0), V(0, 0, 1)) if abs(a.dot(d1)) < 1e-6]
                lines = [(self.datum_line(V(0, 0, 0), x, f"{f['name']} direction 2"), [""]) for x in dirs]
                feat.Direction2 = lines[0]
                self.pattern_run(feat, sec["run"], "2")
                if len(lines) > 1:
                    flips.append(("Direction2", lines))
                if "Reversed2" in feat.PropertiesList:
                    flips.append(("Reversed2", (False, True)))
        elif k in ("circular", "polar"):
            feat = body.newObject("PartDesign::PolarPattern", f["name"].replace("-", "_"))
            ax = v.get("axis", {}).get("resolved")
            if not ax:
                raise RuntimeError("pattern axis not resolved")
            feat.Axis = (self.datum_line(vec(ax["origin"]), vec(ax["direction"]), f"{f['name']} axis"), [""])
            run = v.get("run", v)
            sp = run.get("spacing", {})
            cnt, cexpr = self.param(sp.get("value", {}).get("count"))
            ang, aexpr = self.param(sp.get("value", {}).get("pitch") or sp.get("value", {}).get("angle"))
            if cnt is None or ang is None:
                raise RuntimeError("pattern count/angle not decoded")
            feat.Occurrences = int(cnt)
            if cexpr: feat.setExpression("Occurrences", cexpr)
            if sp.get("kind") == "pitch":
                feat.Angle = min(math.degrees(ang) * cnt, 360)
                if aexpr: feat.setExpression("Angle", f"{aexpr} * {cexpr or cnt}")
            else:
                feat.Angle = math.degrees(ang)
                if aexpr: feat.setExpression("Angle", aexpr)
            flips = [("Reversed", (False, True))]
        elif k == "mirror":
            plane = v.get("plane", {}).get("resolved")
            if not plane:
                raise RuntimeError("mirror plane not resolved")
            feat = body.newObject("PartDesign::Mirrored", f["name"].replace("-", "_"))
            feat.MirrorPlane = (self.datum_plane(vec(plane["origin"]), vec(plane["normal"]),
                                                 f"{f['name']} plane"), [""])
            flips = []
        else:
            raise RuntimeError(f"{k} pattern not supported")
        feat.Label = f["name"]
        cands = []
        for seeds in self.seed_sets():
            combos = [{}]
            for prop, vals in flips:
                combos = [dict(c, **{prop: x}) for c in combos for x in vals]
            for c in combos:
                def s(o, seeds=seeds, c=c):
                    o.Originals = seeds
                    for kk, vv in c.items():
                        setattr(o, kk, vv)
                cands.append(s)
        sc = self.choose(feat, cands, True, delta=True)
        if sc < -1:
            raise RuntimeError("FreeCAD could not pattern the seed features")
        if "Direction2" in feat.PropertiesList:
            used = feat.Direction2[0] if feat.Direction2 else None
            for o in list(self.body.Group):
                if o.isDerivedFrom("PartDesign::Line") and o.Label == f"{f['name']} direction 2" and o != used:
                    self.body.removeObject(o); self.doc.removeObject(o.Name)
        n = len(feat.Originals)
        if n > 1:
            self.last_note = f"agrees {sc * 100:.2f}% with the exact solid (seeds: last {n} features)"
        return feat, sc

    def pattern_run(self, feat, run, n):
        sp = run["spacing"]
        if sp.get("kind") != "pitch":
            raise RuntimeError(f"pattern spacing {sp.get('kind')} not supported")
        cnt, cexpr = self.param(sp["value"]["count"])
        pitch, pexpr = self.param(sp["value"]["pitch"])
        if cnt is None or pitch is None:
            raise RuntimeError("pattern count/spacing not decoded")
        props = feat.PropertiesList
        if f"Mode{n}" in props and f"Offset{n}" in props and "Spacing" in feat.getEnumerationsOfProperty(f"Mode{n}"):
            setattr(feat, f"Mode{n}", "Spacing"); setattr(feat, f"Offset{n}", pitch)
            if pexpr: feat.setExpression(f"Offset{n}", pexpr)
        else:
            setattr(feat, f"Length{n}", pitch * (cnt - 1))
            if pexpr and cexpr: feat.setExpression(f"Length{n}", f"{pexpr} * ({cexpr} - 1)")
        setattr(feat, f"Occurrences{n}", int(cnt))
        if cexpr: feat.setExpression(f"Occurrences{n}", cexpr)

    # -- run ----------------------------------------------------------------------
    def timeline(self):
        for c in self.design.get("containers", []):
            v = c.get("value", {})
            if v.get("kind") == "timeline":
                return [m["value"] for m in v.get("members", []) if m.get("kind") == "feature"]
        return [f["id"] for f in self.design["features"]]

    def run(self):
        handlers = {"extrude": self.f_extrude, "revolve": self.f_revolve, "hole": self.f_hole,
                    "fillet": lambda f, op: self.f_dress(f, op),
                    "chamfer": lambda f, op: self.f_dress(f, op, chamfer=True),
                    "pattern": self.f_pattern}
        for fid in self.timeline():
            f = self.features.get(fid)
            if f is None:
                continue
            op = f.get("definition", {}).get("operation", {})
            kind = op.get("kind", "?")
            if kind == "datum":
                continue
            if f.get("suppressed", {}).get("value"):
                self.add_report((f["name"], kind, "suppressed", "")); continue
            if kind == "sketch":
                try:
                    sk = self.get_sketch(op["value"], f["name"])
                    n_ok, n_all, n_rel = self.sk_stats
                    self.add_report((f["name"], kind, "ok",
                                        f"{len(sk.Geometry)} geometry, {sk.ConstraintCount} constraints "
                                        f"({n_rel} SolidWorks relations, {n_ok}/{n_all} mapped ones kept), "
                                        f"{sk.solve() == 0 and 'solves' or 'does not solve'}"
                                        + (f"; {self.frame_notes[op['value']]}" if op['value'] in self.frame_notes else "")))
                except Exception as e:
                    self.add_report((f["name"], kind, "skipped", str(e)))
                continue
            h = handlers.get(kind)
            if h is None:
                self.add_report((f["name"], kind, "unsupported", "")); continue
            self.last_note = ""
            self.last_note_extra = ""
            tx = f"cadconv {f['name']}"
            self.doc.openTransaction(tx) if hasattr(self.doc, "openTransaction") else None
            try:
                feat, sc = h(f, op["value"])
                if sc is not None and sc < -1:
                    raise RuntimeError("FreeCAD could not build it in any reading")
                if not feat.isValid():
                    raise RuntimeError("feature does not recompute")
                if sc is not None and sc < BAD_SCORE and self.has_earlier_solid(feat):
                    # worse than no feature: e.g. a cut that removes the body
                    raise RuntimeError(f"left out: its best reading agrees only {sc * 100:.2f}% "
                                       f"with the exact solid")
                note = self.last_note or (f"agrees {sc * 100:.2f}% with the exact solid" if sc is not None else "")
                if self.last_note_extra:
                    note += f" ({self.last_note_extra})"
                self.add_report((f["name"], kind, "ok" if sc is None or sc > 0.999 else "approx", note))
                if kind in ("extrude", "revolve", "hole", "pattern"):
                    self.last_solid = feat
            except Exception as e:
                self.undo_failed(f)
                self.add_report((f["name"], kind, "failed", str(e)))
        self.doc.recompute()

    def undo_failed(self, f):
        """Remove the half-built feature of f (its sketches stay)."""
        if self.body is None:
            return
        for o in list(self.body.Group):
            if o.Label.startswith(f["name"]) and not o.isDerivedFrom("Sketcher::SketchObject") \
                    and not o.isDerivedFrom("PartDesign::Line"):
                try:
                    self.body.removeObject(o)
                    self.doc.removeObject(o.Name)
                except Exception:
                    pass
        self.doc.recompute()


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------
def compare(bodies, exact):
    """(matches, note): the bodies' solids against the exact solids.

    The deviation is the symmetric boolean difference (material only in one of
    them) relative to the exact volume. This does not rely on comparing total
    volumes, which can be wrong for identical shapes: e.g. cadmpeg writes some
    exact rational B-spline surfaces with the rational flag on the wrong
    parameter, which OCC evaluates correctly but integrates inexactly."""
    rec = [s for b in bodies if not b.Shape.isNull() for s in b.Shape.Solids]
    if not exact:
        return False, "no exact geometry to compare with"
    ve = sum(vol(s) for s in exact)
    vr = sum(vol(s) for s in rec)
    if not rec:
        return False, "history built no solid"
    R, E = Part.makeCompound(rec), Part.makeCompound(exact)
    try:
        dev = (vol(R.cut(E)) + vol(E.cut(R))) / ve
    except Exception:
        try:
            common = vol(R.common(E))
        except Exception:
            common = 0.0
        dev = max(abs(vr - ve), ve - common, vr - common) / ve
    return dev < MATCH_TOL, f"history {vr:.3f} mm³, exact {ve:.3f} mm³, deviation {dev * 100:.4f}%"


def has_faces(shapes):
    return any(not sh.isNull() and sh.Faces for sh in shapes)


def geometry_doc(path, name, ir=None):
    """The exact geometry of a part or assembly. When cadmpeg writes none (an
    assembly whose parts live in other files, a part it cannot decode), an
    assembly is built from its part files found next to it, or from the display
    meshes SolidWorks saved in the file; with none of those it fails."""
    tmp = tempfile.mkdtemp(prefix="cadconv_sw_")
    try:
        solids, raw = exact_shape(path, tmp)
        if not solids and not has_faces([raw]):
            if ir is None:
                try:
                    ir = read_cadir(path, tmp)
                except Exception as e:
                    raise RuntimeError(f"cadmpeg decoded no geometry from this file ({e})")
            return fallback_doc(path, name, ir, tmp)
    finally:
        shutil.rmtree(tmp, True)
    doc = App.newDocument("cadconv")
    shapes = solids or [raw]
    for k, s in enumerate(shapes):
        doc.addObject("Part::Feature", name if len(shapes) == 1 else f"{name}_{k + 1}").Shape = s
    doc.recompute()
    return doc


def fallback_doc(path, name, ir, tmp):
    model = ir.get("model", {})
    defs = {p["id"]: p for p in model.get("product_definitions", [])}
    if any(p.get("storage", {}).get("kind") == "external" for p in defs.values()):
        doc, missing = parts_assembly(path, name, model, tmp)
        if doc is not None:
            return doc
        log(f"component files not found next to the assembly: {', '.join(missing[:8])}"
            + (f" and {len(missing) - 8} more" if len(missing) > 8 else ""))
    doc = display_mesh_doc(name, model)
    if doc is not None:
        log("cadmpeg decoded no exact geometry; using the display meshes SolidWorks saved "
            "in the file (triangles, not exact surfaces)")
        return doc
    n = len(ir.get("design", {}).get("sketches", []))
    raise RuntimeError("cadmpeg decoded no geometry from this file"
                       + (f" (only {n} sketch{'es' if n != 1 else ''})" if n else ""))


def parts_assembly(path, name, model, tmp):
    """(document, missing files): the assembly from its part files, placed by
    the occurrence transforms; (None, missing) if a part file is not found."""
    defs = {p["id"]: p for p in model.get("product_definitions", [])}
    occs = {o["id"]: o for o in model.get("occurrences", [])}
    root = next((p for p in defs.values() if p.get("storage", {}).get("kind") == "file"), None)
    if root is None:
        return None, ["(assembly root not decoded)"]
    base = os.path.dirname(os.path.abspath(path))
    index = {}
    for r, _, files in os.walk(base):
        for f in files:
            index.setdefault(f.lower(), os.path.join(r, f))
    local, missing = {}, []
    for pid, p in defs.items():
        st = p.get("storage", {})
        if st.get("kind") == "external":
            fn = re.split(r"[\\/]", st.get("path", ""))[-1]
            if fn.lower() in index:
                local[pid] = index[fn.lower()]
            else:
                missing.append(fn)
    if missing:
        return None, sorted(set(missing))
    cache = {}

    def part(fpath):
        if fpath not in cache:
            d = os.path.join(tmp, f"part{len(cache)}")
            os.makedirs(d)
            solids, raw = exact_shape(fpath, d)
            cache[fpath] = Part.makeCompound(solids) if solids else raw
        return cache[fpath]

    doc = App.newDocument("cadconv")
    asm = doc.addObject("App::Part", "Assembly")
    asm.Label = name

    def place(pdef, m, depth=0):
        if depth > 20:
            raise RuntimeError("assembly nesting too deep")
        for oid in pdef.get("occurrences", []):
            o = occs.get(oid)
            if o is None or o.get("suppressed"):
                continue
            t = o.get("transform") or [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]]
            mo = App.Matrix(*t[0], *t[1], *t[2], 0, 0, 0, 1)
            mm = m.multiply(mo)
            proto = o.get("prototype")
            if proto in local:
                sh = part(local[proto]).copy()
                sh.transformShape(mm, True)
                f = doc.addObject("Part::Feature", "Part")
                f.Label = o.get("name") or defs[proto].get("source_name", "Part")
                f.Shape = sh
                asm.addObject(f)
            elif proto in defs:
                place(defs[proto], mm, depth + 1)

    place(root, App.Matrix())
    doc.recompute()
    return doc, []


def display_mesh_doc(name, model):
    """A mesh object from the display tessellation (triangle strips) in the file."""
    tris = []
    for t in model.get("tessellations", []):
        m = t.get("mesh", {})
        if m.get("kind") != "shaded_strips":
            continue
        for strip in m.get("strips", []):
            pts = [(v["position"]["x"], v["position"]["y"], v["position"]["z"]) for v in strip]
            for k in range(len(pts) - 2):
                a, b, c = (pts[k], pts[k + 1], pts[k + 2]) if k % 2 == 0 else (pts[k + 1], pts[k], pts[k + 2])
                if a != b and b != c and a != c:
                    tris.append((a, b, c))
    if not tris:
        return None
    import Mesh
    doc = App.newDocument("cadconv")
    o = doc.addObject("Mesh::Feature", name)
    o.Label = f"{name} (display mesh)"
    o.Mesh = Mesh.Mesh(tris)
    doc.recompute()
    return doc


def load_sldprt(path, history=True, verbose=False):
    name = re.sub(r"\W+", "_", os.path.splitext(os.path.basename(path))[0]) or "Part"
    if not history:
        return geometry_doc(path, name)
    tmp = tempfile.mkdtemp(prefix="cadconv_sw_")
    try:
        try:
            exact, raw = exact_shape(path, tmp)
        except Exception as e:
            log(f"no exact geometry ({e})"); exact, raw = [], None
        try:
            ir = read_cadir(path, tmp)
        except Exception as e:
            log(f"design history not decoded ({e}); geometry only")
            if raw is None:
                raise
            return geometry_doc(path, name)
    finally:
        shutil.rmtree(tmp, True)
    addsub_is_local()                 # probe before the real document exists
    doc = App.newDocument("cadconv")
    b = Builder(doc, ir, exact, name)
    b.run()
    if not exact and not any(not bd.Shape.isNull() and bd.Shape.Solids for bd in b.bodies):
        App.closeDocument(doc.Name)
        tmp = tempfile.mkdtemp(prefix="cadconv_sw_")
        try:
            return fallback_doc(path, name, ir, tmp)
        finally:
            shutil.rmtree(tmp, True)
    ok, note = compare(b.bodies, exact)
    counts = {}
    for _, _, st, _ in b.report:
        counts[st] = counts.get(st, 0) + 1
    lines = [f"{n} [{k}]: {st}" + (f" — {nt}" if nt else "") for n, k, st, nt in b.report]
    summary = (f"history {'matches' if ok else 'differs from'} the exact solid ({note}); features: "
               + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
    log(summary)
    rep = doc.addObject("App::TextDocument", "Report")
    rep.Label = "SolidWorks import report"
    rep.Text = summary + "\n\n" + "\n".join(lines) + "\n"
    if not ok and exact:
        for bd in b.bodies:
            bd.Label = bd.Label + " (history, differs)"
            bd.Visibility = False
        for k, s in enumerate(exact):
            o = doc.addObject("Part::Feature", f"{name}_exact" if len(exact) == 1 else f"{name}_exact_{k + 1}")
            o.Shape = s
    doc.recompute()
    return doc
