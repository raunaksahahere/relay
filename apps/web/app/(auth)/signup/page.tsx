import type { Metadata } from "next";

import { SignUpForm } from "@/features/auth";

export const metadata: Metadata = { title: "Create account" };

export default function Page() {
  return <SignUpForm />;
}
