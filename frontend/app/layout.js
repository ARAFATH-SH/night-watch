import "./globals.css";

export const metadata = { title: "Night Watch - test console" };

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
