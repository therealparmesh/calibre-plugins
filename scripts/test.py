"""Exercise the built ZIPs in disposable calibre profiles."""

import argparse
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

root = Path(__file__).resolve().parents[1]
plugins = ("ebook-metadata-repair", "xteink")
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("plugin", nargs="?", choices=plugins)
parser.add_argument(
    "--live", action="store_true", help="also check live ebook metadata and covers"
)
parser.add_argument("--tag", help="verify the release tag against the packaged version")
args = parser.parse_args()
if args.tag and not args.plugin:
    parser.error("--tag needs a plugin name")

for plugin in (args.plugin,) if args.plugin else plugins:
    tests = root / plugin / "tests"
    archive = root / "dist" / f"{plugin}-calibre-plugin.zip"
    with TemporaryDirectory() as temp:
        env = dict(os.environ, CALIBRE_CONFIG_DIRECTORY=str(Path(temp) / "profile"))
        subprocess.run(["calibre-customize", "-a", archive], env=env, check=True)
        if args.tag:
            version = subprocess.check_output(
                [
                    "calibre-debug",
                    "-c",
                    """import sys
from calibre.customize.zipplugin import loader
print(".".join(map(str, loader.load(sys.argv[1]).version)))""",
                    "--",
                    archive,
                ],
                env=env,
                text=True,
            ).strip()
            if args.tag != f"{plugin}-v{version}":
                parser.error(
                    f"{args.tag} does not match the packaged {plugin} version {version}"
                )
        if plugin == "xteink":
            subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", tests],
                env=env,
                check=True,
            )
            subprocess.run(
                ["calibre-debug", "-e", tests / "calibre_integration.py"],
                env=env,
                check=True,
                timeout=90,
            )
        else:
            subprocess.run(
                ["calibre-debug", "-e", tests / "integration.py"], env=env, check=True
            )
            if args.live:
                subprocess.run(
                    ["calibre-debug", "-e", tests / "live.py"], env=env, check=True
                )
