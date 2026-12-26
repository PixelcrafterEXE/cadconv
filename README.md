# cadconv

Convert CAD files from the command line or by right-clicking them in GNOME Files.

![A right-click on a STEP file in GNOME Files, "Convert to", 3MF: the window shows a spinner, the current step, the time and a Cancel button until the new file is there](docs/files.gif)

- **Reads almost anything**: STEP, IGES, SolidWorks, Inventor, CATIA, NX, Creo, Solid Edge, Rhino, Fusion 360, meshes and more.
- **Keeps the feature history** of SolidWorks parts converted to FreeCAD: sketches with constraints, pads, pockets,
  holes, fillets, patterns and a parameter spreadsheet, checked against the exact solid.
- **Never leaves broken files**: a failed or cancelled conversion writes nothing and doesn't touch an existing file.

[FreeCAD](https://www.freecad.org) does the importing and exporting.
[cadmpeg](https://github.com/cadmpeg/cadmpeg) reads the proprietary formats FreeCAD can't.

## Install

On Arch Linux and its relatives:

```sh
sudo pacman -S --needed freecad nautilus-python libnotify
git clone https://github.com/PixelcrafterEXE/cadconv.git
cd cadconv
mkdir -p ~/.local/bin ~/.local/share/nautilus-python/extensions
ln -s "$PWD/cadconv" ~/.local/bin/
ln -s "$PWD/nautilus/cadconv_menu.py" ~/.local/share/nautilus-python/extensions/
nautilus -q    # Files shows the menu after a restart
```

`~/.local/bin` has to be in your `PATH`. Only `freecad` is required, the rest depends on what you need:

| package | for |
|---|---|
| `cadmpeg-bin` (AUR) | SolidWorks and the other formats read through cadmpeg |
| `python-olefile` and the **InventorLoader** addon (FreeCAD's Addon Manager) | Inventor `.ipt`/`.iam` and ACIS `.sat`/`.sab` |
| `nautilus-python`, `libnotify` | the menu in GNOME Files and its notifications |

## Command line

![cadconv converts four files to 3MF in a terminal, with a live line that shows the current file, step and time](docs/terminal.gif)

```sh
cadconv part.sldprt                    # part.step next to it
cadconv -t fcstd -o out/ *.SLDPRT      # FreeCAD documents with feature history
cadconv -t stl -f bracket.ipt          # overwrite an existing bracket.stl
cadconv --list                         # FreeCAD's import and export formats
```

| option | |
|---|---|
| `-t FMT` | target format: `step` (default), `iges`, `brep`, `stl`, `obj`, `3mf`, `fcstd` or any other FreeCAD export type |
| `-o DIR` | output directory (default: next to each input) |
| `-f` | overwrite existing outputs (otherwise they are skipped) |
| `-v` | show FreeCAD's output and tracebacks |
| `--timeout S` | seconds per file (default 600) |
| `--no-history` | SolidWorks parts: only the exact solid, no feature history |

Each file gets a result line (`OK`, `FAIL` with the reason, or `SKIP`), followed by a summary. The exit status is 1 if
any file failed. The live line appears only in a terminal, so scripts and pipes get plain output.

Every file is converted in its own FreeCAD process, so a crash or a hang affects only that file.

## GNOME Files

Select one or more CAD files, right-click and choose **Convert to**: STEP, IGES, BREP, STL, OBJ, 3MF or FreeCAD. The
result is written next to each file, and existing files are never overwritten.

While it works, the window shows the current step, the elapsed time and a **Cancel** button. You can close the message
or the window, the conversion goes on and a notification tells you the outcome.

## Formats

**Read**

| format | extensions | through |
|---|---|---|
| STEP, IGES, BREP, FreeCAD | `.step .stp .stpz .iges .igs .brep .brp .fcstd` | FreeCAD |
| Meshes | `.stl .obj .3mf .ply .off .gltf .glb .dae` … | FreeCAD |
| Autodesk Inventor | `.ipt` (also 2027 and later), `.iam` | InventorLoader |
| ACIS | `.sat .sab` | InventorLoader |
| SolidWorks | `.sldprt .sldasm` | cadmpeg |
| CATIA V5 | `.catpart` | cadmpeg |
| Siemens NX, PTC Creo | `.prt` | cadmpeg |
| Solid Edge | `.par .psm .asm` | cadmpeg |
| Rhino | `.3dm` | cadmpeg |
| Fusion 360 | `.f3d .f3z` | cadmpeg |
| IronCAD, Alibre | `.ics .ad_prt .ad_asm` | cadmpeg |
| eDrawings, PVZ, USD | `.eprt .easm .pvz .usd .usda .usdc .usdz` | cadmpeg |

The parts of an Inventor assembly have to be in the same folder tree as the assembly. If FreeCAD fails to import a
file, cadconv tries cadmpeg as well. `cadmpeg formats` lists everything cadmpeg reads.

**Write**: everything FreeCAD exports, typically STEP, IGES, BREP, STL, OBJ, 3MF, glTF and FCStd. A mesh converted to
STEP, IGES or BREP becomes a faceted shape, and a solid if the mesh is closed.

## Layout

| path | |
|---|---|
| `cadconv` | the command: runs one FreeCAD process per file and shows the progress |
| `lib/cadconv_fc.py` | runs inside FreeCAD: importers and exporters |
| `lib/sw_history.py` | SolidWorks design to FreeCAD PartDesign history |
| `nautilus/cadconv_menu.py` | the **Convert to** menu in GNOME Files |
| `aur/cadconv/PKGBUILD`, `.github/workflows/aur.yml` | Arch Linux packaging |

## License

[MIT](LICENSE)
