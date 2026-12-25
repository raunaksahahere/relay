import type { Metadata } from "next";

import { KeysPage } from "@/features/keys";

export const metadata: Metadata = { title: "API keys" };

export default function Page() {
  return <KeysPage />;
}
