# Local Bird ID

A standalone, local bird-identification practice app powered by eBird's taxonomy and Cornell's Macaulay Library.

## Download for Mac & Windows (No Setup Required)

Go to the **[Releases](../../releases)** page on the right and download the ZIP for your computer:

- **Mac (M1 / M2 / M3 / M4 — most Macs since 2020):** `Local-Bird-ID-macOS-AppleSilicon.zip`
- **Mac (older Intel Mac):** `Local-Bird-ID-macOS-Intel.zip`
- **Windows:** `Local-Bird-ID-Windows.zip`

### First-Time Launch

- **macOS:** Unzip, move `Local Bird ID.app` to Applications (or Desktop), and double-click it. If macOS says it cannot verify the app, open **System Settings -> Privacy & Security**, scroll down, and click **Open Anyway** (one-time only).
- **Windows:** Right-click the ZIP -> **Extract All...**, open the folder, and double-click `Local Bird ID.exe`. If Windows SmartScreen appears, click **More info -> Run anyway** (one-time only).

Your web browser opens automatically with no terminal window. When you're finished, click the red **Stop Server** button in the top-right corner.

## Features

- **Custom lists from any bird in eBird's world taxonomy** (searchable or bulk-pasteable)
- **Full Macaulay Library filters** (photo/audio/video, quality sort, age, sex, tags, region, months, or paste any `media.ebird.org/catalog` filter URL)
- **Forgiving answer matcher** (accepts minor typos, 4-letter banding codes like `AMRO`/`RTHA`, eBird 6-letter codes, and shorthands like `rb wp` or `yr warb`)
- **Auto-advance on correct answer**, **Skip Image** (pull a different photo of the same bird), and **Next Bird** (automatically reveals the skipped bird)
- **Offline-safe Macaulay CSV mode** (import exported catalog CSVs)

## Publishing a New Release (Maintainer)

1. Copy your local cached `data/taxonomy.json` into `bundled_data/taxonomy.json` so friends don't need an eBird API key. (Never commit `data/` or `data/config.json`—`.gitignore` blocks them automatically.)
2. Commit and push to GitHub.
3. Tag a release to trigger automatic Windows + macOS builds:
   ```bash
   git tag v1.0.0
   git push origin v1.0.0
   ```
   GitHub Actions builds all three ZIPs, runs an automated health smoke test on each OS, and publishes them under **Releases** in ~5–8 minutes.
