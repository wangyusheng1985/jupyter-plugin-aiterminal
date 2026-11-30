import {
  ToolbarButton,
  addAboveIcon,
  addIcon,
  collapseAllIcon,
  expandAllIcon,
  runIcon,
  stopIcon
} from '@jupyterlab/ui-components';
import { Widget } from '@lumino/widgets';

import type { WorkspaceUiState } from './workspace-interaction';

export interface AgentToolbarHost {
  insertAbove(): void;
  insertBelow(): void;
  runAndAdvance(): void;
  interrupt(): void;
  collapseAllOutputs(): void;
  expandAllOutputs(): void;
  readonly uiState: WorkspaceUiState;
  subscribeUiState(listener: (state: WorkspaceUiState) => void): () => void;
}

export interface ToolbarHost {
  addClass(name: string): void;
  addItem(name: string, widget: Widget): boolean;
}

export function installAgentToolbar(
  toolbar: ToolbarHost,
  host: AgentToolbarHost
): () => void {
  toolbar.addClass('jp-NotebookPanel-toolbar');
  toolbar.addClass('jp-AgentWorkspace-toolbar');
  toolbar.addItem(
    'insert-above',
    new ToolbarButton({
      icon: addAboveIcon,
      tooltip: 'Insert a cell above',
      noFocusOnClick: true,
      onClick: () => host.insertAbove()
    })
  );
  toolbar.addItem(
    'insert',
    new ToolbarButton({
      icon: addIcon,
      tooltip: 'Insert a cell below',
      noFocusOnClick: true,
      onClick: () => host.insertBelow()
    })
  );
  const separator = new Widget();
  separator.addClass('jp-AgentWorkspace-toolbarSeparator');
  separator.node.setAttribute('role', 'separator');
  toolbar.addItem('execution-separator', separator);
  const run = new ToolbarButton({
    icon: runIcon,
    tooltip: 'Run the selected cell and advance',
    noFocusOnClick: true,
    onClick: () => host.runAndAdvance()
  });
  toolbar.addItem('run', run);
  const interrupt = new ToolbarButton({
    icon: stopIcon,
    tooltip: 'Interrupt the running cell',
    noFocusOnClick: true,
    onClick: () => host.interrupt()
  });
  toolbar.addItem('interrupt', interrupt);
  const outputSeparator = new Widget();
  outputSeparator.addClass('jp-AgentWorkspace-toolbarSeparator');
  outputSeparator.node.setAttribute('role', 'separator');
  toolbar.addItem('output-separator', outputSeparator);
  toolbar.addItem(
    'collapse-all-outputs',
    new ToolbarButton({
      icon: collapseAllIcon,
      tooltip: 'Collapse all cell outputs',
      noFocusOnClick: true,
      onClick: () => host.collapseAllOutputs()
    })
  );
  toolbar.addItem(
    'expand-all-outputs',
    new ToolbarButton({
      icon: expandAllIcon,
      tooltip: 'Expand all cell outputs',
      noFocusOnClick: true,
      onClick: () => host.expandAllOutputs()
    })
  );
  return host.subscribeUiState(state => {
    interrupt.enabled = state.interruptAvailable;
  });
}
