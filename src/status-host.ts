import type { ILabShell, JupyterFrontEnd } from '@jupyterlab/application';
import type { IStatusBar } from '@jupyterlab/statusbar';
import { Signal } from '@lumino/signaling';
import { Panel } from '@lumino/widgets';

import { AgentWorkspaceContent } from './agent/workspace';
import { PLUGIN_ID } from './theme';

/**
 * Host the active Agent workspace's dense status bar in JupyterLab's global
 * status bar, so a tab does not repeat the same bar at its own bottom.
 *
 * Only the active workspace is reparented; switching tabs (or closing one)
 * detaches it again, and the status item hides itself when no Agent workspace
 * is active.
 */
export function installGlobalStatusBar(
  app: JupyterFrontEnd,
  statusBar: IStatusBar
): void {
  const host = new Panel();
  host.addClass('jp-AgentWorkspace-globalStatus');
  // The sender must be a real object: Lumino's Signal keeps a WeakMap keyed by
  // it, so a null sender makes `connect` throw from `registerStatusItem`.
  const activeChanged = new Signal<Panel, void>(host);
  const shell = app.shell as ILabShell;
  const monitored = new WeakSet<AgentWorkspaceContent>();
  let owner: AgentWorkspaceContent | null = null;

  const detach = (workspace: AgentWorkspaceContent): void => {
    const widget = workspace.statusBar;
    if (widget.isDisposed) return;
    widget.setHosted(false);
    if (widget.parent !== null) {
      widget.parent = null;
    }
  };
  const sync = (): void => {
    const current = shell.currentWidget;
    // The shell's current widget is the document tab, not the workspace
    // itself; inspect the tab's content as well as plain content widgets.
    const candidate = current as { content?: unknown } | null;
    const content =
      candidate?.content instanceof AgentWorkspaceContent
        ? candidate.content
        : current instanceof AgentWorkspaceContent
          ? current
          : null;
    const next = content;
    if (next === owner) return;
    if (owner !== null) detach(owner);
    owner = next;
    if (next !== null) {
      // The workspace owns the bar until it is hosted here; detaching it from
      // the tab is what removes the duplicate bottom bar.
      if (next.statusBar.parent !== null) next.statusBar.parent = null;
      host.addWidget(next.statusBar);
      next.statusBar.setHosted(true);
      if (!monitored.has(next)) {
        monitored.add(next);
        next.disposed.connect(() => {
          if (owner !== next) return;
          detach(next);
          owner = null;
          activeChanged.emit();
        });
      }
    }
    activeChanged.emit();
  };

  shell.currentChanged?.connect(sync);
  sync();
  statusBar.registerStatusItem(`${PLUGIN_ID}:status`, {
    item: host,
    // Center the whole Agent group in JupyterLab's status bar. A non-zero
    // priority keeps it visible when the window is narrow (JupyterLab hides
    // priority-0 middle items there).
    align: 'middle',
    rank: 100,
    priority: 1,
    isActive: () => owner !== null,
    activeStateChanged: activeChanged
  });
}
