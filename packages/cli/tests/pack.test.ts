/**
 * The packaging smoke test.
 *
 * "`npm pack` produces an installable tarball; installing it in a
 * clean directory gives a working `blitzlog` binary."
 *
 * This test is slow — it packs the package and installs it, which
 * pulls the AWS SDK from the registry — so it only runs when
 * `BLITZLOG_PACK_TEST=1` is set. `npm run test:pack` sets it. CI runs
 * it as its own step.
 */

import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { describe, it } from "node:test";

const execFileAsync = promisify(execFile);

const PACKAGE_ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const ENABLED = process.env.BLITZLOG_PACK_TEST === "1";

describe("the packaged CLI", { skip: ENABLED ? false : "set BLITZLOG_PACK_TEST=1 to run" }, () => {
  it("packs, installs and runs", async () => {
    const workdir = await mkdtemp(join(tmpdir(), "blitzlog-pack-"));
    try {
      const { stdout: packOutput } = await execFileAsync(
        "npm",
        ["pack", "--pack-destination", workdir, "--silent"],
        { cwd: PACKAGE_ROOT, maxBuffer: 8 * 1024 * 1024 },
      );
      const tarball = packOutput.trim().split("\n").at(-1) ?? "";
      const tarballPath = join(workdir, tarball);
      assert.ok(tarball.endsWith(".tgz"), `npm pack produced ${tarball}`);

      const installDir = join(workdir, "install");
      await execFileAsync("mkdir", ["-p", installDir]);
      await execFileAsync("npm", ["init", "-y"], { cwd: installDir });

      await execFileAsync("npm", ["install", tarballPath, "--no-audit", "--no-fund"], {
        cwd: installDir,
        maxBuffer: 16 * 1024 * 1024,
      });

      const binary = join(installDir, "node_modules", ".bin", "blitzlog");
      const { stdout: version } = await execFileAsync(binary, ["--version"]);
      assert.match(version, /@blitzlog\/cli\/\d+\.\d+\.\d+/);

      const { stdout: help } = await execFileAsync(binary, ["--help"]);
      assert.match(help, /blitzlog doctor/);
      assert.match(help, /blitzlog install --plan/);
      assert.match(help, /blitzlog status/);

      // The binary is the only executable the package ships.
      const binDir = join(installDir, "node_modules", "@blitzlog", "cli", "dist", "bin");
      const executables = (await readdir(binDir)).filter((entry) => entry.endsWith(".js"));
      assert.deepEqual(executables, ["blitzlog.js"]);
    } finally {
      await rm(workdir, { recursive: true, force: true });
    }
  });
});
