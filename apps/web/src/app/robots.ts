import type { MetadataRoute } from "next";

/** The app is a demo or a private workspace; neither belongs in a search index. */
export default function robots(): MetadataRoute.Robots {
  return { rules: { userAgent: "*", disallow: "/" } };
}
