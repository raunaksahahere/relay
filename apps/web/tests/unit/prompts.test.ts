import { describe, expect, it } from "vitest";

import { parseCases, placeholders, valueOf, withVariables } from "@/lib/prompts";

describe("prompts", () => {
  it("finds the variables that a text uses, once each", () => {
    expect(placeholders([{ role: "user", content: "{{a}} {{ b_1 }} {{a}} {{B}} {{ }} {{{c}}}" }])).toEqual(["a", "b_1", "c"]);
  });
  it("keeps what is known about a variable and forgets those no longer used", () => {
    const known = { a: { type: "integer" as const }, old: { type: "string" as const } };
    expect(withVariables([{ role: "user", content: "{{a}} {{b}}" }], known).variables).toEqual({ a: { type: "integer" }, b: { type: "string" } });
  });
  it("reads a value as the declared type or not at all", () => {
    expect([valueOf({ type: "integer" }, "7"), valueOf({ type: "integer" }, "7.5"), valueOf({ type: "number" }, "7.5"), valueOf({ type: "number" }, " "), valueOf({ type: "boolean" }, "false"), valueOf({ type: "boolean" }, "no"), valueOf({ type: "string" }, "7")])
      .toEqual([7, undefined, 7.5, undefined, false, undefined, "7"]);
  });
  it("names the line of a case that is wrong", () => {
    expect(parseCases('{"a": 1}\n\n{"a": 2}').cases).toEqual([{ a: 1 }, { a: 2 }]);
    expect(parseCases('{"a": 1}\n[1]').error).toBe("Line 2 is not a JSON object");
  });
});
