/**
 * The CLI's version.
 *
 * It is read from the package's own package.json rather than
 * duplicated in a constant, so the two cannot drift apart. The path is
 * relative to this module, which is one directory below the package
 * root in both the source tree (`src/version.ts`) and the build
 * output (`dist/version.js`).
 */

import { readFileSync } from "node:fs";

interface PackageManifest {
  readonly name: string;
  readonly version: string;
}

const manifest = JSON.parse(
  readFileSync(new URL("../package.json", import.meta.url), "utf8"),
) as PackageManifest;

/** The CLI's version, e.g. `0.1.0`. */
export const CLI_VERSION: string = manifest.version;

/** The CLI's package name, e.g. `@blitzlog/cli`. */
export const CLI_NAME: string = manifest.name;
