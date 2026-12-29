import type { Metadata } from "next";

import { PolicyFilePage } from "@/features/policy-file";

export const metadata: Metadata = { title: "Policy file" };

export default function Page() {
  return <PolicyFilePage />;
}
