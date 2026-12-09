from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules


root = Path(SPECPATH).parent
backend = root / "backend" / "src"
analysis = Analysis(
    [str(root / "desktop" / "backend_entry.py")],
    pathex=[str(backend)],
    datas=[
        (str(backend / "app" / "domain" / "demo.json"), "app/domain"),
        (str(backend / "app" / "domain" / "boss_cities.json"), "app/domain"),
        *(
            (str(root / "extension" / script), "extension")
            for script in ("page.js", "liepin.js", "liepin-greeting.js")
        ),
        *collect_data_files("tzdata"),
    ],
    hiddenimports=[
        "sqlalchemy.dialects.sqlite.aiosqlite",
        "uvicorn.logging",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.lifespan.on",
        *collect_submodules("langgraph.checkpoint.sqlite"),
    ],
    excludes=["pytest", "mypy"],
)
archive = PYZ(analysis.pure)
binary = EXE(
    archive, analysis.scripts, exclude_binaries=True, name="fkjob-backend", console=True
)
bundle = COLLECT(binary, analysis.binaries, analysis.datas, name="fkjob-backend")
