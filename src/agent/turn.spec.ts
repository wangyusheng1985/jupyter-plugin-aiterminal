import type { ChatBlock } from './protocol';
import {
  applyTurnEvent,
  createTurn,
  hydrateTurn,
  isTraceExpanded,
  preserveTurnPresentation,
  revealFailedActivity,
  restoreTurn,
  setTurnStatus,
  toggleActivity,
  toggleTrace,
  toPersistedTurn
} from './turn';

describe('ChatTurn', () => {
  it('uses the runtime result as the outcome without duplicating the final text', () => {
    let turn = createTurn('run-1');
    const blocks: ChatBlock[] = [
      { kind: 'text', id: 'text-m1', messageId: 'm1', text: 'working' },
      { kind: 'text', id: 'text-m2', messageId: 'm2', text: 'Finished.' }
    ];
    turn = applyTurnEvent(turn, blocks, {
      type: 'result',
      turnId: 'run-1',
      text: 'Finished.',
      durationMs: 1200,
      numTurns: 3
    });
    expect(turn.outcome).toBe('Finished.');
    expect(turn.timeline.map(activity => activity.id)).toEqual([
      'activity-text-m1'
    ]);
    expect(turn.metrics).toMatchObject({ durationMs: 1200, numTurns: 3 });
  });

  it('promotes the last assistant text when no runtime result exists', () => {
    const blocks: ChatBlock[] = [
      { kind: 'text', id: 'text-m1', text: 'answer' }
    ];
    let turn = createTurn('run-1');
    turn = applyTurnEvent(turn, blocks, {
      type: 'tool_end',
      turnId: 'run-1',
      id: 't1',
      name: 'Bash',
      output: ''
    });
    turn = setTurnStatus(turn, 'done', blocks);
    expect(turn).toMatchObject({
      outcome: 'answer',
      outcomeKind: 'assistant',
      timeline: []
    });
  });

  it('settles stale running activities when the turn is terminal', () => {
    const blocks: ChatBlock[] = [
      { kind: 'thinking', id: 'th', status: 'started', text: 'reasoning' },
      {
        kind: 'tool',
        id: 't1',
        name: 'Bash',
        input: { command: 'pwd' },
        output: '/root\n',
        status: 'running'
      },
      {
        kind: 'install',
        id: 'i1',
        command: 'pip install x',
        status: 'started',
        detail: ''
      }
    ];
    const turn = setTurnStatus(createTurn('run-1'), 'done', blocks);
    expect(turn.timeline.map(activity => activity.status)).toEqual([
      'finished',
      'done',
      'ok'
    ]);
  });

  it('settles a thinking activity once another activity follows it', () => {
    const blocks: ChatBlock[] = [
      { kind: 'thinking', id: 'th', status: 'started', text: 'reasoning' },
      {
        kind: 'tool',
        id: 't1',
        name: 'Bash',
        input: { command: 'pwd' },
        output: '/root\n',
        status: 'running'
      },
      { kind: 'text', id: 'text-1', text: 'answer' }
    ];
    const turn = setTurnStatus(createTurn('run-1'), 'running', blocks);
    expect(turn.timeline.map(activity => activity.status)).toEqual([
      'finished',
      'done',
      'done'
    ]);
  });

  it('uses the final tool preview when no assistant text exists', () => {
    const blocks: ChatBlock[] = [
      {
        kind: 'tool',
        id: 't1',
        name: 'Bash',
        input: { command: 'pwd' },
        output: '/root\n',
        status: 'done'
      }
    ];
    const turn = setTurnStatus(createTurn('run-1'), 'done', blocks);
    expect(turn.outcome).toBe('/root\n');
    expect(turn.outcomeKind).toBe('tool');
  });

  it('derives diagnostics and merges repeated file changes', () => {
    const blocks: ChatBlock[] = [
      {
        kind: 'tool',
        id: 'e1',
        name: 'Edit',
        input: { file_path: '/tmp/a.ts' },
        output: '--- a\n+++ a\n-old\n+new\n',
        status: 'done'
      },
      {
        kind: 'tool',
        id: 'e2',
        name: 'Edit',
        input: { file_path: '/tmp/a.ts' },
        output: '--- a\n+++ a\n-old2\n+new2\n+new3\n',
        status: 'error'
      }
    ];
    const turn = setTurnStatus(createTurn('run-1'), 'done', blocks);
    expect(turn.changes).toEqual([
      {
        path: '/tmp/a.ts',
        additions: 3,
        deletions: 2,
        sourceIds: ['activity-e1', 'activity-e2']
      }
    ]);
    expect(turn.diagnostics).toHaveLength(1);
    expect(turn.diagnostics[0].tone).toBe('error');
  });

  it('defaults the record collapsed and tracks explicit disclosure state', () => {
    const running = createTurn('run-1');
    expect(isTraceExpanded(running)).toBe(false);
    expect(isTraceExpanded(setTurnStatus(running, 'done', []))).toBe(false);

    let turn = toggleTrace(running);
    expect(turn.presentation.trace).toBe('expanded');
    expect(isTraceExpanded(turn)).toBe(true);
    turn = toggleActivity(turn, 'activity-1');
    expect(turn.presentation.expandedActivityIds).toEqual(['activity-1']);
  });

  it('reveals a failed activity and its record atomically', () => {
    const turn = revealFailedActivity(
      setTurnStatus(createTurn('run-1'), 'done', []),
      'activity-tool-1'
    );

    expect(turn.presentation.trace).toBe('expanded');
    expect(turn.presentation.expandedActivityIds).toEqual(['activity-tool-1']);
    expect(toPersistedTurn(turn).presentation).toEqual(turn.presentation);
  });

  it('round-trips persisted overlay state', () => {
    const turn = toggleTrace(createTurn('run-1'));
    const restored = restoreTurn(toPersistedTurn(turn));
    expect(restored).not.toBeNull();
    expect(restored).toMatchObject({
      id: 'run-1',
      status: 'running',
      presentation: { trace: 'expanded' }
    });
  });

  it('hydrates a persisted turn without minting a new timestamp or revision', () => {
    const persisted = {
      id: 'run-1',
      status: 'done' as const,
      resultText: 'done',
      resultIsError: false,
      metrics: {},
      presentation: {
        trace: 'collapsed' as const,
        expandedActivityIds: [],
        fullEvidenceActivityIds: []
      },
      updatedAt: '2026-01-02T03:04:05.000Z'
    };
    const restored = restoreTurn(persisted);
    expect(restored).not.toBeNull();
    const hydrated = hydrateTurn(restored!, []);
    expect(hydrated.updatedAt).toBe(persisted.updatedAt);
    expect(hydrated.revision).toBe(restored!.revision);
    expect(toPersistedTurn(hydrated)).toEqual(persisted);
  });

  it('keeps an absent legacy timestamp absent through a clean round-trip', () => {
    const restored = restoreTurn({
      id: 'legacy-1',
      status: 'done',
      resultText: 'old result',
      resultIsError: false,
      metrics: {},
      presentation: {
        trace: 'collapsed',
        expandedActivityIds: [],
        fullEvidenceActivityIds: []
      }
    });
    expect(restored?.updatedAt).toBe('');
    expect(toPersistedTurn(hydrateTurn(restored!, []))).not.toHaveProperty(
      'updatedAt'
    );
  });

  it('restores legacy auto and outcome disclosure as a collapsed record', () => {
    const restored = restoreTurn({
      id: 'legacy-1',
      status: 'done',
      resultText: 'old result',
      resultIsError: false,
      metrics: {},
      presentation: {
        trace: 'auto',
        expandedActivityIds: [],
        fullEvidenceActivityIds: [],
        outcomeExpanded: true
      } as never
    });
    expect(restored?.presentation).toEqual({
      trace: 'collapsed',
      expandedActivityIds: [],
      fullEvidenceActivityIds: []
    });
    expect(isTraceExpanded(restored!)).toBe(false);
  });

  it('ignores events for another turn', () => {
    const turn = createTurn('run-1');
    expect(
      applyTurnEvent(turn, [], {
        type: 'text',
        turnId: 'run-2',
        text: 'wrong'
      })
    ).toBe(turn);
  });

  it('preserves a user expanded presentation only for the same turn', () => {
    const previous = toggleTrace(createTurn('run-1'));
    expect(previous.presentation.trace).toBe('expanded');

    const incoming = createTurn('run-1');
    expect(preserveTurnPresentation(incoming, previous).presentation).toEqual(
      previous.presentation
    );

    const nextRun = createTurn('run-2');
    expect(preserveTurnPresentation(nextRun, previous)).toBe(nextRun);
  });

  it('inherits a user presentation from a legacy turn into the incoming turn', () => {
    const previous = toggleTrace(createTurn('legacy-cell-1'));
    const incoming = createTurn('run-9');
    expect(
      preserveTurnPresentation(incoming, previous).presentation.trace
    ).toBe('expanded');
  });

  it('leaves an untouched default presentation alone', () => {
    const incoming = createTurn('run-1');
    const previous = createTurn('run-1');
    expect(preserveTurnPresentation(incoming, previous)).toBe(incoming);
  });
});
