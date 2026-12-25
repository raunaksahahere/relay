import { ImageResponse } from "next/og";

export const alt = "Relay, a self-hosted gateway for language models";
export const size = { width: 1200, height: 630 };
export const contentType = "image/png";

export default function Image() {
  return new ImageResponse(
    (
      <div style={{ width: "100%", height: "100%", display: "flex", flexDirection: "column", justifyContent: "center", padding: 96, background: "#09090b", color: "#fafafa" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 20, fontSize: 44 }}>
          <svg width="72" height="72" viewBox="0 0 24 24" fill="none">
            <path d="M2.5 12H8l5.5-6h5" stroke="#34d399" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" />
            <path d="M10.4 14.4 13.5 18h8" stroke="#71717a" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" />
            <circle cx="20" cy="6" r="2.1" fill="#34d399" />
          </svg>
          Relay
        </div>
        <div style={{ marginTop: 56, fontSize: 72, lineHeight: 1.1, maxWidth: 900 }}>One gateway for every language model.</div>
        <div style={{ marginTop: 32, fontSize: 30, color: "#a1a1aa" }}>Routing, failover, limits, budgets and traces. Self-hosted.</div>
      </div>
    ),
    size,
  );
}
