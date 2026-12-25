# Soleneth Modules

Official and community-contributed game modules (`module.json`) and optional sandboxed custom interfaces (`panel.html`, `companion.html`, and `hud.html`) for **Soleneth Desktop** and the **Soleneth Phone/Tablet Companion Deck**.

Modules define declarative telemetry rules, keybind scanners, voice triggers, VR presets, Companion Deck widgets, and optional Character Roster defaults—allowing Soleneth to automatically hot-swap to the right profile and UI when a supported game launches.

Multiple authors can publish alternative packs for the same game without merge conflicts. Each game lives under `modules/<game_id>/<author_id>/`, with `soleneth/` reserved exclusively for official maintainer-maintained packs.

---

## Installing Modules

### Option 1: In-App (Recommended)
1. Open **Soleneth Desktop** → **Games** tab → click **🌐 Community Modules** (or open **☰ → Games → GitHub Repo** on your **Phone Companion**).
2. Click **Install** (or **Update**) next to any game module pack.
3. Soleneth automatically downloads and validates `module.json`—along with `panel.html`, `companion.html`, and `hud.html` if included—with no restart required.

### Option 2: Manual Download
1. Download the author pack folder from `modules/<game_id>/<author_id>/` (`module.json`, plus optional HTML panels).
2. Copy the files into your user modules directory named by the canonical `<game_id>` (so future Soleneth updates never overwrite it):
   * **Installed Windows build:** `%LOCALAPPDATA%\Soleneth\data\game_modules\<game_id>\`
   * **Running from source:** `data/game_modules/<game_id>/`
3. Restart Soleneth or click **Refresh** in the **Games** tab.

---

## Repository Structure

Each game uses a nested `modules/<game_id>/<author_id>/` layout:

```text
Soleneth-Modules/
├── index.json                         # Auto-generated catalog fetched by Desktop & Phone Companion
├── .github/
│   ├── CODEOWNERS                     # Protects official soleneth/ folders, scripts, and workflows
│   └── workflows/
│       ├── validate-pr.yml            # Automated PR validator + official author gate
│       └── build-index.yml            # Rebuilds index.json on merge
├── modules/
│   └── elite_dangerous/
│       └── soleneth/
│           ├── module.json            # Required: Tier 1 declarative config (<= 2 MB) + optional sound_packs URLs
│           ├── panel.html             # Optional: Desktop Bridge / Dashboard UI (<= 1 MB)
│           ├── companion.html         # Optional: Phone / Tablet Companion Deck UI (<= 1 MB)
│           ├── hud.html               # Optional: Floating HUD Overlay UI (<= 1 MB)
│           ├── extension.sig.json     # First-party Ed25519 signature for signed .py files
│           ├── *.py                   # First-party signed Python extension modules (official only)
│           └── soundpacks/
│               └── Elite_Dangerous_Cat_V1.zip   # Official first-party sound packs (official only)
├── scripts/
│   ├── validate_modules.py            # Automated PR validator (nested layout + anti-spoofing + Ed25519 + sound_packs)
│   ├── sign_extension.py              # Maintainer CLI to sign first-party .py extensions
│   └── build_index.py                 # Rebuilds index.json on merge
└── README.md
```

---

## Hosting & Trust Policy (Tier 1 vs. Tier 2)

To keep this repository fast, safe, and free of DMCA/supply-chain risk, only declarative JSON and sandboxed HTML may be uploaded in community PRs:

| Asset Type | Official (`modules/<game_id>/soleneth/`) | Community (`modules/<game_id>/<author>/`) |
| :--- | :--- | :--- |
| **`module.json`** | Hosted here (<= 2 MB) | Hosted here (<= 2 MB) |
| **`panel.html` / `companion.html` / `hud.html`** | Hosted here (<= 1 MB each) | Hosted here (<= 1 MB each, sandboxed) |
| **Python Extensions (`.py`)** | Hosted here (Ed25519 signed) | Self-hosted in your own GitHub repo (opt-in Tier 2) |
| **Sound Packs (`.zip` / audio)** | Hosted here under `soleneth/soundpacks/` (or official Releases) | Self-hosted in your own GitHub repo (explicit user click + pinned SHA-256) |

> **Licensing Rule:** Do not submit or link copyrighted game rips, movie/TV audio, commercial stock packs (e.g., Envato), or music you do not have explicit redistribution rights for. Only distribute **Original** or **CC0 / Public Domain** audio. Users who want private personal clips can drop them directly into their local `data/game_modules/<game_id>/sounds/<subdir>/` folder without uploading them to GitHub.

---

## Official Modules & Anti-Spoofing Policy

* **Reserved `soleneth/` Folder:** `modules/<game_id>/soleneth/` is strictly reserved for official maintainer packs maintained by `@Retholtz`. Community Pull Requests that create, edit, rename, or delete anything under `modules/*/soleneth/` are automatically blocked by CI and protected by `CODEOWNERS`.
* **GitHub-Username Folder Ownership:** Community pack folders (`modules/<game_id>/<author_id>/`) must match the PR author's **GitHub username** in lowercase `snake_case` (replacing hyphens `-` with `_`, e.g. GitHub user `Joe-Pilot` uses `modules/star_citizen/joe_pilot/`). Because GitHub usernames are globally unique, two creators with the same display name never collide, and CI automatically blocks any other user from overwriting, renaming, or deleting your folder—only you and `@Retholtz` can modify it.
* **Reserved Author Names:** Community packs cannot use reserved author folder names (`soleneth`, `official`, `soleneth_official`, `soleneth_team`, `soleneth_dev`, `soleneth_admin`, `retholtz`, `admin`, `staff`, `moderator`, `system`), cannot set `"author"` to spoof `Soleneth` / `Retholtz` / `Official`, and cannot set `"official": true`.
* **First-Party Signed Extensions:** Official packs under `modules/<game_id>/soleneth/` (such as **Elite Dangerous**) may include `.py` extension files signed with `extension.sig.json` (Ed25519) for features declarative JSON cannot handle (journal indexing, route plotters, EDDN sync).
* **Community Pull Requests (Tier 1 Only):** Community packs are strictly Tier 1 (`module.json`, `panel.html`, `companion.html`, `hud.html`). Unsigned or community-submitted `.py` files, `.zip` archives, audio files, and `soundpacks/` folders are automatically rejected by CI.
* **Self-Hosted Tier 2 Plugins & Sound Packs:** Community developers are welcome to host Tier 2 `extension.py` plugins and downloadable `.zip` sound packs in their own GitHub repositories (see **Hosting & Trust Policy** and **Sound Packs & Ship Pets** below).

---

## Contributing a Game Module

Community game packs are welcome! All Pull Requests are validated automatically by GitHub Actions.

### Module Guidelines (`module.json`)
* **Nested Game / Author Path:** Place your files in `modules/<game_id>/<author_id>/module.json` where `<game_id>` is lowercase `snake_case` and `<author_id>` matches your **GitHub username** in lowercase `snake_case` (hyphens `-` replaced with `_`, e.g., `@Joe-Pilot` uses `modules/star_citizen/joe_pilot/module.json`). You may still put any friendly (non-reserved) display name in `"author"` inside `module.json`.
* **Canonical `module_id`:** `"module_id"` inside `module.json` must match the `<game_id>` parent folder (for example, `modules/star_citizen/joe_pilot/module.json` has `"module_id": "star_citizen"`). Optional `"author_id"` must match `<author_id>`.
* **Declarative JSON & HTML Only (Community PRs):** Only `module.json`, `panel.html`, `companion.html`, and `hud.html` are allowed in community-submitted folders. Python scripts, executables, nested subfolders, `__pycache__/`, and binary assets are rejected by CI.
* **File Size Limit:** Maximum **2 MB** for `module.json`.
* **Required Metadata:** Include `"module_id"`, `"display_name"`, `"version"`, `"author"`, `"description"`, and `"executables"` (or `"process_names"`).
* **No Personal Data or Secrets:** Strip API keys, tokens, callsigns, `copilot_log` entries, and machine-specific file paths before submitting.

### Catalog Metadata (`index.json`)
GitHub Actions automatically builds `index.json` sorted by `game_id` (with official `soleneth` packs first, then community authors alphabetically). Each entry includes:
* `id` (backwards-compatible key: `<game_id>` for official, `<game_id>__<author_id>` for community)
* `package_id` (`<game_id>/<author_id>`), `game_id`, `author_id`, `official`
* `updated_at` (ISO-8601 timestamp from Git history)
* `features` (derived badges such as `"Official"`, `"Desktop Panel"`, `"Phone Companion"`, `"HUD Overlay"`, `"Signed Extension"`, `"Vision HUD"`, `"HTTP Telemetry"`, `"Live Telemetry"`, `"Keybind Scanner"`, `"Voice Triggers"`, `"VR Presets"`, `"Character Roster"`, `"Companion Deck"`, `"Sound Packs"`, `"Ship Pets"`)
* `stats` (counts for triggers, keybinds, sequences, VR presets, Companion Deck tabs, HUD tabs, characters, POIs, sound packs, and `telemetry_provider`)
* `has_sound_packs`, `has_ship_pets`, and mirrored `sound_packs` entries (when declared in `module.json`)
* Direct URLs for `module.json`, `panel.html`, `companion.html`, `hud.html`, and signed extensions.

### Optional Custom Panels (`panel.html`, `companion.html`, & `hud.html`)

| File | Target Surface | Purpose |
| :--- | :--- | :--- |
| **`panel.html`** | Desktop / Dual Monitor | Wide dashboard / Bridge UI rendered inside the Soleneth Desktop **Games** tab. |
| **`companion.html`** | Phone / Tablet (Companion PWA) | Mobile-first touch UI rendered inside the **Phone Companion Deck** alongside the universal `🎙️ HUD` tab. |
| **`hud.html`** | Floating Desktop / VR Overlay | Compact overlay tabs rendered inside the Soleneth Floating HUD. |

Games without `companion.html` automatically fall back to Soleneth's built-in generic Companion Deck widgets driven by `companion_tabs` in `module.json`.

* **Optional Labels:** Set `"panel_label"` (defaults to `"Dashboard"`) and/or `"companion_panel_label"` (defaults to `panel_label`, then `"Deck"`) in `module.json` (max 24 characters).
* **Self-Contained Sandbox Rules (<= 1 MB each):** All HTML panels are rendered inside `<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">` with `connect-src 'none'` and no `allow-same-origin`. Inline all CSS, JS, and SVGs inside the single HTML file—external CDN links, `fetch()`, `XMLHttpRequest`, `WebSocket`, popups, and `pywebview` calls are blocked by both CI validation and runtime CSP.

### Theming Custom Panels (`panel.html`, `companion.html`, & `hud.html`)

Soleneth **automatically injects and live-updates** its theme CSS variables—along with `data-theme="dark" | "light"` and `color-scheme`—on `:root` inside every mounted module iframe. This covers **System**, **Dark**, **Light**, all built-in palettes, user-saved presets, and live customizer previews—**no JavaScript theme boilerplate is required**.

Simply style your panel using these standard CSS variables (with sensible fallback values so your file still previews cleanly when opened directly in a browser):

| Category | CSS Variables | Typical Usage |
| :--- | :--- | :--- |
| **Surfaces** | `--bg-core`, `--bg-panel`, `--bg-card`, `--bg-input`, `--bg-hover`, `--bg-deep`, `--bg-glass` | Page background, headers/rails, cards, inputs, hover states, inset wells, translucent HUD glass |
| **Borders** | `--border-subtle`, `--border-focus` | Card outlines, dividers, focused controls |
| **Primary Accent** | `--win-accent`, `--win-accent-hover`, `--win-accent-glow`, `--win-accent-soft`, `--win-accent-border`, `--win-accent-hover-bg` | Active tabs, primary highlights, accent-tinted buttons & borders |
| **Text** | `--text-main`, `--text-secondary`, `--text-dim`, `--text-muted`, `--text-bright` | Body text, subtitles, labels/hints, headings |
| **Semantic Accents** | `--accent-cyan`, `--accent-emerald`, `--accent-amber`, `--accent-rose`, `--accent-violet` | Badges, links, telemetry highlights, warnings |
| **Status** | `--status-green`, `--status-yellow`, `--status-red`, `--status-gray` | Connected/online, caution, error, offline indicators |

#### Starter CSS Snippet
```css
html, body {
  margin: 0;
  background: var(--bg-core, #202020);
  color: var(--text-main, #f1f5f9);
}
.card {
  background: var(--bg-card, #2d2d2d);
  border: 1px solid var(--border-subtle, #3d3d3d);
  border-radius: 10px;
}
.tab-btn.active {
  background: var(--win-accent-soft, rgba(0, 120, 212, 0.16));
  border-color: var(--win-accent-border, rgba(0, 120, 212, 0.50));
  color: var(--win-accent, #0078d4);
}
.muted { color: var(--text-dim, #a6a6a6); }
```

> **Tip (Canvas / Charts):** Most modules need zero theme JS. If your panel draws custom `<canvas>` or dynamic SVG colors, you can optionally listen for `window.addEventListener('message', ...)` and react when `event.data?.type === 'soleneth:theme'` (`event.data.theme` is `'dark'` or `'light'`, and `event.data.themePayload?.tokens` contains the full active hex/`rgba` map).

### How to Submit a Pull Request (No Git or Coding Tools Required)

1. **Fork this repository:** Click **Fork** in the top-right corner of this page, then click **Create fork**.
2. **Create your game/author folder and upload files:**
   * In your fork, open `modules/`, click **Add file → Create new file**, type `<game_id>/<your_username>/module.json` in the filename bar (GitHub creates both folders automatically), paste your JSON, and click **Commit changes**.
   * *(Optional)* Open your new `modules/<game_id>/<your_username>/` folder, click **Add file → Upload files**, drag in `panel.html`, `companion.html`, and/or `hud.html`, and click **Commit changes**.
3. **Do not edit `index.json`:** GitHub Actions regenerates and commits `index.json` automatically once your Pull Request is merged.
4. **Open a Pull Request:** Return to the main page of your fork, click **Contribute → Open pull request**, describe the game and any external prerequisites, and click **Create pull request**.
5. **Check automated validation:** GitHub automatically runs `validate_modules.py`. If a check fails with a red **✕**, click **Details** to see what needs fixing—you can edit files directly in the browser under **Files changed → Edit file**. Once it shows a green checkmark, a maintainer will review and merge it, and your pack will appear in Soleneth's **Community Game Modules** browser within a couple of minutes.

> **Updating your existing pack later?** Open your fork on GitHub, click **Sync fork → Update branch**, update the files inside your own `modules/<game_id>/<your_username>/` folder with a bumped `"version"` number, and open a new Pull Request.

---

## Sound Packs (For example: Ship Pets for Elite Dangerous)

Modules can declare optional downloadable `.zip` audio packs (for **Ship Pets/companions, SFX, UI cues, ambient soundscapes, radio chatter, or music**). Official packs are hosted under `modules/<game_id>/soleneth/soundpacks/*.zip` (or official GitHub Releases); community packs are self-hosted in the contributor's own GitHub repository.

### Supported Audio Formats
* `.opus` (recommended — smallest file size at high quality)
* `.ogg` (Vorbis)
* `.mp3`
* `.wav`
* `.flac`

Soleneth automatically decodes and resamples all supported formats to 24 kHz mono PCM using bundled `soundfile` (`libsndfile`) / `miniaudio`.

### Local Extraction Path

When a sound pack is installed, Soleneth downloads the `.zip`, verifies its SHA-256 digest, and extracts supported audio files safely into:

```text
data/game_modules/<module_id>/sounds/<subdir>/
```

A `.sound_pack.json` stamp file is stored alongside the clips to track the installed `version` and `sha256` for future updates. Because `extension.sig.json` only hashes `.py` files and ignores `sounds/` and `soundpacks/`, sound assets never invalidate Python extension signatures.

### Self-Hosting Community Sound Packs

Community authors may host sound-pack `.zip` files anywhere in their own GitHub repository (for example `<YourUser>/Soleneth-Soundpacks/<game_id>/...` or via GitHub Releases on their own repo) and point to them in `module.json`.

**Important:** `download_url` must be a direct HTTPS `.zip` URL, not a GitHub folder webpage:
* **Recommended (Release asset):** `https://github.com/<User>/<Repo>/releases/download/<tag>/My_Sound_Pack.zip`
* **Also supported (raw file):** `https://raw.githubusercontent.com/<User>/<Repo>/main/<game_id>/soundpacks/My_Sound_Pack.zip`

For security, external (non-`Retholtz/Soleneth-Modules`) sound packs:
* **Strictly require a pinned 64-character `sha256` digest** (prevents silent file swaps after PR approval).
* **Never auto-download silently** — Soleneth shows the hosting GitHub owner (`External pack by <User> on GitHub`) and requires an explicit click on **Download External Pack**.

### Manifest Schema (`ship_pets` & `sound_packs`)

Declare optional packs in `modules/<game_id>/<author_id>/module.json`. `scripts/build_index.py` automatically mirrors `sound_packs` into `index.json` on merge and keeps the schema open-ended for custom metadata (`category`, `description`, `license`, `notes`, `tags`, `size_bytes`, etc.).

```json
{
  "ship_pets": {
    "enabled": true,
    "default_pet": "cat",
    "pets": [
      {
        "id": "cat",
        "label": "Cat",
        "icon": "🐱",
        "sound_pack_id": "pets/cat",
        "sound_subdir": "pets/cat"
      }
    ]
  },
  "sound_packs": {
    "pets/cat": {
      "id": "pets/cat",
      "label": "My Ship Cat Pack",
      "version": "1.0.0",
      "subdir": "pets/cat",
      "download_url": "https://raw.githubusercontent.com/<User>/<Repo>/main/<game_id>/soundpacks/My_Cat_V1.zip",
      "sha256": "<64-char-lowercase-hex-sha256>",
      "license": "CC0",
      "notes": "Optional short note shown in tooltip"
    }
  }
}
```

### Security & Size Limits
* `download_url` must be HTTPS on `github.com` or `raw.githubusercontent.com` ending in `.zip` (redirects allowed only to GitHub Release asset hosts).
* `subdir` must be a safe relative POSIX path matching `^[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*$` (no `..`, backslashes, or drive letters).
* Max `.zip` download size: **50 MB** | Max unpacked total: **80 MB** | Max audio files per pack: **500**.
* Max per-clip limits: **10 MB** file size and **15 seconds** duration per individual sound file.
* Encrypted entries, symlinks, hidden dotfiles, path traversal (`../`), and non-audio files are rejected or skipped during extraction.

### Ship Pet Filename Convention

Name clips `<Pet>_<Behavior>_<NN>.opus` (for example, `Cat_Breaking_Glass_01.opus`, `Cat_Zoomie_02.opus`, `Cat_Meow_03.opus`). Soleneth strips the trailing numeric index to classify each file automatically by behavior, crew reaction chance, and preferred crew role.

---

## Versioning
Use Semantic Versioning (`MAJOR.MINOR.PATCH`) in `module.json`:
* **PATCH (`1.0.1`):** Typo fixes, label tweaks, or minor panel adjustments.
* **MINOR (`1.1.0`):** New triggers, keybinds, VR presets, or a newly added `panel.html` / `companion.html` / `hud.html`.
* **MAJOR (`2.0.0`):** Breaking schema changes or updates requiring a newer Soleneth version.
