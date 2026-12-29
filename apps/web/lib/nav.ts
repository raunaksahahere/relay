import {
  BarChart3, Bell, BookOpen, FileJson, FileText, FlaskConical, Gauge, KeyRound, Layers, LayoutDashboard, type LucideIcon,
  MessageSquare, Rocket, Route, ScrollText, Server, Settings, ShieldCheck, Users, Wallet, Wrench,
} from "lucide-react";

import type { Permission } from "@/types/api";

export interface NavItem { href: string; label: string; icon: LucideIcon; needs?: Permission; keywords?: string }

export const NAV: { title: string; items: NavItem[] }[] = [
  {
    title: "Observe",
    items: [
      { href: "/app", label: "Overview", icon: LayoutDashboard, keywords: "home dashboard" },
      { href: "/app/requests", label: "Request logs", icon: ScrollText, keywords: "traces history export" },
      { href: "/app/sessions", label: "Sessions", icon: Layers, keywords: "conversation agent project end user imported usage" },
      { href: "/app/analytics", label: "Analytics", icon: BarChart3, keywords: "cost spending tokens latency" },
      { href: "/app/alerts", label: "Alerts", icon: Bell, keywords: "incidents notifications" },
    ],
  },
  {
    title: "Build",
    items: [
      { href: "/app/start", label: "Get started", icon: Rocket, keywords: "first request setup onboarding" },
      { href: "/app/playground", label: "Playground", icon: MessageSquare, keywords: "chat test compare models" },
      { href: "/app/prompts", label: "Prompts", icon: FileText, keywords: "templates versions experiments split evaluation" },
      { href: "/app/lab", label: "Failover Lab", icon: FlaskConical, keywords: "chaos simulate outage" },
      { href: "/app/keys", label: "API keys", icon: KeyRound, keywords: "token secret" },
    ],
  },
  {
    title: "Control",
    items: [
      { href: "/app/providers", label: "Providers", icon: Server, keywords: "openai azure amazon bedrock aws anthropic gemini groq mistral deepseek openrouter together ollama vllm lm studio custom models credentials prices" },
      { href: "/app/routing", label: "Routing", icon: Route, keywords: "fallback strategy policy alias" },
      { href: "/app/guardrails", label: "Guardrails", icon: ShieldCheck, keywords: "pii sensitive data redact block tools safety filter" },
      { href: "/app/tools", label: "Tools", icon: Wrench, keywords: "mcp web search documents pdf functions" },
      { href: "/app/budgets", label: "Budgets", icon: Wallet, keywords: "spending limit" },
      { href: "/app/limits", label: "Rate limits", icon: Gauge, keywords: "rpm tpm quota" },
      { href: "/app/policy", label: "Policy file", icon: FileJson, keywords: "export import json rollback revisions backup" },
    ],
  },
  {
    title: "Team",
    items: [
      { href: "/app/team", label: "Members", icon: Users, keywords: "invite roles audit" },
      { href: "/app/settings", label: "Settings", icon: Settings, keywords: "profile password cache retention theme" },
    ],
  },
];

export const DOCS: NavItem = { href: "/docs", label: "Documentation", icon: BookOpen };
