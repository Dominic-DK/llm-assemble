# LLM Assemble Playbooks

Model names below are roles, not fixed IDs: let `assemble.py route` or `assemble.py doctor --probe` pick the actual usable model for each role. Every critic step runs with `--critic-of <builder output dir>` (or `--different-from host` in Tier 1 `call`), and each Tier 2 builder is closed with `assemble.py gate`.

## Playbook A — Flagship UI/UX Full Refactoring

Use this playbook when overhauling a web application or operational console so every view shares a cohesive, high-craft visual language without breaking existing behavioral or test contracts.

### 1. Seal Invariants and Aesthetic Spec (Lead)
Before dispatching any UI worker, extract and freeze two contracts into `sealed-ui-spec.md`:
1. **Behavioral and Test Invariants**:
   - Exact DOM selectors, `data-*` attributes, hash routes (`#...`), button labels, ARIA roles, and test target literals that must remain verbatim.
   - Files that must not be edited (or may only receive additive class hooks).
2. **Aesthetic and Layout System**:
   - **Typographic Triad**:
     - *Display / Key Metrics*: authoritative editorial serif or high-contrast display weight with tight tracking.
     - *UI and Body*: clean neo-grotesque sans (`Pretendard`, `-apple-system`, `BlinkMacSystemFont`) with comfortable line-height (`1.5` to `1.65`) and no monospace spacing applied to prose.
     - *Data / Codes / Timestamps / Currency*: tabular monospace (`SF Mono`, `JetBrains Mono`, `font-variant-numeric: tabular-nums`) right-aligned in tables and KPI strips.
   - **Surface and Color Discipline**:
     - Warm neutral ground (`#F6F5F1` / `#F3F2EE`), crisp paper surface (`#FFFFFF`), deep charcoal ink (`#111315`), muted secondary ink (`#57595E`), hairline 1px borders (`#E2E0D8`).
     - At most 3 functional semantic signal colors (green for healthy/approved, amber for warning/review, red for critical/blocked) plus one restrained focus accent.
   - **Anti-Slop Rules**:
     - No decorative emojis in headers, buttons, badges, or section titles. Use geometric indicators (4-6px status dots, 1px rules, clean SVG strokes, or typographic labels).
     - Avoid nested box-inside-box cards with heavy drop shadows. Prefer hairline table grids, flush ledger strips, and clear typographic hierarchy.
     - Avoid raw internal debug hashes or endpoints on executive surfaces unless placed inside technical drawers.

### 2. Two-Wave Disjoint Implementation
- **Wave 1 (Foundation — Lead or Single Owner)**:
  - Lock `styles.css` (design tokens, unified shell, navigation rail, top bar, table system, status indicators, responsive rules) and shared chart components (`charts.tsx`).
- **Wave 2 (Parallel View Specialists via `assemble.py run --mode write`)**:
  - Worker A (`--backend codex-exec`, `--effort high`): Main overview and detail drawer (`overview.tsx`, `detail-drawer.tsx`).
  - Worker B (`--backend codex-exec`, `--effort high`): Operations workspace and audit log view (`operations.tsx`, `audit-log.tsx`).
  - Every worker receives `sealed-ui-spec.md` and the `styles.css` class contract via `--context-file` and strictly disjoint `--owned-path` flags.

### 3. Cross-Family UI/UX Critique (`read-only`)
- Dispatch a critic from a different family than the builders (`--backend auto --different-from openai --mode read-only --result-format review-json --critic-of ...`) to audit all modified `.tsx` and `.css` files for:
  1. Residual decorative emojis, hardcoded hex colors, or inline style clutter that bypasses design tokens.
  2. Cognitive overload or unclear domain wording for real operators.
  3. Visual seam mismatches between views or broken invariant strings.

### 4. Deterministic and Visual Gate (Lead)
1. Run `typecheck`, production `build`, and the full unit/E2E test suite.
2. Capture headless screenshots across primary routes at desktop (`1440x900`) and mobile (`390x844`) viewports and inspect every PNG directly.

---

## Playbook B — High-Density Technical Proposal, Case Study, and Executive Document Assembly

Use this playbook when authoring high-stakes technical proposals, architecture reviews, or career portfolios (HTML/PDF/MD).

### 1. Seal the Fact and Tone Ledger (Lead)
Compile `sealed-facts.md` from verified primary documents before anyone writes a sentence:
- Exact dates, metrics, sample sizes, latency/cost measurements, and verified outcomes.
- Explicit **Forbidden Claims / Anti-Patterns**:
  - Never invent benchmarks, certifications, or unverified zero-error claims.
  - Never leak raw internal codebase identifiers (`svc_billing_v1`, internal table names, raw hash digests) onto external-facing documents without plain-language explanation.
  - Avoid vague filler adjectives and repetitive buzzwords.

### 2. Structured Multi-Model Drafting and Critique
1. **Architecture and Narrative Blueprint**:
   - Follow a clear engineering case-study rhythm: **Problem Context -> System Architecture and Guardrails -> Key Design Decisions (`Problem -> Options -> Decision and Why -> Quantified Result`) -> Walkthrough with Real Evidence**.
2. **Cross-Model Adversarial Critique Loop**:
   - **Critic 1 (`--backend auto --family anthropic --mode read-only`)**: Editorial clarity and reader-perspective review (flags awkward phrasing, jargon leakage, weak transitions, redundancy).
   - **Critic 2 (`--backend auto --family openai --mode read-only`)**: Strict fact-ledger and consistency audit against `sealed-facts.md` (verifies every number, date, URL, test count, and cross-document consistency).

### 3. Print Rendering and Full-Page Visual Inspection (Lead)
1. Render HTML to PDF via headless Chrome (`--headless --print-to-pdf --no-pdf-header-footer`) and convert every page to PNG (`pdftoppm -png -r 180`).
2. Inspect every rendered page image to verify zero orphan headings, zero trailing overflow lines, clean line wrapping (`word-break: keep-all` for Korean text), and crisp margins.
