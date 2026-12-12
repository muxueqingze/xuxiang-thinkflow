"""Build the shipment fixture in a clean directory. Only fixed application classes run."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


# The three public policy classes contain compile-time constants only.
_MODULES = {"Rates": ("tariff", "fees"), "Route": ("routing", "carrier"), "Label": ("labels", "slips")}
CONFIG = {name: f"src/{module}/{package}/{name}.java" for name, (module, package) in _MODULES.items()}

_QUOTE = """package orders;

import carrier.Route;
import fees.Rates;
import slips.Label;

public final class Quote {
    static String pack(int subtotal, int grams, int minute, boolean remote, boolean express) {
        if (grams > Route.MAX_GRAMS) return "拒单" + "\\t".repeat(6);
        boolean heavy = grams >= Route.HEAVY_AT_GRAMS;
        boolean fast = express && Route.EXPRESS_OPEN && minute < Route.CUTOFF_MIN
                       && (!heavy || Route.HEAVY_EXPRESS);
        int freight = (subtotal >= Rates.FREE_AT_FEN ? 0 : Rates.BASE_FEN)
                    + (remote ? Rates.REMOTE_FEN : 0)
                    + (heavy ? Rates.HEAVY_FEN : 0)
                    + (fast ? Rates.EXPRESS_FEN : 0);
        return String.join("\\t", Label.LIVE ? "正式" : "预览", Label.TITLE, Route.HUB,
                          fast ? Route.EXPRESS : Route.STANDARD, Integer.toString(freight),
                          Label.RETURNS, Label.NOTICE);
    }
}
"""

_MANIFEST = """package orders;

import java.nio.charset.StandardCharsets;

public final class Manifest {
    public static void main(String[] args) throws java.io.IOException {
        String header = "订单\\t书款分\\t重量克\\t时刻分钟\\t偏远\\t申请加急\\t状态\\t抬头\\t仓库\\t承运商\\t运费分\\t退件台\\t封签\\n";
        System.out.write(header.getBytes(StandardCharsets.UTF_8));
        for (String order : args) {
            String[] f = order.split(",");
            String row = String.join("\\t", f) + "\\t" + Quote.pack(Integer.parseInt(f[1]), Integer.parseInt(f[2]),
                         Integer.parseInt(f[3]), f[4].equals("1"), f[5].equals("1"));
            System.out.write((row + "\\n").getBytes(StandardCharsets.UTF_8));
        }
    }
}
"""


def fixed_sources(stage):
    quote = _QUOTE if stage < 3 else _QUOTE.replace("Route.HEAVY_AT_GRAMS", "Rates.HEAVY_AT_GRAMS")
    return {
        **{f"src/{m}/module-info.java": f"module {m} {{ exports {p}; }}\n".encode()
           for m, p in _MODULES.values()},
        "src/shipping/module-info.java": b"module shipping { requires tariff; requires routing; requires labels; }\n",
        "src/shipping/orders/Quote.java": quote.encode(),
        "src/shipping/orders/Manifest.java": _MANIFEST.encode(),
    }


def render(name, fields):
    package = _MODULES[name][1]
    lines = [f"package {package};", "", f"public final class {name} {{"]
    for key, value in fields.items():
        if not key.startswith(name + "."):
            continue
        kind = {str: "String", int: "int", bool: "boolean"}[type(value)]
        literal = f'"{value}"' if kind == "String" else str(value).lower()
        lines.append(f"    public static final {kind} {key.split('.')[1]} = {literal};")
    return ("\n".join(lines) + "\n}\n").encode()


# Match the entire original source including class header and terminal brace.
# No escapes (including Java Unicode escapes), comments, qualified field names,
# initializers, expressions, annotations, method bodies or additional classes.
_FIELD = re.compile(
    r'public\s+static\s+final\s+(int|String|boolean)\s+([A-Z][A-Z_]{0,39})\s*=\s*'
    r'(0|[1-9](?:_?[0-9]){0,5}|true|false|"[A-Za-z0-9 \u4e00-\u9fff-]{1,32}")\s*;\s*'
)


def parse_config(name, data):
    package = _MODULES[name][1]
    source = data.decode("utf-8")
    header = re.match(rf"\s*package\s+{package}\s*;\s*public\s+final\s+class\s+{name}\s*\{{\s*", source)
    if not header:
        raise ValueError("Invalid configuration header")
    pos = header.end()
    values = {}
    while field := _FIELD.match(source, pos):
        kind, key, text = field.groups()
        key = f"{name}.{key}"
        if key in values:
            raise ValueError("Duplicate policy")
        if text.startswith('"'):
            value = text[1:-1]
        elif text in ("true", "false"):
            value = text == "true"
        else:
            value = int(text.replace("_", ""))
        if {str: "String", int: "int", bool: "boolean"}[type(value)] != kind:
            raise ValueError("Literal type mismatch")
        values[key] = value
        pos = field.end()
    if not re.fullmatch(r"}\s*", source[pos:]):
        raise ValueError("Only literal fields are allowed")
    return values


def _process(exe, args, root):
    # Neither classpaths, JVM startup options nor host credentials are inherited.
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    env.update({k: str(root) for k in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE")})
    flags = ("-XX:-UsePerfData", "-Djava.io.tmpdir=" + str(root), "-Duser.home=" + str(root))
    prefix = "-J" if exe.stem == "javac" else ""
    return subprocess.run([str(exe), *(prefix + flag for flag in flags), *args], cwd=root, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


@lru_cache(maxsize=1)
def toolchain():
    found = shutil.which("javac")
    if found:
        compiler = Path(found).resolve()
        runtime = compiler.with_name("java" + compiler.suffix)
        if runtime.is_file():
            with TemporaryDirectory(prefix="shipment-jdk-") as temp:
                version = _process(compiler, ["-version"], Path(temp).resolve())
            match = re.search(rb"\bjavac (\d+)", version.stdout + version.stderr)
            if version.returncode == 0 and match and int(match[1]) >= 17:
                return compiler, runtime
    raise RuntimeError("shipment 需要 JDK 17 或更新版本，javac 与 java 必须来自同一安装目录。")


def build(stage, candidates, orders):
    """Compile the exact captured sources. Policy bytecode never enters the runtime classpath."""
    sources = fixed_sources(stage)
    fields = {}
    for name, path in CONFIG.items():
        data = candidates[path]
        fields.update(parse_config(name, data))
        sources[path] = data

    compiler, runtime = toolchain()
    with TemporaryDirectory(prefix="shipment-build-") as temp:
        root = Path(temp).resolve()
        for path, data in sources.items():
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        (root / "empty").mkdir()
        compile_result = _process(compiler, [
            "--release", "17", "-encoding", "UTF-8", "-proc:none", "--class-path", "empty",
            "--module-source-path", "src", "-d", "classes", *sources,
        ], root)
        if compile_result.returncode == 1:
            return fields, None
        compile_result.check_returncode()

        # javac inlines these String/primitive constants into Quote. Copy two
        # known callers only. Even the three compiled configuration classes
        # themselves must be absent for this invocation to succeed.
        (root / "trusted/orders").mkdir(parents=True)
        for filename in ("Manifest.class", "Quote.class"):
            shutil.copyfile(root / "classes/shipping/orders" / filename, root / "trusted/orders" / filename)
        run = _process(runtime, ["-cp", "trusted", "orders.Manifest",
                                 *(",".join(map(str, row)) for row in orders)], root)
        run.check_returncode()
        return fields, run.stdout
