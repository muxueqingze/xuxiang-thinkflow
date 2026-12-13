"use strict";

const { runPython } = require("../bin/python");
const path = require("path");

if (process.env.THINKFLOW_SKIP_PY_DEPS === "1") {
  console.log("ThinkFlow: skipping Python dependency installation.");
  process.exit(0);
}

const requirements = path.resolve(__dirname, "..", "requirements.txt");
console.log("ThinkFlow: installing Python dependencies...");
process.exitCode = runPython(({ userSite }) => {
  const args = ["-m", "pip", "install"];
  if (userSite && process.env.THINKFLOW_PIP_USER !== "0") args.push("--user");
  return [...args, "-r", requirements];
});
