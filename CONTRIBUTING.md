# Contributing

Install [mise](https://mise.jdx.dev/) and calibre 9.19 or later. From the repository root:

```sh
mise install
mise run fmt
mise run check
mise run test
```

Tests install the ZIPs in temporary profiles. The XTEINK tests use a simulated reader.
To check live metadata and cover downloads as well, run `mise run test ebook-metadata-repair --live`.

## Release a plugin

1. Set its version in `plugin/__init__.py` inside the plugin directory. Update the download link in its README.
2. Run `mise run build`. The installable ZIPs are in `dist/`.
3. Commit using [Conventional Commits](https://www.conventionalcommits.org/) and push to main.
4. Create and push an annotated tag for the plugin, such as `ebook-metadata-repair-v1.0.1` or `xteink-v1.0.1`. GitHub checks the version, tests the ZIP, and publishes it.

For XTEINK driver changes, see the [stock transfer protocol](https://github.com/pablohc/esp32-reader-re-workflow/blob/main/devices/Xteink-X4-Stock/findings/software/companion_app_protocol.md)
and the [original X3 plugin](https://www.mobileread.com/forums/showthread.php?p=4607328).
