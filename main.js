// Compute Dashboard: a thin Obsidian shell around the files written by a compute registry tool.
// Data stays in plain JSON and Markdown files (status.json, status.md, dashboard.json) so that agents read the same
// files the dashboard shows. The plugin only displays them and starts the refresh command.
const { Plugin, ItemView, PluginSettingTab, Setting, Notice } = require('obsidian');

const VIEW = 'compute-dashboard';
const DEFAULTS = {
  side: 'right',            // right | left | tab
  ribbon: true,
  statusBar: true,
  page: 'Compute/Compute.html',
  dataFile: 'Compute/data/dashboard.json',
  statusFile: 'Compute/data/status.json',
  tool: 'Compute/compute.py',
  python: 'python',
  barMinutes: 1,
  narrowWidth: 300,         // sidebar width in px for the narrow preset
  widePercent: 33,          // sidebar width as % of the window for the wide preset
};
// Obsidian variables passed on to the page so it follows the active theme.
const THEME_VARS = ['--background-primary', '--background-secondary', '--background-modifier-border', '--background-modifier-border-hover',
  '--text-normal', '--text-muted', '--text-faint', '--interactive-accent', '--radius-m', '--font-interface'];

class ComputeView extends ItemView {
  constructor(leaf, plugin) { super(leaf); this.plugin = plugin; }
  getViewType() { return VIEW; }
  getDisplayText() { return 'Compute'; }
  getIcon() { return 'cpu'; }

  async onOpen() {
    this.contentEl.addClass('compute-dashboard-view');
    // One top line: the sync button and the last refresh time sit in the view header (the page hides its own toolbar here).
    this.addAction('columns', 'Sidebar width: narrow or wide', () => this.plugin.toggleWidth(this));
    this.refreshBtn = this.addAction('refresh-cw', 'Refresh status', () => this.plugin.refresh());
    const host = this.containerEl.querySelector('.view-header-title-container');
    if (host) this.metaEl = host.createEl('span', { cls: 'compute-meta' });
    this.refreshBtn.toggleClass('is-refreshing', !!this.plugin.refreshing);
    this.updateMeta();
    this.frame = this.contentEl.createEl('iframe', { cls: 'compute-dashboard-frame' });
    this.frame.addEventListener('load', () => this.syncTheme());
    await this.load();
  }

  // Load the page once. Later updates go through update(), which redraws in place (no reload, scroll kept).
  async load() {
    const { adapter } = this.app.vault, s = this.plugin.settings;
    if (!(await adapter.exists(s.page))) {
      this.frame.srcdoc = '<body style="font-family:sans-serif;padding:20px">' + s.page + ' is missing. Run <code>' + s.tool + ' status</code>.</body>';
      return;
    }
    // srcdoc keeps the page same-origin, so its code can use window.parent.app (open notes, permission file).
    this.frame.srcdoc = await adapter.read(s.page);
  }

  async updateMeta() {
    if (!this.metaEl) return;
    try {
      const st = JSON.parse(await this.app.vault.adapter.read(this.plugin.settings.statusFile));
      this.metaEl.setText('Last refresh ' + st.updated);
    } catch (e) { this.metaEl.setText('No status'); }
  }

  async update() {
    this.updateMeta();
    const win = this.frame && this.frame.contentWindow;
    if (!win || typeof win.setData !== 'function') return;
    try { win.setData(JSON.parse(await this.app.vault.adapter.read(this.plugin.settings.dataFile))); } catch (e) { /* keep the old view */ }
  }

  syncTheme() {
    const doc = this.frame && this.frame.contentDocument;
    if (!doc) return;
    const cs = getComputedStyle(document.body), root = doc.documentElement;
    for (const v of THEME_VARS) { const val = cs.getPropertyValue(v).trim(); if (val) root.style.setProperty(v, val); }
    root.dataset.theme = document.body.classList.contains('theme-dark') ? 'dark' : 'light';
  }
}

module.exports = class ComputePlugin extends Plugin {
  async onload() {
    this.settings = Object.assign({}, DEFAULTS, await this.loadData());
    this.registerView(VIEW, leaf => new ComputeView(leaf, this));
    this.addCommand({ id: 'open', name: 'Open dashboard', callback: () => this.open() });
    this.addCommand({ id: 'narrow', name: 'Sidebar width: narrow', callback: () => this.setWidth('narrow') });
    this.addCommand({ id: 'wide', name: 'Sidebar width: wide', callback: () => this.setWidth('wide') });
    this.addCommand({ id: 'refresh', name: 'Refresh status now', callback: () => this.refresh() });
    this.applyChrome();
    this.addSettingTab(new ComputeSettings(this.app, this));

    // Redraw in place when the tool writes new data; follow theme changes.
    let timer = null;
    this.registerEvent(this.app.vault.on('modify', f => {
      const s = this.settings;
      if (f.path !== s.dataFile && f.path !== s.statusFile) return;
      clearTimeout(timer);
      timer = setTimeout(() => { this.views().forEach(v => v.update()); this.updateBar(); }, 800);
    }));
    this.registerEvent(this.app.workspace.on('css-change', () => this.views().forEach(v => v.syncTheme())));
    this.registerInterval(window.setInterval(() => this.updateBar(), Math.max(1, this.settings.barMinutes) * 60000));
  }

  onunload() { this.app.workspace.detachLeavesOfType(VIEW); }

  views() { return this.app.workspace.getLeavesOfType(VIEW).map(l => l.view).filter(v => v instanceof ComputeView); }

  // Ribbon icon and status bar item follow the settings immediately.
  applyChrome() {
    if (this.ribbonEl) { this.ribbonEl.remove(); this.ribbonEl = null; }
    if (this.settings.ribbon) this.ribbonEl = this.addRibbonIcon('cpu', 'Compute dashboard', () => this.open());
    if (this.bar) { this.bar.remove(); this.bar = null; }
    if (this.settings.statusBar) {
      this.bar = this.addStatusBarItem();
      this.bar.addClass('compute-status-item');
      this.bar.addEventListener('click', () => this.open());
      this.updateBar();
    }
  }

  async open() {
    const ws = this.app.workspace;
    let leaf = ws.getLeavesOfType(VIEW)[0];
    if (!leaf) {
      const side = this.settings.side;
      leaf = side === 'left' ? ws.getLeftLeaf(false) : side === 'right' ? ws.getRightLeaf(false) : ws.getLeaf('tab');
      await leaf.setViewState({ type: VIEW, active: true });
    }
    ws.revealLeaf(leaf);
  }

  // Snap the sidebar that holds the dashboard to a preset width. Uses Obsidian's internal split size, which can change between versions.
  setWidth(mode, view) {
    const ws = this.app.workspace, leaf = (view && view.leaf) || ws.getLeavesOfType(VIEW)[0];
    const root = leaf && leaf.getRoot();
    if (!root || (root !== ws.rightSplit && root !== ws.leftSplit)) { new Notice('Compute: the width presets work for a dashboard in a sidebar'); return; }
    const s = this.settings, px = mode === 'wide' ? Math.round(window.innerWidth * s.widePercent / 100) : s.narrowWidth;
    root.size = px;
    if (root.containerEl) root.containerEl.style.width = px + 'px';
    ws.trigger('resize');
    ws.requestSaveLayout();
  }

  toggleWidth(view) {
    const root = view.leaf.getRoot(), now = root && root.containerEl ? root.containerEl.getBoundingClientRect().width : 0;
    const s = this.settings, mid = (s.narrowWidth + window.innerWidth * s.widePercent / 100) / 2;
    this.setWidth(now > mid ? 'narrow' : 'wide', view);
  }

  refresh() {
    if (this.refreshing) return;
    const s = this.settings, base = this.app.vault.adapter.getBasePath();
    const { execFile } = require('child_process');
    this.refreshing = true;
    this.views().forEach(v => v.refreshBtn && v.refreshBtn.addClass('is-refreshing'));
    const note = new Notice('Compute: refreshing status', 0);
    execFile(s.python, [base + '/' + s.tool, 'status', '--quiet'], { windowsHide: true, timeout: 120000 }, err => {
      this.refreshing = false; note.hide();
      this.views().forEach(v => v.refreshBtn && v.refreshBtn.removeClass('is-refreshing'));
      new Notice(err ? 'Compute: refresh failed (' + (err.code || err.message) + ')' : 'Compute: status updated');
    });
  }

  async updateBar() {
    if (!this.bar) return;
    try {
      const st = JSON.parse(await this.app.vault.adapter.read(this.settings.statusFile));
      const age = (Date.now() - new Date(st.updated.replace(' ', 'T')).getTime()) / 60000;
      const parts = st.machines.map(m => {
        if (!m.reachable) return m.id + ' offline';
        if (m.kind === 'slurm') return m.id + ' ' + (m.summary || []).reduce((a, x) => a + (x.free || 0), 0) + ' free';
        const u = Math.max(0, ...(m.gpus || []).map(g => g.util || 0));
        return m.id + ' ' + (u >= 10 ? u + '%' : 'idle');
      });
      this.bar.setText('Compute: ' + parts.join(' · ') + (age > 30 ? ' (stale)' : ''));
      this.bar.setAttr('aria-label', 'Updated ' + st.updated + '. Click to open the dashboard.');
    } catch (e) { this.bar.setText('Compute: no status'); }
  }
};

class ComputeSettings extends PluginSettingTab {
  constructor(app, plugin) { super(app, plugin); this.plugin = plugin; }
  display() {
    const c = this.containerEl, p = this.plugin; c.empty();
    const save = async () => { await p.saveData(p.settings); p.applyChrome(); };
    const text = (name, desc, key) => new Setting(c).setName(name).setDesc(desc).addText(t => t.setValue(p.settings[key]).onChange(async v => { p.settings[key] = v.trim() || DEFAULTS[key]; await save(); }));

    new Setting(c).setName('Appearance').setHeading();
    new Setting(c).setName('Open in').setDesc('Where the dashboard opens.').addDropdown(d => d
      .addOptions({ right: 'Right sidebar', left: 'Left sidebar', tab: 'Main area' }).setValue(p.settings.side)
      .onChange(async v => { p.settings.side = v; await save(); }));
    new Setting(c).setName('Left icon bar button').addToggle(t => t.setValue(p.settings.ribbon).onChange(async v => { p.settings.ribbon = v; await save(); }));
    new Setting(c).setName('Status bar summary').setDesc('One line with GPU state; click it to open the dashboard.').addToggle(t => t.setValue(p.settings.statusBar).onChange(async v => { p.settings.statusBar = v; await save(); }));

    new Setting(c).setName('Sidebar width presets').setHeading();
    const num = (name, desc, key) => new Setting(c).setName(name).setDesc(desc).addText(t => t.setValue(String(p.settings[key])).onChange(async v => { const n = parseInt(v, 10); if (n > 0) { p.settings[key] = n; await save(); } }));
    num('Narrow width (px)', 'Width of the narrow preset.', 'narrowWidth');
    num('Wide width (% of window)', 'Width of the wide preset.', 'widePercent');

    new Setting(c).setName('Files and tool').setHeading();
    text('Dashboard page', 'Vault path of the generated HTML page.', 'page');
    text('Dashboard data', 'Vault path of the data file the page redraws from.', 'dataFile');
    text('Status file', 'Vault path of status.json (status bar).', 'statusFile');
    text('Refresh tool', 'Vault path of the script that writes these files (run as: python script status --quiet).', 'tool');
    text('Python command', 'Interpreter used to run the tool.', 'python');
  }
}
