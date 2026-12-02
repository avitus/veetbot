import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  metadataBase: new URL("https://www.veetbot.com"),
  title: {
    default: "Veetbot | Your personal AI assistant",
    template: "%s | Veetbot",
  },
  description:
    "A personal AI assistant for weekly routines, morning briefings and email replies that need a little digging.",
  icons: {
    icon: "/veetbot-icon.svg",
    shortcut: "/veetbot-icon.svg",
  },
  openGraph: {
    type: "website",
    siteName: "Veetbot",
    title: "Veetbot | Your personal AI assistant",
    description: "From a Friday garden note to finding the right file for a reply, see what Veetbot can take off your list.",
    url: "https://www.veetbot.com/",
    images: [
      {
        url: "/og.png",
        width: 1731,
        height: 909,
        alt: "Veetbot. Start with a question. Make it a routine.",
      },
    ],
  },
  twitter: {
    card: "summary_large_image",
    title: "Veetbot | Your personal AI assistant",
    description: "From a Friday garden note to finding the right file for a reply, see what Veetbot can take off your list.",
    images: ["/og.png"],
  },
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
