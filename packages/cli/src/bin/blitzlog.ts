#!/usr/bin/env node
/**
 * The `blitzlog` binary.
 *
 * It does nothing but call `main` and set the exit code. Everything
 * that can be tested lives in `src/cli/main.ts`.
 */

import { main } from "../cli/main.ts";

process.exitCode = await main(process.argv.slice(2));
