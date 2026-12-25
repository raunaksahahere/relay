"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";

import { Field } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useConfig } from "@/hooks/use-session";
import { ApiError, api, errorMessage, setCsrfToken } from "@/lib/api";

interface Session { csrf_token: string }

/** Only same-site paths: a crafted link must not send people elsewhere after sign-in. */
export function safeNext(next: string | null): string {
  return next && /^\/(?![/\\])/.test(next) ? next : "/app";
}

function useSignedIn() {
  const client = useQueryClient();
  const router = useRouter();
  return (session: Session, to: string) => {
    setCsrfToken(session.csrf_token);
    client.clear();
    router.replace(to);
  };
}

export function useDemo() {
  const done = useSignedIn();
  return useMutation({
    mutationFn: () => api<Session>("/demo/session", { method: "POST" }),
    onSuccess: (session) => done(session, "/app"),
    onError: (error) => toast.error(errorMessage(error)),
  });
}

export function DemoButton({ children = "Launch demo", ...props }: React.ComponentProps<typeof Button>) {
  const demo = useDemo();
  const config = useConfig();
  if (!config.data?.demo_mode) return null;
  return <Button {...props} disabled={demo.isPending} onClick={() => demo.mutate()}>{children}</Button>;
}

const signInSchema = z.object({
  email: z.email("Enter a valid email address"),
  password: z.string().min(1, "Enter your password"),
});

export function SignInForm() {
  const params = useSearchParams();
  const config = useConfig();
  const done = useSignedIn();
  const next = safeNext(params.get("next"));
  const form = useForm({ resolver: zodResolver(signInSchema), defaultValues: { email: "", password: "" } });
  const { errors, isSubmitting } = form.formState;
  const submit = form.handleSubmit(async (values) => {
    try {
      done(await api<Session>("/auth/login", { method: "POST", body: values }), next);
    } catch (error) {
      form.setError("root", { message: errorMessage(error) });
    }
  });
  return (
    <>
      <h1 className="text-xl font-semibold tracking-tight">Sign in to Relay</h1>
      <form onSubmit={submit} noValidate className="mt-6 space-y-4">
        <Field label="Email" error={errors.email?.message}>{(p) => <Input {...p} type="email" autoComplete="email" autoFocus {...form.register("email")} />}</Field>
        <Field label="Password" error={errors.password?.message}>{(p) => <Input {...p} type="password" autoComplete="current-password" {...form.register("password")} />}</Field>
        {errors.root && <p role="alert" className="text-sm text-destructive">{errors.root.message}</p>}
        <Button type="submit" className="w-full" disabled={isSubmitting}>Sign in</Button>
      </form>
      {config.data?.demo_mode && (
        <div className="mt-6 border-t pt-6">
          <DemoButton variant="outline" className="w-full">Open the demo account</DemoButton>
          <p className="mt-2 text-xs text-muted-foreground">Generated data and simulated providers. No sign-up.</p>
        </div>
      )}
      {config.data?.registration_enabled && (
        <p className="mt-6 text-sm text-muted-foreground">New here? <Link href="/signup" className="text-primary underline underline-offset-4">Create an account</Link></p>
      )}
    </>
  );
}

const password = z.string().min(10, "Use at least 10 characters").max(200);
const signUpSchema = z.object({
  name: z.string().trim().min(1, "Enter your name").max(80),
  team_name: z.string().trim().max(80),
  email: z.email("Enter a valid email address"),
  password,
});

/** Used for open registration and for people arriving through an invitation. */
export function SignUpForm({ invitation }: { invitation?: { token: string; email: string; team: string } }) {
  const config = useConfig();
  const done = useSignedIn();
  const form = useForm({
    resolver: zodResolver(invitation ? signUpSchema : signUpSchema.extend({ team_name: z.string().trim().min(1, "Name your team").max(80) })),
    defaultValues: { name: "", team_name: "", email: invitation?.email ?? "", password: "" },
  });
  const { errors, isSubmitting } = form.formState;
  const submit = form.handleSubmit(async ({ team_name, ...values }) => {
    try {
      const body = invitation ? { ...values, invitation_token: invitation.token } : { ...values, team_name };
      done(await api<Session>("/auth/register", { method: "POST", body }), invitation ? "/app" : "/onboarding");
    } catch (error) {
      form.setError(error instanceof ApiError && error.status === 409 ? "email" : "root", { message: errorMessage(error) });
    }
  });
  if (!invitation && config.data && !config.data.registration_enabled) {
    return (
      <>
        <h1 className="text-xl font-semibold tracking-tight">Registration is closed</h1>
        <p className="mt-2 text-sm text-muted-foreground">This Relay instance is invitation only. Ask a team owner for an invitation link.</p>
        <Button asChild variant="outline" className="mt-6"><Link href="/signin">Sign in</Link></Button>
      </>
    );
  }
  return (
    <>
      <h1 className="text-xl font-semibold tracking-tight">{invitation ? `Join ${invitation.team}` : "Create your account"}</h1>
      <form onSubmit={submit} noValidate className="mt-6 space-y-4">
        <Field label="Your name" error={errors.name?.message}>{(p) => <Input {...p} autoComplete="name" autoFocus {...form.register("name")} />}</Field>
        {!invitation && (
          <Field label="Team name" hint="Keys, budgets and logs belong to a team." error={errors.team_name?.message}>
            {(p) => <Input {...p} autoComplete="organization" {...form.register("team_name")} />}
          </Field>
        )}
        <Field label="Email" error={errors.email?.message}>{(p) => <Input {...p} type="email" autoComplete="email" readOnly={!!invitation} {...form.register("email")} />}</Field>
        <Field label="Password" hint="At least 10 characters." error={errors.password?.message}>{(p) => <Input {...p} type="password" autoComplete="new-password" {...form.register("password")} />}</Field>
        {errors.root && <p role="alert" className="text-sm text-destructive">{errors.root.message}</p>}
        <Button type="submit" className="w-full" disabled={isSubmitting}>{invitation ? "Create account and join" : "Create account"}</Button>
      </form>
      {!invitation && <p className="mt-6 text-sm text-muted-foreground">Already registered? <Link href="/signin" className="text-primary underline underline-offset-4">Sign in</Link></p>}
    </>
  );
}
