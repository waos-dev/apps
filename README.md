# WaOS apps

The official package catalog for [WaOS](https://github.com/waos-dev/waos), served at
`https://list.waos.app/.well-known/waos/index.json`. WaOS pre-configures `list.waos.app` on first
run; users can install packages by short name (`waos install zed`, `waos install rg`,
`waos install xh`) or remove/replace the source like any other.

This repository builds nothing. Each package is built and released by its own repository (or
`waos-dev/waos` for official CLI ports). An hourly workflow collects each listed package's latest
version, verifies its SHA-256 digest and internal `manifest.toml`, copies the immutable `.wapk` and
icon PNG into Cloudflare R2 (`waos-list`), and publishes `.well-known/waos/index.json`.

## What is here

- [`catalog.toml`](catalog.toml): listed packages (`id` + `source`).
- [`collect.py`](collect.py): collects updated packages into R2 and writes `index.json`. Python
  3.11+ standard library only.
- [`.github/workflows/collect.yml`](.github/workflows/collect.yml): runs hourly, on changes to this
  repository, and on manual dispatch.

## Source index format (WaOS 4)

A WaOS 4 package source serves an `index.json` alongside its `.wapk` archives and optional icon PNGs:

```json
{
  "packages": [
    {
      "id": "waos.app/zed",
      "slug": "zed",
      "name": "Zed",
      "version": "0.2.0",
      "description": "GPU-accelerated code editor with native IME, file watching, and integrated terminal.",
      "homepage": "https://zed.dev",
      "repository": "https://github.com/waos-dev/zed",
      "license": "GPL-3.0 / Apache-2.0",
      "presentation": "window",
      "icon": "waos.app/zed/0.2.0/waos.app-zed.png",
      "package": "waos.app/zed/0.2.0/waos.app-zed-0.2.0.wapk",
      "size": 33512210,
      "sha256": "<64-char-hex-sha256>"
    }
  ]
}
```

- Bare domains (`list.waos.app`) resolve to `https://<domain>/.well-known/waos/index.json`.
- GitHub repositories (`github.com/<owner>/<repo>`) resolve to
  `https://github.com/<owner>/<repo>/releases/latest/download/index.json`.

## Dry run locally

```sh
python3 collect.py --out ./tmp-bucket
```
