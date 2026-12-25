import type { Metadata } from "next";

import { LimitsPage } from "@/features/limits";

export const metadata: Metadata = { title: "Rate limits" };

export default function Page() {
  return <LimitsPage />;
}
