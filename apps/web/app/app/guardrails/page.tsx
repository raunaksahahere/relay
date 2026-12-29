import type { Metadata } from "next";

import { GuardrailsPage } from "@/features/guardrails";

export const metadata: Metadata = { title: "Guardrails" };

export default function Page() {
  return <GuardrailsPage />;
}
