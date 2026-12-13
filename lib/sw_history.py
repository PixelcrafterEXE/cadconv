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
import json, math, os, re, shutil, subprocess, tempfile

import FreeCAD as App
import Part
import Sketcher

V = App.Vector
GEO_TOL = 1e-5          # mm: a constraint must not move geometry more than this
DEBUG = bool(os.environ.get("CADCONV_DEBUG"))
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

    def get_sketch(self, sid, label=None):
        if sid in self.sketches:
            return self.sketches[sid]
        s = self.sketch_ir.get(sid)
        if s is None:
            raise RuntimeError(f"sketch {sid} not decoded")
        pl = self.sketch_frame(s)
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

    def choose(self, feat, candidates, additive):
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
                s, good = self.score2(feat, additive)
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
        boolean = op["output"]["boolean"]
        opk = boolean.get("op", {}).get("kind", boolean.get("kind"))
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
        if feat.Name in self.from_exact:
            self.last_note_extra = ((self.last_note_extra + "; ") if self.last_note_extra else "") + \
                "end condition not readable, depth taken from the exact solid"
        return feat, sc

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
        boolean = op["output"]["boolean"]
        opk = boolean.get("op", {}).get("kind", boolean.get("kind"))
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
        sk = None
        for t in picks(pos.get("points")):
            if t.get("kind") == "sketch":
                sk = self.get_sketch(t["value"])
        if sk is None:
            raise RuntimeError("hole positions are not in a planar sketch")
        # the hole sketch's points must be geometry for Hole to use them
        geo, pts, P, ents = self.sk_maps[t["value"]]
        have = {(round(sk.getPoint(i, 3).x, 6), round(sk.getPoint(i, 3).y, 6))
                for i, g in enumerate(sk.Geometry) if isinstance(g, (Part.Circle, Part.Point))
                if not isinstance(g, Part.Point) or True}
        for eid, refs in pts.items():
            e = ents[eid]
            if refs:
                continue
            q = P(e["definition"]["value"]["value"])
            if (round(q.x, 6), round(q.y, 6)) not in have:
                pts[eid] = [(sk.addGeometry(Part.Point(q), False), 1)]
        # SolidWorks' sketch point at the sketch origin is no hole position
        sk.recompute()
        shape = op.get("shape", {})
        feat = body.newObject("PartDesign::Hole", f["name"].replace("-", "_")[:40] or "Hole")
        feat.Label = f["name"]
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
        cands = [lambda o: setattr(o, "Reversed", False), lambda o: setattr(o, "Reversed", True)]
        return feat, self.choose(feat, cands, additive=False)

    # fillet / chamfer: edges by agreement with the exact solid ------------------
    def f_dress(self, f, op, chamfer=False):
        body = self.target_body("join")
        base = body.Tip
        if base is None or base.Shape.isNull():
            raise RuntimeError("nothing to fillet")
        shape = base.Shape
        made = []
        for st in op.get("sets", []):
            sec = st.get("section", {}).get("size", {})
            ref = sec.get("value") if sec.get("kind") in ("radius", "distance", "equal_distance") else None
            if ref is None:
                for k in ("distance", "radius", "size"):
                    if isinstance(st.get(k), dict):
                        ref = st[k]
            val, expr = self.param(ref)
            if not val:
                raise RuntimeError("size not decoded")
            n_picks = len(picks(st.get("edges")))
            edges = self.find_dressed_edges(shape, val, chamfer)
            if not edges:
                raise RuntimeError(f"no edge of the model takes a {'chamfer' if chamfer else 'fillet'} "
                                   f"of {val:g} mm that the exact solid has")
            feat = body.newObject("PartDesign::Chamfer" if chamfer else "PartDesign::Fillet",
                                  f["name"].replace("-", "_"))
            feat.Label = f["name"] if len(op["sets"]) == 1 else f"{f['name']} ({len(made) + 1})"
            feat.Base = (body.Tip if made else base, [f"Edge{i}" for i in edges])
            if chamfer:
                feat.ChamferType = "Equal distance"
                self.bind(feat, "Size", ref)
            else:
                self.bind(feat, "Radius", ref)
            self.doc.recompute()
            if not feat.isValid():
                raise RuntimeError(f"FreeCAD could not {'chamfer' if chamfer else 'fillet'} "
                                   f"the {len(edges)} edges")
            made.append(feat)
            shape = feat.Shape
            note = f"{len(edges)} edges (SolidWorks: {n_picks} picks)"
            self.last_note = note
        return made[-1], 1.0

    def find_dressed_edges(self, shape, size, chamfer):
        """Edges of shape that, dressed with size, give a face lying on the exact solid."""
        ex = self.exact_c
        out = []
        for i, e in enumerate(shape.Edges, 1):
            try:
                mid = e.valueAt(0.5 * (e.FirstParameter + e.LastParameter))
                if ex.distToShape(Part.Vertex(mid))[0] < 1e-4:
                    continue                  # still a sharp edge in the final part
                if chamfer:
                    tried = shape.makeChamfer(size, [e])
                else:
                    tried = shape.makeFillet(size, [e])
                new = [fc for fc in tried.Faces
                       if not any(fc.isSame(g) for g in shape.Faces)
                       and fc.Surface.__class__.__name__ in (("Plane",) if chamfer else
                                                             ("Cylinder", "Toroid", "Sphere", "BSplineSurface",
                                                              "SurfaceOfRevolution"))]
                ok = False
                for fc in new:
                    u0, u1, v0, v1 = fc.ParameterRange
                    c = fc.valueAt(0.5 * (u0 + u1), 0.5 * (v0 + v1))
                    if ex.distToShape(Part.Vertex(c))[0] < 1e-3:
                        ok = True
                if ok:
                    out.append(i)
            except Exception:
                continue
        return out

    # patterns: seed = the solid feature before, verified by agreement -----------
    def f_pattern(self, f, op):
        body = self.target_body("join")
        lay = op.get("layout", {})
        seed = self.last_solid
        if seed is None:
            raise RuntimeError("pattern seed not known")
        if lay.get("kind") == "linear":
            v = lay["value"]
            feat = body.newObject("PartDesign::LinearPattern", f["name"].replace("-", "_"))
            feat.Label = f["name"]
            feat.Originals = [seed]
            first = v["first"]
            d = first["direction"].get("resolved")
            if not d:
                raise RuntimeError("pattern direction not resolved")
            feat.Direction = (self.datum_line(V(0, 0, 0), vec(d), f"{f['name']} direction"), [""])
            sp = first["run"]["spacing"]
            if sp.get("kind") != "pitch":
                raise RuntimeError(f"pattern spacing {sp.get('kind')} not supported")
            cnt, cexpr = self.param(sp["value"]["count"])
            pitch, pexpr = self.param(sp["value"]["pitch"])
            props = feat.PropertiesList
            if "Mode" in props and "Offset" in props:
                feat.Mode = "Spacing" if "Spacing" in feat.getEnumerationsOfProperty("Mode") else feat.Mode
                feat.Offset = pitch
                if pexpr: feat.setExpression("Offset", pexpr)
            else:
                feat.Length = pitch * (cnt - 1)
                if pexpr and cexpr: feat.setExpression("Length", f"{pexpr} * ({cexpr} - 1)")
            feat.Occurrences = int(cnt)
            if cexpr: feat.setExpression("Occurrences", cexpr)
            if "second" in v and v["second"]:
                sec = v["second"]
                d2 = sec["direction"].get("resolved")
                sp2 = sec["run"]["spacing"]["value"]
                c2, c2e = self.param(sp2["count"]); p2, p2e = self.param(sp2["pitch"])
                if "Direction2" in props:
                    feat.Direction2 = (self.datum_line(V(0, 0, 0), vec(d2), f"{f['name']} direction 2"), [""])
                    if "Offset2" in props and "Mode2" in props:
                        feat.Mode2 = "Spacing"; feat.Offset2 = p2
                        if p2e: feat.setExpression("Offset2", p2e)
                    else:
                        feat.Length2 = p2 * (c2 - 1)
                        if p2e and c2e: feat.setExpression("Length2", f"{p2e} * ({c2e} - 1)")
                    feat.Occurrences2 = int(c2)
                    if c2e: feat.setExpression("Occurrences2", c2e)
                else:
                    raise RuntimeError("two-direction linear patterns need FreeCAD with Direction2")
        elif lay.get("kind") in ("circular", "polar"):
            v = lay["value"]
            feat = body.newObject("PartDesign::PolarPattern", f["name"].replace("-", "_"))
            feat.Label = f["name"]
            feat.Originals = [seed]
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
                feat.Angle = math.degrees(ang) * cnt if math.degrees(ang) * cnt <= 360 else 360
                if aexpr: feat.setExpression("Angle", f"{aexpr} * {cexpr or cnt}")
            else:
                feat.Angle = math.degrees(ang)
                if aexpr: feat.setExpression("Angle", aexpr)
        else:
            raise RuntimeError(f"{lay.get('kind')} pattern not supported")
        self.doc.recompute()
        if not feat.isValid():
            raise RuntimeError("FreeCAD could not pattern the seed feature")
        add = not seed.isDerivedFrom("PartDesign::FeatureSubtractive")
        return feat, self.score(feat, add)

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
                self.report.append((f["name"], kind, "suppressed", "")); continue
            if kind == "sketch":
                try:
                    sk = self.get_sketch(op["value"], f["name"])
                    n_ok, n_all, n_rel = self.sk_stats
                    self.report.append((f["name"], kind, "ok",
                                        f"{len(sk.Geometry)} geometry, {sk.ConstraintCount} constraints "
                                        f"({n_rel} SolidWorks relations, {n_ok}/{n_all} mapped ones kept), "
                                        f"{sk.solve() == 0 and 'solves' or 'does not solve'}"))
                except Exception as e:
                    self.report.append((f["name"], kind, "skipped", str(e)))
                continue
            h = handlers.get(kind)
            if h is None:
                self.report.append((f["name"], kind, "unsupported", "")); continue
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
                note = self.last_note or (f"agrees {sc * 100:.2f}% with the exact solid" if sc is not None else "")
                if self.last_note_extra:
                    note += f" ({self.last_note_extra})"
                self.report.append((f["name"], kind, "ok" if sc is None or sc > 0.999 else "approx", note))
                if kind in ("extrude", "revolve", "hole"):
                    self.last_solid = feat
            except Exception as e:
                self.undo_failed(f)
                self.report.append((f["name"], kind, "failed", str(e)))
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


def geometry_doc(path, name):
    tmp = tempfile.mkdtemp(prefix="cadconv_sw_")
    try:
        solids, raw = exact_shape(path, tmp)
    finally:
        shutil.rmtree(tmp, True)
    doc = App.newDocument("cadconv")
    shapes = solids or [raw]
    for k, s in enumerate(shapes):
        doc.addObject("Part::Feature", name if len(shapes) == 1 else f"{name}_{k + 1}").Shape = s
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
    ok, note = compare(b.bodies, exact)
    counts = {}
    for _, _, st, _ in b.report:
        counts[st] = counts.get(st, 0) + 1
    lines = [f"{n} [{k}]: {st}" + (f" — {nt}" if nt else "") for n, k, st, nt in b.report]
    summary = (f"history {'matches' if ok else 'differs from'} the exact solid ({note}); features: "
               + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
    for ln in lines:
        log("  " + ln)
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
