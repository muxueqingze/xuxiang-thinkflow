#!/usr/bin/env node
"use strict";

const path = require("path");
const { runPython } = require("./python");

const script = path.resolve(__dirname, "..", "run.py");
const env = {
  ...process.env,
  PYTHONIOENCODING: process.env.PYTHONIOENCODING || "utf-8",
  PYTHONUTF8: process.env.PYTHONUTF8 || "1"
};
process.exitCode = runPython(() => [script, ...process.argv.slice(2)], env);
