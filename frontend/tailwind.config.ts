import type { Config } from "tailwindcss";

const config: Config = {
  content: ["./src/**/*.{js,ts,jsx,tsx,mdx}"],
  theme: {
    extend: {
      colors: {
        // "Obsidian Cloud & Gemini Cyan" palette (mirrors globals.css vars)
        canvas: "#090D16", // --bg-canvas
        surface: "#111827", // --bg-surface
        elevated: "#1E293B", // --bg-elevated
        subtle: "#283548", // --border-subtle
        accent: {
          DEFAULT: "#38BDF8", // --accent-primary
          hover: "#0EA5E9",
        },
        ai: "#818CF8", // --accent-ai
        ink: {
          primary: "#F8FAFC",
          secondary: "#94A3B8",
          passive: "#64748B",
        },
        success: "#10B981",
        warning: "#F59E0B",
        danger: "#F43F5E",
      },
      fontFamily: {
        sans: [
          "Inter",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "Segoe UI",
          "Roboto",
          "sans-serif",
        ],
        mono: [
          "JetBrains Mono",
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Consolas",
          "monospace",
        ],
      },
    },
  },
  plugins: [],
};

export default config;
