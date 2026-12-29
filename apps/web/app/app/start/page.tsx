import type { Metadata } from "next";

import { StartPage } from "@/features/start";

export const metadata: Metadata = { title: "Get started" };

export default function Page() {
  return <StartPage />;
}
