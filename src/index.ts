import {
  ILayoutRestorer,
  type ILabShell,
  type JupyterFrontEnd,
  type JupyterFrontEndPlugin
} from '@jupyterlab/application';
import { WidgetTracker } from '@jupyterlab/apputils';
import { IDocumentManager } from '@jupyterlab/docmanager';
import type { DocumentWidget } from '@jupyterlab/docregistry';
import { IDefaultFileBrowser } from '@jupyterlab/filebrowser';
import { ILauncher } from '@jupyterlab/launcher';
import { IRenderMimeRegistry } from '@jupyterlab/rendermime';
import { ISettingRegistry } from '@jupyterlab/settingregistry';
import { IStatusBar } from '@jupyterlab/statusbar';
import { ITranslator } from '@jupyterlab/translation';
import { terminalIcon } from '@jupyterlab/ui-components';

import {
  AGENT_FACTORY,
  AGENT_FILE_EXT,
  AGENT_MODEL_NAME,
  AgentWorkspaceModelFactory,
  AgentWorkspaceWidgetFactory,
  agentFileType
} from './agent/factory';
import type { AgentWorkspaceContent } from './agent/workspace';

// eslint-disable-next-line jupyter/prefer-lazy-imports -- one small module, used only on activation
import { installGlobalStatusBar } from './status-host';
import {
  AGENT_COMMAND_ID,
  AGENT_FILE_BROWSER_COMMAND_ID,
  AGENT_RESTORE_COMMAND_ID,
  PLUGIN_ID,
  TRACKER_NAMESPACE,
  TRANSLATION_DOMAIN
} from './theme';

export {
  AGENT_COMMAND_ID,
  AGENT_FILE_BROWSER_COMMAND_ID,
  AGENT_RESTORE_COMMAND_ID,
  AGENT_PANEL_CLASS,
  PLUGIN_ID,
  ShutdownCoordinator
} from './theme';
export { AGENT_FACTORY, AGENT_FILE_EXT } from './agent/factory';
export { mapWorkspaceKey } from './agent/keys';
export { formatToolInput } from './agent/tool';
export { resolveSelectedText } from './agent/selectioncopy';
export { applyServerEvent } from './agent/protocol';
export {
  parseWorkspaceSnapshot,
  restoreNotebook,
  serializeNotebook
} from './agent/document';
export {
  CommandNotebook,
  WorkspaceNotebook,
  createCommandCell,
  createWorkspaceCell
} from './agent/notebook';

type AgentDocument = DocumentWidget<AgentWorkspaceContent>;

const CLOSED_WORKSPACE_KEY_PREFIX = `${TRACKER_NAMESPACE}:closed:`;
export const FILE_BROWSER_CONTENT_SELECTOR = '.jp-DirListing-content';
const FILE_BROWSER_CONTEXT_MENU_RANK = 20;

export function resolveFileBrowserCreationPath(
  fileBrowser: IDefaultFileBrowser,
  event: MouseEvent
): string {
  const clicked = fileBrowser.modelForClick(event);
  return clicked?.type === 'directory' ? clicked.path : fileBrowser.model.path;
}

function closedWorkspaceKey(path: string): string {
  return `${CLOSED_WORKSPACE_KEY_PREFIX}${encodeURIComponent(path)}`;
}

function markWorkspaceClosed(path: string): void {
  try {
    window.sessionStorage.setItem(closedWorkspaceKey(path), '1');
  } catch {
    // Session storage can be unavailable in privacy-restricted browsers.
  }
}

function clearWorkspaceClosed(path: string): void {
  try {
    window.sessionStorage.removeItem(closedWorkspaceKey(path));
  } catch {
    // Session storage can be unavailable in privacy-restricted browsers.
  }
}

function consumeWorkspaceClosed(path: string): boolean {
  try {
    const key = closedWorkspaceKey(path);
    const closed = window.sessionStorage.getItem(key) !== null;
    if (closed) {
      window.sessionStorage.removeItem(key);
    }
    return closed;
  } catch {
    return false;
  }
}

export function activate(
  app: JupyterFrontEnd,
  launcher: ILauncher,
  translator: ITranslator,
  rendermime: IRenderMimeRegistry,
  docManager: IDocumentManager,
  restorer: ILayoutRestorer | null = null,
  fileBrowser: IDefaultFileBrowser | null = null,
  settingRegistry: ISettingRegistry | null = null,
  statusBar: IStatusBar | null = null
): void {
  const trans = translator.load(TRANSLATION_DOMAIN);
  const tracker = new WidgetTracker<AgentDocument>({
    namespace: TRACKER_NAMESPACE
  });
  docManager.registry.addFileType(agentFileType(), [AGENT_FACTORY]);
  docManager.registry.addModelFactory(
    new AgentWorkspaceModelFactory() as never
  );
  const factory = new AgentWorkspaceWidgetFactory(
    rendermime,
    {
      name: AGENT_FACTORY,
      label: trans.__('Agent Workspace'),
      modelName: AGENT_MODEL_NAME,
      fileTypes: ['agent-workspace'],
      defaultFor: ['agent-workspace'],
      translator
    },
    id => app.shell.activateById(id)
  );
  docManager.registry.addWidgetFactory(factory as never);
  factory.widgetCreated.connect((_sender, widget) => {
    clearWorkspaceClosed(widget.context.path);
    void tracker.add(widget);
    widget.context.pathChanged.connect(() => {
      void tracker.save(widget);
    });
    widget.disposed.connect(() => {
      markWorkspaceClosed(widget.context.path);
    });
  });
  if (settingRegistry) {
    // JupyterLab front-end plugins have no deactivate hook and the
    // registry-owned settings instance is shared, so this stays a single
    // plugin-lifetime subscription: on save, push the current configuration
    // to every live widget without connecting, resetting, or rebuilding it.
    void settingRegistry
      .load(PLUGIN_ID)
      .then(settings => {
        settings.changed.connect(() => {
          tracker.forEach(widget => {
            if (widget.isDisposed) {
              return;
            }
            widget.content.session.requestConfiguration();
          });
        });
      })
      .catch(() => undefined);
  }
  app.commands.addCommand(AGENT_RESTORE_COMMAND_ID, {
    describedBy: {
      args: {
        type: 'object',
        properties: {
          path: { type: 'string' },
          factory: { type: 'string' }
        },
        required: ['path']
      }
    },
    execute: async args => {
      const path = args['path'] as string;
      if (consumeWorkspaceClosed(path)) {
        throw new Error(`AI Terminal workspace was closed: ${path}`);
      }
      return openAgentWorkspace(docManager, path);
    }
  });
  if (restorer) {
    void restorer.restore(tracker as never, {
      command: AGENT_RESTORE_COMMAND_ID,
      args: (widget: AgentDocument) => ({
        path: widget.context.path,
        factory: AGENT_FACTORY
      }),
      name: (widget: AgentDocument) => widget.context.path,
      when: app.serviceManager.ready
    });
  }

  app.commands.addCommand(AGENT_COMMAND_ID, {
    label: trans.__('AI Terminal'),
    caption: trans.__('Open an AI Terminal workspace'),
    icon: terminalIcon,
    describedBy: {
      args: {
        type: 'object',
        properties: {
          path: { type: 'string' }
        }
      }
    },
    execute: async args => {
      const path = args['path'] as string | undefined;
      return openAndActivateAgentWorkspace(
        app,
        docManager,
        path,
        fileBrowser?.model.path
      );
    }
  });
  launcher.add({ command: AGENT_COMMAND_ID, category: 'Other', rank: 20 });

  if (fileBrowser) {
    let contextDirectory: string | undefined;
    fileBrowser.node.addEventListener('contextmenu', event => {
      const target = event.target;
      if (
        !(target instanceof Element) ||
        !target.closest(FILE_BROWSER_CONTENT_SELECTOR)
      ) {
        contextDirectory = undefined;
        return;
      }
      contextDirectory = resolveFileBrowserCreationPath(fileBrowser, event);
    });

    app.commands.addCommand(AGENT_FILE_BROWSER_COMMAND_ID, {
      label: trans.__('AI Terminal'),
      caption: trans.__('Create an AI Terminal workspace in this folder'),
      icon: terminalIcon,
      describedBy: {
        args: {
          type: 'object',
          properties: {}
        }
      },
      execute: async () => {
        const cwd = contextDirectory ?? fileBrowser.model.path;
        contextDirectory = undefined;
        return openAndActivateAgentWorkspace(app, docManager, undefined, cwd);
      }
    });
    app.contextMenu.addItem({
      command: AGENT_FILE_BROWSER_COMMAND_ID,
      selector: FILE_BROWSER_CONTENT_SELECTOR,
      rank: FILE_BROWSER_CONTEXT_MENU_RANK
    });
    restoreActiveWorkspaceScroll(app, docManager);
    if (statusBar) installGlobalStatusBar(app, statusBar);
  }
}

/**
 * Restore the workspace's own cell-list scroll position when its tab becomes
 * active again.
 *
 * The default file browser is deliberately left alone: switching tabs must not
 * move the user's chosen folder. JupyterLab's own ``navigateToCurrentDirectory``
 * file-browser setting remains the only opt-in for that behavior.
 */
export function restoreActiveWorkspaceScroll(
  app: JupyterFrontEnd,
  docManager?: IDocumentManager
): void {
  const shell = app.shell as ILabShell;
  if (!shell.currentPathChanged) {
    return;
  }
  const restore = (path: string): void => {
    if (!path) return;
    const widget = docManager?.findWidget(path, AGENT_FACTORY) as
      AgentDocument | undefined;
    widget?.content.restoreScrollPosition();
  };
  shell.currentPathChanged.connect((_sender, args) => {
    restore(args.newValue);
  });
  if (shell.currentPath) {
    restore(shell.currentPath);
  }
}

async function openAndActivateAgentWorkspace(
  app: JupyterFrontEnd,
  docManager: IDocumentManager,
  path?: string,
  cwd?: string
): Promise<AgentDocument | undefined> {
  const widget = await openAgentWorkspace(docManager, path, cwd);
  if (!widget) {
    return;
  }
  app.shell.activateById(widget.id);
  return widget;
}

async function openAgentWorkspace(
  docManager: IDocumentManager,
  path?: string,
  cwd?: string
): Promise<AgentDocument | undefined> {
  if (path) {
    return docManager.openOrReveal(path, AGENT_FACTORY) as
      AgentDocument | undefined;
  }
  const model = await docManager.newUntitled({
    type: 'file',
    ext: AGENT_FILE_EXT,
    ...(cwd !== undefined ? { path: cwd } : {})
  });
  return docManager.open(model.path, AGENT_FACTORY) as
    AgentDocument | undefined;
}

const plugin: JupyterFrontEndPlugin<void> = {
  id: PLUGIN_ID,
  description:
    'Adds AI Terminal (Agent Workspace) to the JupyterLab Launcher and file browser.',
  autoStart: true,
  requires: [ILauncher, ITranslator, IRenderMimeRegistry, IDocumentManager],
  optional: [
    ILayoutRestorer,
    IDefaultFileBrowser,
    ISettingRegistry,
    IStatusBar
  ],
  activate
};

export default plugin;
