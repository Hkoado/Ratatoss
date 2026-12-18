# PyInstaller shares one onedir runtime between the windowed and console entry points.
from pathlib import Path

windows = Path(SPECPATH)
root = windows.parent.parent
static = root / "ratatoss" / "static"
# Demo data under static/preview/ stays in the checkout, as in the wheel; build.py rejects a bundle with it.
static_files = [
    (str(path), (Path("ratatoss/static") / path.parent.relative_to(static)).as_posix())
    for path in sorted(static.rglob("*"))
    if path.is_file() and path.relative_to(static).parts[0] != "preview"
]
analysis = Analysis(
    [str(windows / "launcher.py")],
    pathex=[str(root)],
    datas=[
        *static_files,
        (str(root / "spec" / "db" / "node.sql"), "ratatoss/_sql"),
        (str(root / "spec" / "db" / "controller.sql"), "ratatoss/_sql"),
    ],
)
archive = PYZ(analysis.pure)
web = EXE(archive, analysis.scripts, exclude_binaries=True, name="Ratatoss",
          console=False, upx=False)
terminal = EXE(archive, analysis.scripts, exclude_binaries=True, name="Ratatoss-Terminal",
               console=True, upx=False)
distribution = COLLECT(web, terminal, analysis.binaries, analysis.datas, name="Ratatoss", upx=False)
