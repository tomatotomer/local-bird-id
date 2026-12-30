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

- **2-bird background preloading:** Pre-fetches the next 2 birds and their photos/audio into local memory so moving between birds is nearly instant, with automatic buffer invalidation when filters or lists change
- **Custom lists from any bird in eBird's world taxonomy** (searchable or bulk-pasteable)
- **Full Macaulay Library filters** (photo/audio/video, quality sort, age, sex, tags, region, months, or paste any `media.ebird.org/catalog` filter URL)
- **Forgiving answer matcher** (accepts minor typos, 4-letter banding codes like `AMRO`/`RTHA`, eBird 6-letter codes, and shorthands like `rb wp` or `yr warb`)
- **Auto-advance on correct answer**, **Skip Image** (pull a different photo of the same bird), and **Next Bird** (automatically reveals the skipped bird)
- **Offline-safe Macaulay CSV mode** (import exported catalog CSVs)

## Publishing an Update via GitHub Web UI (No Terminal Needed)

1. Open your repository on GitHub, click **Add file -> Upload files**, upload the updated `app.py` (and `README.md`), and click **Commit changes**.
2. Click into the `templates` folder on GitHub, click **Add file -> Upload files**, upload the updated `index.html`, and click **Commit changes**.
3. Go to **Releases -> Draft a new release -> Choose a tag**, enter a new version tag (e.g. `v1.1.0`), choose **Create new tag on publish**, and click **Publish release**.
4. Wait ~5–8 minutes for GitHub Actions to build, smoke-test, and attach the new Windows and macOS ZIP downloads to that release automatically.
