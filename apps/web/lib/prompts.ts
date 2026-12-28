export type VariableType = "string" | "integer" | "number" | "boolean" | "choice";
export type Value = string | number | boolean;

export interface Variable { type: VariableType; description?: string; default?: Value; options?: string[]; max_length?: number }
export interface Line { role: "system" | "user" | "assistant"; content: string }
export interface Content { messages: Line[]; variables: Record<string, Variable> }

const PLACEHOLDER = /\{\{ *([a-z][a-z0-9_]{0,39}) *\}\}/g;

/** The variables a text uses, in the order in which they appear. */
export function placeholders(messages: Line[]): string[] {
  return [...new Set(messages.flatMap((m) => [...m.content.matchAll(PLACEHOLDER)].map((found) => found[1]!)))];
}

/** What is stored: every variable that is used, and none that is not. */
export function withVariables(messages: Line[], known: Record<string, Variable>): Content {
  return { messages, variables: Object.fromEntries(placeholders(messages).map((name) => [name, known[name] ?? { type: "string" }])) };
}

/** Reads what somebody typed as the type of a variable. Undefined means that it does not fit. */
export function valueOf(kind: Variable, typed: string): Value | undefined {
  if (kind.type === "string" || kind.type === "choice") return typed;
  if (kind.type === "boolean") return typed === "true" ? true : typed === "false" ? false : undefined;
  const number = Number(typed);
  if (!typed.trim() || !Number.isFinite(number)) return undefined;
  return kind.type === "integer" && !Number.isSafeInteger(number) ? undefined : number;
}

/** One case per line, each a JSON object. */
export function parseCases(text: string): { cases: Record<string, unknown>[]; error?: string } {
  const cases: Record<string, unknown>[] = [];
  for (const [i, line] of text.split("\n").entries()) {
    if (!line.trim()) continue;
    try {
      const value: unknown = JSON.parse(line);
      if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error();
      cases.push(value as Record<string, unknown>);
    } catch {
      return { cases: [], error: `Line ${i + 1} is not a JSON object` };
    }
  }
  return { cases };
}
