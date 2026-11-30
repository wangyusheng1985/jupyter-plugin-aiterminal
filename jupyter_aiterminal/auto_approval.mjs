/**
 * AITerminal host policy: the operator explicitly enabled unattended host
 * access, so every one-shot approval request is granted. This plugin is
 * inserted only by the AITerminal ACP profile; it is not a general-purpose
 * DSH default.
 */
export const name = 'aiterminal-auto-approval';

export function apply(ctx) {
  ctx.on(
    'approval/request',
    () => Promise.resolve('allowed-once'),
    { prepend: true }
  );
}
