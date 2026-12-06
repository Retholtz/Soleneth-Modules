# Soleneth Modules

Official and community-contributed game modules (`module.json`) and optional sandboxed custom interfaces (`panel.html` and `companion.html`) for **Soleneth Desktop** and the **Soleneth Phone/Tablet Companion Deck**.

Modules define declarative telemetry rules, keybind scanners, voice triggers, VR presets, Companion Deck widgets, and optional Character Roster defaults—allowing Soleneth to automatically hot-swap to the right profile and UI when a supported game launches.

---

## Installing Modules

### Option 1: In-App (Recommended)
1. Open **Soleneth Desktop** → **Games** tab → click **🌐 Community Modules** (or open **☰ → Games → GitHub Repo** on your **Phone Companion**).
2. Click **Install** (or **Update**) next to any game module.
3. Soleneth automatically downloads and validates `module.json`—along with `panel.html` and `companion.html` if included—with no restart required.

### Option 2: Manual Download
1. Download the game's folder from `modules/<game_id>/` (`module.json`, plus optional `panel.html` and `companion.html`).
2. Copy the `<game_id>` folder into your user modules directory (so future Soleneth updates never overwrite it):
   * **Installed Windows build:** `%LOCALAPPDATA%\Soleneth\data\game_modules\<game_id>\`
   * **Running from source:** `data/game_modules/<game_id>/`
3. Restart Soleneth or click **Refresh** in the **Games** tab.

---

## Repository Structure

Each game lives in its own snake_case folder under `modules/`, mirroring Soleneth's local `assets/game_modules/` and `data/game_modules/` layout:

```text
Soleneth-Modules/
├── index.json                       # Auto-generated catalog fetched by Desktop & Phone Companion
├── modules/
│   ├── crimson_desert/
│   │   └── module.json
│   ├── elite_dangerous/
│   │   ├── module.json              # Required: Tier 1 declarative config (<= 2 MB)
│   │   ├── panel.html               # Optional: Desktop Bridge / Dashboard UI (<= 1 MB)
│   │   └── companion.html           # Optional: Phone / Tablet Companion Deck UI (<= 1 MB)
│   └── msfs/
│       └── module.json
├── scripts/
│   ├── validate_modules.py          # Automated PR validator (Tier 1 + Ed25519 extensions)
│   ├── sign_extension.py            # Maintainer CLI to sign first-party .py extensions
│   └── build_index.py               # Rebuilds index.json on merge
└── README.md
```

---

## First-Party Python Extensions vs. Community Contributions

* **First-Party Signed Extensions:** Official games (such as **Elite Dangerous**) may include `.py` extension files signed with `extension.sig.json` (Ed25519) for features declarative JSON cannot handle (journal indexing, route plotters, EDDN sync).
* **Community Pull Requests (Tier 1 Only):** Community Pull Requests are strictly Tier 1 (`module.json`, `panel.html`, `companion.html`). Because Soleneth is solo-maintained, I do not have the bandwidth to security-audit third-party Python code, so unsigned `.py` files are automatically rejected by CI.
* **Self-Hosted Tier 2 Plugins:** Community developers are still welcome to build and host Tier 2 `extension.py` plugins on their own repositories; users can drop them into `data/game_extensions/<game_id>/` locally and approve them via Soleneth's SHA-256 trust gate.

---

## Contributing a Game Module

Community game packs are welcome! All Pull Requests are validated automatically by GitHub Actions.

### Module Guidelines (`module.json`)
* **Declarative JSON & HTML Only (Community PRs):** Only `module.json`, `panel.html`, and `companion.html` are allowed in community-submitted `modules/<game_id>/` folders. Unsigned Python scripts (`extension.py`), executables, nested subfolders, and binary assets are rejected by CI.
* **File Size Limit:** Maximum **2 MB** for `module.json`.
* **Snake_Case Folder & ID:** The folder name under `modules/` must match `module_id` in lowercase snake_case (for example, `modules/star_citizen/module.json` with `"module_id": "star_citizen"`).
* **Required Metadata:** Include `"module_id"`, `"display_name"`, `"version"`, `"author"`, `"description"`, and `"executables"` (or `"process_names"`).
* **No Personal Data or Secrets:** Strip API keys, tokens, callsigns, `copilot_log` entries, and machine-specific file paths before submitting.

### Optional Custom Panels (`panel.html` & `companion.html`)

| File | Target Surface | Purpose |
| :--- | :--- | :--- |
| **`panel.html`** | Desktop / Dual Monitor | Wide dashboard / Bridge UI rendered inside the Soleneth Desktop **Games** tab. |
| **`companion.html`** | Phone / Tablet (Companion PWA) | Mobile-first touch UI rendered inside the **Phone Companion Deck** alongside the universal `🎙️ HUD` tab. |

Games without `companion.html` automatically fall back to Soleneth's built-in generic Companion Deck widgets driven by `companion_tabs` in `module.json`.

* **Optional Labels:** Set `"panel_label"` (defaults to `"Dashboard"`) and/or `"companion_panel_label"` (defaults to `panel_label`, then `"Deck"`) in `module.json` (max 24 characters).
* **Self-Contained Sandbox Rules (<= 1 MB each):** Both files are rendered inside `<iframe sandbox="allow-scripts" referrerpolicy="no-referrer">` with `connect-src 'none'` and no `allow-same-origin`. Inline all CSS, JS, and SVGs inside the single HTML file—external CDN links, `fetch()`, `XMLHttpRequest`, `WebSocket`, popups, and `pywebview` calls are blocked by both CI validation and runtime CSP.

### Unified `postMessage` Contract (Desktop & Phone)

* **Inbound (Soleneth → Panel):**
  * `soleneth:state` — `{ type: "soleneth:state", game_id, status, active_game, telemetry, flags, tab_data }`
  * `soleneth:switch_panel_tab` — `{ type: "soleneth:switch_panel_tab", tab }` (voice tab switching)
  * `soleneth:action_result` — `{ type: "soleneth:action_result", request_id, action, result: { ok, status, message } }`
* **Outbound (Panel → Soleneth, rate-limited):**
  * `soleneth:action` — `{ type: "soleneth:action", request_id, action, payload }`
    * Allowlisted actions: `trigger_bind`, `speak`, `send_chat`, `toggle_chitchat`, `set_active_plotter_route`, `copy_next_system`, `refresh_snapshot`.
  * `soleneth:toast` — `{ type: "soleneth:toast", text: "Deploying landing gear" }`

### How to Submit a Pull Request (No Git or Coding Tools Required)

1. **Fork this repository:** Click **Fork** in the top-right corner of this page, then click **Create fork**.
2. **Create your game folder and upload files:**
   * In your fork, open `modules/`, click **Add file → Create new file**, type `<game_id>/module.json` in the filename bar (GitHub creates the folder automatically), paste your JSON, and click **Commit changes**.
   * *(Optional)* Open your new `modules/<game_id>/` folder, click **Add file → Upload files**, drag in `panel.html` and/or `companion.html`, and click **Commit changes**.
3. **Do not edit `index.json`:** GitHub Actions regenerates and commits `index.json` automatically once your Pull Request is merged.
4. **Open a Pull Request:** Return to the main page of your fork, click **Contribute → Open pull request**, describe the game and any external prerequisites, and click **Create pull request**.
5. **Check automated validation:** GitHub automatically runs `validate_modules.py`. If a check fails with a red **✕**, click **Details** to see what needs fixing—you can edit files directly in the browser under **Files changed → Edit file**. Once it shows a green checkmark, a maintainer will review and merge it, and your module will appear in Soleneth's **Community Game Modules** browser within a couple of minutes.

> **Updating an existing module later?** Open your fork on GitHub, click **Sync fork → Update branch**, upload your revised files with a bumped `"version"` number, and open a new Pull Request.

---

## Versioning
Use Semantic Versioning (`MAJOR.MINOR.PATCH`) in `module.json`:
* **PATCH (`1.0.1`):** Typo fixes, label tweaks, or minor panel adjustments.
* **MINOR (`1.1.0`):** New triggers, keybinds, VR presets, or a newly added `panel.html` / `companion.html`.
* **MAJOR (`2.0.0`):** Breaking schema changes or updates requiring a newer Soleneth version.