import { expect, it } from "vitest";

import { offers } from "@/features/tools";
import type { ToolGrant } from "@/types/api";

it("tells new, granted and changed tools apart", () => {
  const tool = (name: string, digest: string) => ({ name, digest, description: "", input_schema: {} });
  const grant = (server: string, name: string, digest: string) => ({ ...tool(name, digest), server }) as ToolGrant;
  const own = [grant("a", "same", "1"), grant("a", "other", "1"), grant("b", "new", "1")];
  const found = offers([tool("same", "1"), tool("other", "2"), tool("new", "1")], own, "a");
  expect(found.map((o) => o.state)).toEqual(["granted", "changed", "new"]);
});
