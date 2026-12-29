import { describe, expect, it } from "vitest";

import { bodyOf, type Draft, draftOf, draftProblem, holdsAnswers, lines } from "@/features/guardrails";

const draft = (change: Partial<Draft>): Draft => ({ ...draftOf(null), name: "r", ...change });

describe("guardrail form", () => {
  it("starts as a preview", () => expect(draftOf(null).mode).toBe("preview"));
  it("sends only the settings of the chosen kind", () => {
    expect(bodyOf(draft({ patterns: ["email"] })).settings).toEqual({ patterns: ["email"] });
    expect(bodyOf(draft({ kind: "words", lines: " a \n\na\nb c" })).settings).toEqual({ words: ["a", "b c"] });
    expect(bodyOf(draft({ kind: "tools", lines: "" })).settings).toEqual({ allowed: [] });
    expect(bodyOf(draft({ kind: "content", links: false, maxCharacters: "9" })).settings).toEqual({ links: false, max_characters: 9 });
  });
  it("blocks where nothing can be redacted", () => {
    expect(bodyOf(draft({ kind: "tools", action: "redact" })).action).toBe("block");
    expect(bodyOf(draft({ kind: "words", action: "redact" })).action).toBe("redact");
  });
  it("reads a saved rule back unchanged", () => {
    const settings = { max_characters: 5, images: false };
    const saved = { id: "1", name: "c", kind: "content", stage: "input", action: "block", mode: "enforce", updated_at: "", seen: {}, settings } as const;
    expect(bodyOf(draftOf(saved)).settings).toEqual(settings);
  });
  it("says what is missing", () => {
    expect(draftProblem(draft({ patterns: [] }))).toMatch(/at least one/);
    expect(draftProblem(draft({ kind: "content" }))).toMatch(/Set a length/);
    expect(draftProblem(draft({ kind: "tools" }))).toBeNull();
  });
  it("knows when answers are held", () => {
    expect(holdsAnswers({ mode: "enforce", stage: "both", action: "redact" })).toBe(true);
    expect(holdsAnswers({ mode: "preview", stage: "both", action: "redact" })).toBe(false);
    expect(holdsAnswers({ mode: "enforce", stage: "input", action: "block" })).toBe(false);
    expect(holdsAnswers({ mode: "enforce", stage: "output", action: "flag" })).toBe(false);
  });
  it("drops empty and repeated lines", () => expect(lines("x\n \nx\ny")).toEqual(["x", "y"]));
});
