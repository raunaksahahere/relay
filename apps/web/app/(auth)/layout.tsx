import Link from "next/link";

import { Logo } from "@/components/logo";

export default function AuthLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col">
      <header className="px-6 py-5"><Link href="/" className="rounded outline-none focus-visible:ring-2 focus-visible:ring-ring"><Logo /></Link></header>
      <main className="mx-auto flex w-full max-w-sm flex-1 flex-col justify-center px-4 pb-24">{children}</main>
    </div>
  );
}
