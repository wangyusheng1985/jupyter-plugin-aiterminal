jest.mock('@jupyterlab/apputils', () => ({
  Notification: { emit: jest.fn() }
}));

jest.mock('@jupyterlab/cells', () => ({
  OutputPlaceholder: class {
    node = document.createElement('div');
    isAttached = false;
    text = '';
    dispose(): void {
      return;
    }
  }
}));

jest.mock('@jupyterlab/rendermime', () => ({
  renderMarkdown: jest.fn()
}));

import { Signal } from '@lumino/signaling';
import { Panel, Widget } from '@lumino/widgets';

import { AgentWorkspaceContent } from './agent/workspace';
import { installGlobalStatusBar } from './status-host';

class FakeShell extends Widget {
  currentWidget: Widget | null = null;
  currentChanged = new Signal<FakeShell, void>(this);
}

interface Installed {
  item: Panel;
  isActive: () => boolean;
  activeStateChanged: Signal<Panel, void>;
}

function install(): { shell: FakeShell; options: Installed } {
  const shell = new FakeShell();
  const register = jest.fn();
  installGlobalStatusBar(
    { shell } as never,
    { registerStatusItem: register } as never
  );
  const [id, options] = register.mock.calls[0] as unknown as [
    string,
    Installed
  ];
  expect(id).toContain('jupyter-aiterminal');
  expect((options as unknown as { align?: string }).align).toBe('middle');
  return { shell, options };
}

describe('installGlobalStatusBar', () => {
  it('hosts the active workspace status bar and hides itself otherwise', () => {
    const { shell, options } = install();
    expect(options.isActive()).toBe(false);

    const content = new AgentWorkspaceContent(null);
    // The shell exposes the document tab; its content is the workspace.
    shell.currentWidget = { content } as unknown as Widget;
    shell.currentChanged.emit();
    expect(options.isActive()).toBe(true);
    expect(content.statusBar.parent).toBe(options.item);
    expect(content.node.contains(content.statusBar.node)).toBe(false);

    const other = new AgentWorkspaceContent(null);
    shell.currentWidget = { content: other } as unknown as Widget;
    shell.currentChanged.emit();
    expect(content.statusBar.parent).toBeNull();
    expect(other.statusBar.parent).toBe(options.item);
    expect(options.isActive()).toBe(true);

    shell.currentWidget = new Widget();
    shell.currentChanged.emit();
    expect(other.statusBar.parent).toBeNull();
    expect(options.isActive()).toBe(false);

    content.dispose();
    other.dispose();
  });

  it('drops a disposed workspace from the host', () => {
    const { shell, options } = install();
    const content = new AgentWorkspaceContent(null);
    shell.currentWidget = { content } as unknown as Widget;
    shell.currentChanged.emit();
    expect(options.isActive()).toBe(true);

    content.dispose();
    expect(options.isActive()).toBe(false);
    expect(options.item.widgets).toHaveLength(0);
  });
});
