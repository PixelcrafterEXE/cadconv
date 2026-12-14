# cadconv

Convert CAD files from the command line or from the GNOME Files context menu.
cadconv drives [FreeCAD](https://www.freecad.org) for importing and exporting, and
uses [cadmpeg](https://github.com/cadmpeg/cadmpeg) for the proprietary formats
FreeCAD cannot read. SolidWorks parts converted to FreeCAD keep their **feature
history**: sketches with constraints, pads, pockets, holes, fillets, patterns and
a parameter spreadsheet, checked against the exact solid.

```
cadconv part.sldprt                    # -> part.step next to it
cadconv -t fcstd -o out/ *.SLDPRT      # FreeCAD documents with feature history
cadconv -t stl -f bracket.ipt          # overwrite an existing bracket.stl
cadconv --list                         # FreeCAD's import/export formats
```

| option | |
|---|---|
| `-t FMT` | target format (extension), default `step`: `step`, `iges`, `brep`, `stl`, `obj`, `3mf`, `fcstd`, or any other FreeCAD export type |
| `-o DIR` | output directory (default: next to each input) |
| `-f` | overwrite existing outputs (otherwise they are skipped) |
| `-v` | verbose: FreeCAD output and tracebacks |
| `--timeout S` | seconds per file (default 600) |
| `--no-history` | SolidWorks parts: exact solid only, no feature history |

Every input file is converted in its own FreeCAD process, so a crash or a hang
only affects that file. A hang is ended after `--timeout` seconds, together with
any cadmpeg process it started. Each file gets one result line (`cadconv: OK …`,
`cadconv: FAIL …: reason` or `cadconv: SKIP …`), then a summary. The exit status
is 1 if any file failed. cadconv never writes an empty file: an import that yields
no geometry fails. The output is written to a temporary file first and then
renamed, so a failed conversion neither leaves a partial file nor replaces an
existing one.

## Formats

**Read**

| format | extensions | via |
|---|---|---|
| STEP, IGES, BREP, FreeCAD | `.step .stp .stpz .iges .igs .brep .brp .fcstd` | FreeCAD |
| meshes | `.stl .obj .3mf .ply .off .gltf .glb .dae` … | FreeCAD |
| Autodesk Inventor | `.ipt` (also 2027+), `.iam` | ACIS data in the file → InventorLoader addon; assemblies are placed from the file's transforms, their parts must be in the same folder tree |
| ACIS | `.sat .sab` | InventorLoader addon |
| SolidWorks | `.sldprt .sldasm` | cadmpeg (parts: exact solid, or feature history for FreeCAD output) |
| CATIA V5, Siemens NX, PTC Creo, Solid Edge, IronCAD, Alibre, Rhino, Fusion 360, eDrawings, PVZ, Onshape bundles, USD | `.catpart .prt .par .psm .asm .ics .ad_prt .ad_asm .3dm .f3d .f3z .eprt .easm .pvz .usd .usda .usdc .usdz` … | cadmpeg → STEP → FreeCAD |

When FreeCAD has no importer for a format, or its import fails or comes back
empty, and `cadmpeg formats` lists the format, cadconv converts the file with
`cadmpeg convert` to a temporary STEP file and imports that.

**Write**: everything FreeCAD exports (`cadconv --list`), typically STEP, IGES,
BREP, STL, OBJ, 3MF, glTF and FCStd. Mesh inputs written to STEP/IGES/BREP become
faceted B-rep shapes (closed meshes become solids).

## GNOME Files menu

`nautilus/cadconv_menu.py` (nautilus-python) adds **Convert to** to the context
menu of CAD files: STEP, IGES, BREP, STL, OBJ, 3MF and FreeCAD, and
"FreeCAD with feature history" for SolidWorks parts. The results are written
next to the files; existing results are skipped, never overwritten. The
conversion runs in the background and a notification reports the outcome,
including the SolidWorks history summary. The menu appears after Files restarts
(`nautilus -q`).

## Install

Arch Linux (AUR):

```
pamac build cadconv
```

Dependencies:

* `freecad`, required.
* `cadmpeg-bin` (AUR), for SolidWorks and the other formats read through cadmpeg.
* `nautilus-python` and `libnotify`, for the Files menu.
* `python-olefile` and the **InventorLoader** FreeCAD addon, for Inventor `.ipt`
  and `.iam` files and ACIS `.sat`/`.sab` files. Install the addon with FreeCAD's
  Addon Manager.

From a checkout, `./cadconv` runs directly; it finds `lib/` next to itself. A
package installs `cadconv` to `/usr/bin`, the FreeCAD-side modules to
`/usr/share/cadconv`, and the menu extension to
`/usr/share/nautilus-python/extensions`.

## Layout

| path | |
|---|---|
| `cadconv` | command-line front end; runs one `freecadcmd` process per file |
| `lib/cadconv_fc.py` | runs inside FreeCAD: loaders (FreeCAD importers, Inventor/ACIS, SolidWorks, cadmpeg fallback) and exporters |
| `lib/sw_history.py` | SolidWorks CADIR → PartDesign history |
| `nautilus/cadconv_menu.py` | GNOME Files "Convert to" menu |
| `aur/cadconv/PKGBUILD`, `.github/workflows/aur.yml` | packaging |

## License

MIT, see `LICENSE`.
