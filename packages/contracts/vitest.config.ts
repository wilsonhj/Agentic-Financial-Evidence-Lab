import { defineConfig } from "vitest/config";

// `pnpm --filter @fel/contracts test` runs from this directory, where the root
// config's repository-relative include globs match nothing. CI's root run uses
// the root config and is unaffected.
export default defineConfig({
  test: {
    include: ["*.test.ts"],
    environment: "node",
  },
});
