import { describe, expect, it } from "vitest";

import { readFile, shown } from "@/features/policy-file";

describe("policy file", () => {
  it("reads an object and says what else is wrong", () => {
    expect(readFile('{"relay":"relay.policy/v1"}')).toEqual({ document: { relay: "relay.policy/v1" } });
    expect(readFile("{")).toEqual({ error: "This is not valid JSON." });
    expect(readFile("[]")).toHaveProperty("error");
    expect(readFile("null")).toHaveProperty("error");
  });
  it("puts values into words", () => {
    expect(shown(null)).toBe("none");
    expect(shown([])).toBe("none");
    expect(shown(false)).toBe("false");
    expect(shown([80, 90])).toBe("80, 90");
    expect(shown([{ model: "a/b", weight: 1, conditions: {} }, { model: "c/d", weight: 3, conditions: { tools: true } }])).toBe('a/b, c/d (weight 3, {"tools":true})');
  });
});
