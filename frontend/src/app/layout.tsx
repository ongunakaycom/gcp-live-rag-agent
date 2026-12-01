import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "GCP & Kubernetes Live RAG Agent",
  description:
    "Ask anything about Google Cloud and Kubernetes. Answers grounded in the official documentation with source links, powered by Google ADK and Firestore Vector Search.",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en" className="dark">
      <body className="min-h-screen">{children}</body>
    </html>
  );
}
