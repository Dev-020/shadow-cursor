# Shared words

> Part of the [Shadow Cursor design system](../DESIGN_SYSTEM.md) (§8).

The words people, code and agents use for the UI, from the retired `UI_NOMENCLATURE.md`. Component names
and their parts are on the component entries in [`docs/components.json`](../components.json) (`also-called`, `parts`), indexed in [`docs/COMPONENTS.md`](../COMPONENTS.md).

**Tiers**

| Word | Meaning |
|---|---|
| Ambient tier | The light, non-modal layer: the pointer, the capsule and its response card, the HUD with its reading panel, the drawings and the run pill. |
| Dashboard tier (Full Shadow) | The full-screen workspace opened by a hotkey or the run pill: a scrim over the desktop (`color.scrim` at `opacity.scrim`) with widgets on the dashboard canvas. #118 replaces it. |
| Scrim (canvas scrim) | The translucent layer that dims the desktop and keeps the windows under it readable. |

**HUD presence states** (`src/hud_presence.py`)

| State | What the user sees |
|---|---|
| `in_use` | The bar solid, the panel rolled down with its background. |
| `clearing` | The panel's background and border gone; only the cards remain. The bar is a rounded capsule. |
| `rolled_up` | Only the bar. |
| `dormant` | The bar faded to a faint strip that still catches the mouse. |
| `minimized` | The HUD icon (44px square). |

**Conversation words** (`src/conversation.py`)

| Word | Meaning |
|---|---|
| Exchange | One prompt and its reply parts. States: `queued`, `running`, `answered`, `error`, `cancelled`. |
| Part | One reply or error in an exchange, from one agent. A reply's form is `short` or `long`. |
| Surface | Where a prompt was sent from: `capsule` or `hud`. |
| Shown on | Where an answer was shown: `card` (the response card) or `panel` (the reading panel). It follows the surface. |
| Thread | The exchanges for one target. The HUD shows one timeline holding both agents' exchanges. |
| Agents | Frontline (fast pointing answers), Middle-man (longer answers, documents and figures; the HUD's default target), Orchestrator and Workers. The names are placeholders. |
| Artifact | A middle-man document (Markdown with math) or figure (a PNG the app draws from a spec), with numbered versions. |

**Verbs**

| Verb | Meaning |
|---|---|
| Summon | Open a tier: `Ctrl + Alt + Space` for the capsule, a double tap for the HUD, `Alt + F2` for Full Shadow. |
| Dismiss | Close a tier and give focus back to the user's window (Key Rule 5). |
| Wake | The HUD returning to `in_use`: by focus, by the pointer resting on it for half a second, or by an answer arriving. Waking never takes keyboard focus. |
| Clear | The reading panel's background and border fading out when the HUD isn't in use. |
| Roll down / Roll up | The reading panel opening below the bar, or folding into it. |
| Keep shown / Stop keeping shown | Hold the HUD in use through focus loss until toggled off, or let it decay normally (#096). |
| Pin / Unpin | Keep the HUD's position across restarts, or forget it. |
| Minimize / Restore | Shrink the HUD to its icon, or bring it back by a click or the hotkey. |
| Hand off | Send a prompt to the orchestrator instead of the frontline (`Alt + F1`). |
| Go deeper | The frontline handing a question to the middle-man with `[DEEPER]`, so a full answer appears in the HUD. |
| Propose / Approve / Decline | The middle-man proposing work for the orchestrator on an elevation card, and the user's decision. Only Approve hands it on. |
| Open / Save as | Show an artifact's version in QuickLook (the HUD minimizes, or Full Shadow steps back, first), or copy it to a place the user picks. |
| Dock / Undock, Tear-away, Tab-dock, Collapse / Expand, Elevate, Clamp | Full Shadow widget moves: attach to a column or float; drag a tab out into its own widget; drop a header on another to tab them; fold the body into the header; bring to the top of the z-order; keep inside the screen. #118 redesigns these. |
