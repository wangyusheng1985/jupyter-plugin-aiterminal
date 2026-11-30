export function formatToolInput(name: string, input: unknown): string {
  if (input === null || input === undefined || input === '') {
    return '';
  }
  // DSH/ACP tool titles are lowercase (`bash`, `read`, ...), while the legacy
  // Pi bridge capitalized them (`Bash`, `Read`, ...). Match either casing so a
  // shell command always renders as a command rather than a key/value dump.
  const isBash = name.toLowerCase() === 'bash';
  if (typeof input === 'string') {
    return isBash ? `$ ${input}` : input;
  }
  if (typeof input !== 'object' || Array.isArray(input)) {
    return stringify(input);
  }
  const record = input as Record<string, unknown>;
  if (isBash && typeof record.command === 'string' && record.command) {
    return `$ ${record.command}`;
  }
  if (Object.keys(record).length === 0) {
    // Never render a bogus `{}` for a step whose input was not published.
    return '';
  }
  const lines: string[] = [];
  for (const [key, value] of Object.entries(record)) {
    if (value === undefined || value === null || value === '') {
      continue;
    }
    if (
      typeof value === 'string' ||
      typeof value === 'number' ||
      typeof value === 'boolean'
    ) {
      lines.push(`${key}: ${value}`);
    } else {
      lines.push(`${key}: ${stringify(value)}`);
    }
  }
  return lines.join('\n') || stringify(input);
}

function stringify(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}
