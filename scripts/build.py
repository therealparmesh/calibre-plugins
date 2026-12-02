"""Build deterministic, installable calibre plugin ZIPs."""

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
dist = root / "dist"
dist.mkdir(exist_ok=True)
for source in sorted(root.glob("*/plugin")):
    plugin = source.parent.name
    target = dist / f"{plugin}-calibre-plugin.zip"
    with TemporaryDirectory(dir=dist) as directory:
        built = Path(directory) / target.name
        with ZipFile(built, "w") as archive:
            for path in sorted(source.iterdir()):
                if path.suffix in {".py", ".txt"}:
                    entry = ZipInfo(path.name)
                    entry.create_system = 3
                    entry.external_attr = 0o644 << 16
                    archive.writestr(
                        entry, path.read_bytes(), compress_type=ZIP_DEFLATED
                    )
        built.replace(target)
    print(target.relative_to(root))
