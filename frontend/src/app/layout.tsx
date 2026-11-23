import type { Metadata } from "next";
import { DM_Sans, Fraunces } from "next/font/google";

import "./globals.css";

/*
 * Fraunces for titles and large numbers, DM Sans for everything else, per the
 * design reference. next/font self-hosts both, so the dashboard still renders
 * correctly on a lab network with no route to Google's font CDN -- which is
 * the environment this will actually be demonstrated in.
 */
const fraunces = Fraunces({
  subsets: ["latin", "latin-ext"],
  // 600 is the SemiBold the reference specifies for titles; 700 for emphasis.
  // No `axes` here: next/font rejects axis selection alongside fixed weights.
  weight: ["600", "700"],
  variable: "--font-fraunces",
  display: "swap",
});

const dmSans = DM_Sans({
  subsets: ["latin", "latin-ext"],
  weight: ["400", "500", "700"],
  variable: "--font-dm-sans",
  display: "swap",
});

export const metadata: Metadata = {
  title: "HomePilot — Trợ lý nhà thông minh",
  description:
    "Bảng điều khiển nhà thông minh điều khiển bằng giọng nói tiếng Việt, chạy trên ESP32 và MQTT.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="vi" className={`${fraunces.variable} ${dmSans.variable}`}>
      <body>{children}</body>
    </html>
  );
}
