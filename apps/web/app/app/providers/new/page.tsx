import type { Metadata } from "next";

import { ProviderSetupPage } from "@/features/providers/wizard";

export const metadata: Metadata = { title: "Add a provider" };

export default function Page() {
  return <ProviderSetupPage />;
}
