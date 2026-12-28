import type { Metadata } from "next";

import { CliPage } from "@/features/cli";

export const metadata: Metadata = { title: "Approve a sign-in" };

export default function Page() {
  return <CliPage />;
}
