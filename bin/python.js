"use strict";

const { spawnSync } = require("child_process");

// An explicit interpreter is authoritative for both npm install and the CLI.
function resolvePython(env = process.env) {
  const override = env.THINKFLOW_PYTHON;
  const candidates = override ? [[override]] : [["python"], ["python3"]];
  if (!override && process.platform === "win32") candidates.push(["py", "-3.12"]);

  for (const [cmd, ...prefix] of candidates) {
    const probe = spawnSync(cmd, [
      ...prefix, "-c", "import json, site, sys; " +
        "print(json.dumps([sys.executable, sys.prefix == sys.base_prefix and bool(site.ENABLE_USER_SITE)])); " +
        "sys.exit(sys.version_info < (3, 12))"
    ], { env, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], windowsHide: true });
    // Resolve the Windows py launcher once, so build scripts can invoke the
    // same interpreter without carrying launcher flags through every call.
    if (probe.status === 0) {
      const [executable, userSite] = JSON.parse(probe.stdout);
      return { command: prefix.length ? executable : cmd, userSite };
    }
  }
  throw new Error("ThinkFlow requires Python 3.12+. Set THINKFLOW_PYTHON to a compatible interpreter.");
}

function runPython(buildArgs, env = process.env) {
  try {
    const python = resolvePython(env);
    const child = spawnSync(python.command, buildArgs(python), { stdio: "inherit", env });
    if (child.error) throw child.error;
    return child.status ?? 1;
  } catch (error) {
    console.error(error.message);
    return 1;
  }
}

module.exports = { resolvePython, runPython };
