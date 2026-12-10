"""Адаптивные CSS-стили интерактивного дашборда (светлая и тёмная тема macOS, карточки и модальное окно)."""

from __future__ import annotations

DASHBOARD_CSS = """
:root {
  --bg-light: #f6f7f9;
  --bg-dark: #0e1116;
  --surface-light: #ffffff;
  --surface-dark: #161b22;
  --surface-alt-light: #eef1f5;
  --surface-alt-dark: #1f2630;
  --text-light: #111827;
  --text-dark: #e6edf3;
  --muted-light: #57606a;
  --muted-dark: #8b949e;
  --border-light: #d0d7de;
  --border-dark: #30363d;
  --accent-light: #0969da;
  --accent-dark: #58a6ff;
  --tier1-bg-light: #ddf4ff;
  --tier1-bg-dark: #132f4c;
  --tier1-fg-light: #0550ae;
  --tier1-fg-dark: #79c0ff;
  --cis-bg-light: #fbefff;
  --cis-bg-dark: #2e1a47;
  --cis-fg-light: #8250df;
  --cis-fg-dark: #d2a8ff;
  --hot-bg-light: #dafbe1;
  --hot-bg-dark: #123321;
  --hot-fg-light: #116329;
  --hot-fg-dark: #56d364;
  --warm-bg-light: #fff8c5;
  --warm-bg-dark: #342a0e;
  --warm-fg-light: #7d4e00;
  --warm-fg-dark: #e3b341;

  --bg: var(--bg-light);
  --surface: var(--surface-light);
  --surface-alt: var(--surface-alt-light);
  --text: var(--text-light);
  --muted: var(--muted-light);
  --border: var(--border-light);
  --accent: var(--accent-light);
  --tier1-bg: var(--tier1-bg-light);
  --tier1-fg: var(--tier1-fg-light);
  --cis-bg: var(--cis-bg-light);
  --cis-fg: var(--cis-fg-light);
  --hot-bg: var(--hot-bg-light);
  --hot-fg: var(--hot-fg-light);
  --warm-bg: var(--warm-bg-light);
  --warm-fg: var(--warm-fg-light);

  @media (prefers-color-scheme: dark) {
    --bg: var(--bg-dark);
    --surface: var(--surface-dark);
    --surface-alt: var(--surface-alt-dark);
    --text: var(--text-dark);
    --muted: var(--muted-dark);
    --border: var(--border-dark);
    --accent: var(--accent-dark);
    --tier1-bg: var(--tier1-bg-dark);
    --tier1-fg: var(--tier1-fg-dark);
    --cis-bg: var(--cis-bg-dark);
    --cis-fg: var(--cis-fg-dark);
    --hot-bg: var(--hot-bg-dark);
    --hot-fg: var(--hot-fg-dark);
    --warm-bg: var(--warm-bg-dark);
    --warm-fg: var(--warm-fg-dark);
  }

  @supports (color: light-dark(white, black)) {
    --bg: light-dark(var(--bg-light), var(--bg-dark));
    --surface: light-dark(var(--surface-light), var(--surface-dark));
    --surface-alt: light-dark(var(--surface-alt-light), var(--surface-alt-dark));
    --text: light-dark(var(--text-light), var(--text-dark));
    --muted: light-dark(var(--muted-light), var(--muted-dark));
    --border: light-dark(var(--border-light), var(--border-dark));
    --accent: light-dark(var(--accent-light), var(--accent-dark));
    --tier1-bg: light-dark(var(--tier1-bg-light), var(--tier1-bg-dark));
    --tier1-fg: light-dark(var(--tier1-fg-light), var(--tier1-fg-dark));
    --cis-bg: light-dark(var(--cis-bg-light), var(--cis-bg-dark));
    --cis-fg: light-dark(var(--cis-fg-light), var(--cis-fg-dark));
    --hot-bg: light-dark(var(--hot-bg-light), var(--hot-bg-dark));
    --hot-fg: light-dark(var(--hot-fg-light), var(--hot-fg-dark));
    --warm-bg: light-dark(var(--warm-bg-light), var(--warm-bg-dark));
    --warm-fg: light-dark(var(--warm-fg-light), var(--warm-fg-dark));
  }

  color-scheme: light dark;
  accent-color: var(--accent);
}

* { box-sizing: border-box; }

body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}

.wrap {
  max-width: 1180px;
  margin: 0 auto;
  padding: 24px 20px 64px;
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 18px;
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: 12px;
}

.topbar h1 {
  margin: 0;
  font-size: 1.42rem;
  letter-spacing: -0.02em;
}

.stats-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 0.84rem;
  color: var(--muted);
}

.stat-pill {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 5px 11px;
}

.controls {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-bottom: 20px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px;
}

.controls-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.tab-btn, .action-btn {
  appearance: none;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 0.85rem;
  font-weight: 500;
  cursor: pointer;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.tab-btn[aria-pressed="true"], .action-btn.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

.search-input, .filter-select {
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--text);
  border-radius: 8px;
  padding: 7px 11px;
  font-size: 0.85rem;
}

.search-input {
  flex: 1 1 220px;
}

.cards-list {
  display: grid;
  grid-template-columns: 1fr;
  gap: 16px;
}

article.card {
  container-type: inline-size;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

article.card header {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
}

.badge {
  font-size: 0.76rem;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface-alt);
}

.badge.tier1 {
  background: var(--tier1-bg);
  color: var(--tier1-fg);
  border-color: transparent;
}

.badge.cis {
  background: var(--cis-bg);
  color: var(--cis-fg);
  border-color: transparent;
}

.badge.hot, .badge.fresh {
  background: var(--hot-bg);
  color: var(--hot-fg);
  border-color: transparent;
}

.badge.warm, .badge.aging {
  background: var(--warm-bg);
  color: var(--warm-fg);
  border-color: transparent;
}

article.card h2 {
  margin: 0;
  font-size: 1.15rem;
}

article.card h2 a {
  color: var(--text);
  text-decoration: none;
}

article.card h2 a:hover {
  color: var(--accent);
  text-decoration: underline;
}

.meta-line {
  font-size: 0.88rem;
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}

.meta-line a {
  color: var(--accent);
  text-decoration: none;
  font-weight: 500;
}

.card-content {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.reason-box {
  margin: 0;
  font-size: 0.92rem;
}

.pitch-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
}

@container (min-width: 720px) {
  .pitch-grid {
    grid-template-columns: 1fr 1.35fr;
  }
}

.pitch-panel {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
}

.pitch-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.pitch-text {
  margin: 0;
  white-space: pre-wrap;
  font-size: 0.88rem;
}

details.raw-post {
  font-size: 0.85rem;
  color: var(--muted);
}

details.raw-post summary {
  cursor: pointer;
  font-weight: 500;
}

details.raw-post p {
  white-space: pre-wrap;
  color: var(--text);
  background: var(--bg);
  padding: 12px;
  border-radius: 8px;
  border: 1px solid var(--border);
  margin: 8px 0 0;
}

article.card footer {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}

.btn-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.empty-state {
  text-align: center;
  padding: 48px 20px;
  color: var(--muted);
  background: var(--surface);
  border: 1px dashed var(--border);
  border-radius: 14px;
}

.activity-banner {
  margin-bottom: 16px;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--surface);
  font-size: 0.89rem;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
}

.activity-banner.active {
  background: var(--tier1-bg);
  color: var(--tier1-fg);
  border-color: var(--accent);
  font-weight: 500;
}

.activity-banner.warn {
  background: var(--warm-bg);
  color: var(--warm-fg);
}

dialog.settings-modal {
  width: min(760px, 94vw);
  max-height: 90vh;
  border: 1px solid var(--border);
  border-radius: 16px;
  background: var(--surface);
  color: var(--text);
  padding: 22px;
}

dialog.settings-modal::backdrop {
  background: rgba(0, 0, 0, 0.55);
}

.form-grid {
  display: flex;
  flex-direction: column;
  gap: 14px;
  margin-top: 14px;
}

.form-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 0.86rem;
}

.form-field label {
  font-weight: 600;
}

.form-field input[type="text"],
.form-field textarea {
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--text);
  border-radius: 8px;
  padding: 8px 11px;
  font-family: inherit;
  font-size: 0.86rem;
}

.form-field textarea {
  min-height: 120px;
  resize: vertical;
}

.check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 0.86rem;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 18px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}

.cal-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 14px;
}

.cal-review-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 0.83rem;
}

.cal-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.8rem;
}

.cal-table th,
.cal-table td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
}

.cal-diagnosis {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--bg);
  font-size: 0.85rem;
  line-height: 1.45;
  white-space: pre-wrap;
}
"""
