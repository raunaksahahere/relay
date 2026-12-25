import type { Metadata } from "next";

import { PlaygroundPage } from "@/features/playground";

export const metadata: Metadata = { title: "Playground" };

export default function Page() {
  return <PlaygroundPage />;
}
