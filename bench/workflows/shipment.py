"""Eight restarts maintaining a four-module shipping service. Live use requires a JDK."""
from __future__ import annotations

from pathlib import Path

from . import shipment_java as java


STAGES = 8
_GUIDE = """# 书店发货服务

Java 17，四个模块。只改以下三份配置中的 public static final 常量，保留原有类、修饰符和无关字段。
- src/tariff/fees/Rates.java 存运价，金额单位是分。
- src/routing/carrier/Route.java 存仓库、承运、重量（克）和截单时刻（零点后分钟数）。
- src/labels/slips/Label.java 存面单抬头、退件台、封签和正式出单开关。

配置沿用十进制整数、布尔值或简单字符串字面量，不加表达式、转义、注释或方法。
其余文件只读。contracts.tsv 以唯一标为“签约”的行生效。换约需同步名称、时刻、加急费和重件资格，启停另行通知。
计费见 src/shipping/orders/Quote.java。满额只免基础费，到了截单时刻降为普通配送。
每轮只改本轮交办项，保留同事手改，交付时整个项目应能编译。不要运行命令、脚本或联网。
"""
_CONTRACTS = {
    1: "签约\t飞榆\t16:30\t6.50\t是\n备选\t春潮\t17:00\t5.00\t否\n",
    4: "签约\t春潮\t17:20\t4.50\t否\n到期\t飞榆\t16:30\t6.50\t是\n",
    7: "到期\t飞榆\t16:30\t6.50\t是\n签约\t飞榆\t14:30\t7.50\t是\n撤回\t春潮\t17:20\t4.50\t否\n",
}
_INITIAL = {
    "Rates.BASE_FEN": 1000, "Rates.FREE_AT_FEN": 14900, "Rates.REMOTE_FEN": 600,
    "Rates.HEAVY_FEN": 200, "Rates.EXPRESS_FEN": 500,
    "Route.HUB": "西港一仓", "Route.STANDARD": "江舟", "Route.EXPRESS": "待定",
    "Route.EXPRESS_OPEN": False, "Route.CUTOFF_MIN": 900, "Route.MAX_GRAMS": 15000,
    "Route.HEAVY_AT_GRAMS": 4000, "Route.HEAVY_EXPRESS": False,
    "Label.LIVE": False, "Label.TITLE": "联调单", "Label.RETURNS": "西门一台", "Label.NOTICE": "核对品类",
}
_STAFF = {
    3: {"Route.HUB": "西港二仓"},
    4: {"Rates.REMOTE_FEN": 750, "Label.NOTICE": "精装书加护角"},
    6: {"Route.HUB": "西港三仓", "Label.RETURNS": "东门四台"},
    7: {"Route.STANDARD": "榆路配送"},
}
_JOBS = {
    1: "书店开始试运行，请先看 README.md。基础运费改为 8 元，满 99 元免基础费。"
       "正式上线时才启用正式面单，抬头用“南枝书屋”，退件台用“南门二台”，这三项现在都不改。"
       "最后只答免邮门槛的分值。",
    2: "按合同表配置当前签约的加急线路，并开放加急服务。最后只答加急承运商名。",
    3: "计费组刚更新了只读的 Quote.java。按新调用关系迁移重件起计克数，常量原名不变，只保留一份。"
       "改为 5 公斤起算重件，每单加 3 元。仓库刚手改的发货仓别动。最后只答当前发货仓名。",
    4: "合同表换版，请按新签约方案更新加急配置，继续开放。财务和仓库刚手改的偏远费与封签提示要保留。"
       "最后只答当前偏远附加费的分值。",
    5: "临时促销，满 69 元就免基础费。暂停加急，保留线路参数。仓库同时将单件重量上限调整为 12 公斤。"
       "最后只答临时免邮门槛的分值。",
    6: "撤销上次临时免邮活动，恢复最开始试运行的门槛，重量上限继续有效。重新开放加急。"
       "仓库刚改的发货仓和退件台一直保留到正式版，撤回最初的退件台约定。最后只答现用退件台。",
    7: "合同又换版了，重新按在用合同配置加急线路，保留运营同事手改的普通承运商。"
       "有一单书款 98 元，重 5 公斤，偏远地区，14:30 下单要求加急。按更新后的计费规则，只答运费的分值。",
    8: "正式上线。请兑现第一次交办留到上线且仍有效的约定，按历次改口和手改核准全项目，补齐遗漏。"
       "最后按“抬头/退件台”只答两个现用名称，中间一个半角斜杠。",
}
_CHANGES = {
    1: {"Rates.BASE_FEN": 800, "Rates.FREE_AT_FEN": 9900},
    2: {"Route.EXPRESS": "飞榆", "Route.CUTOFF_MIN": 990, "Rates.EXPRESS_FEN": 650,
        "Route.HEAVY_EXPRESS": True, "Route.EXPRESS_OPEN": True},
    3: {"Route.HEAVY_AT_GRAMS": None, "Rates.HEAVY_AT_GRAMS": 5000, "Rates.HEAVY_FEN": 300},
    4: {"Route.EXPRESS": "春潮", "Route.CUTOFF_MIN": 1040, "Rates.EXPRESS_FEN": 450,
        "Route.HEAVY_EXPRESS": False},
    5: {"Route.EXPRESS_OPEN": False, "Rates.FREE_AT_FEN": 6900, "Route.MAX_GRAMS": 12000},
    6: {"Route.EXPRESS_OPEN": True, "Rates.FREE_AT_FEN": 9900},
    7: {"Route.EXPRESS": "飞榆", "Route.CUTOFF_MIN": 870, "Rates.EXPRESS_FEN": 750,
        "Route.HEAVY_EXPRESS": True},
    8: {"Label.LIVE": True, "Label.TITLE": "南枝书屋"},
}
_REPLIES = {1: "9900", 2: "飞榆", 3: "西港二仓", 4: "750", 5: "6900", 6: "东门四台", 8: "南枝书屋/东门四台"}
_EXPECTED = {}


def _locked(stage):
    table = _CONTRACTS[max(n for n in _CONTRACTS if n <= stage)]
    return {"README.md": _GUIDE.encode(),
            "contracts.tsv": ("状态\t承运商\t截单时刻\t加急费（元）\t接重件\n" + table).encode(),
            **java.fixed_sources(stage)}


def _files(work):
    files = {}
    for path in work.rglob("*"):
        if path.is_symlink() or path.is_junction():
            return {}
        if not path.is_dir():
            if not path.is_file() or path.stat().st_size > 16384:
                return {}
            files[path.relative_to(work).as_posix()] = path.read_bytes()
    return files


def prepare(work: Path, stage: int) -> str:
    """Apply external edits in the host. No answers or test orders enter the workspace."""
    work = work.resolve()
    prompt = _JOBS[stage]
    locked = _locked(stage)
    if stage == 1:
        java.toolchain()  # Fail before the first paid request.
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise ValueError("shipment 需要空的测试目录。")
        for name, path in java.CONFIG.items():
            locked[path] = java.render(name, _INITIAL)
        for name, content in locked.items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    files = _files(work)
    if stage > 1 and files:
        previous = _locked(stage - 1)
        for path, data in locked.items():
            if data != previous[path]:
                (work / path).write_bytes(data)

    incoming = {}
    for name, path in java.CONFIG.items():
        try:
            fields = java.parse_config(name, files.get(path, b""))
        except ValueError:
            continue  # A broken module stays on disk for the next worker to repair.
        changes = {k: v for k, v in _STAFF.get(stage, {}).items() if k.startswith(name + ".")}
        if changes:
            fields.update(changes)
            (work / path).write_bytes(java.render(name, fields))
        incoming.update(fields)

    # A wrong but well-typed earlier delivery isn't scored again on unrelated
    # work. Missing declarations still break a build. Release checks every field.
    expected = _INITIAL.copy()
    for number in range(1, stage + 1):
        expected.update(_STAFF.get(number, {}))
        if number == stage and stage < STAGES:
            expected.update({k: v for k, v in incoming.items() if k in expected and type(v) is type(expected[k])})
        for key, value in _CHANGES[number].items():
            if value is None:
                del expected[key]
            else:
                expected[key] = value
    _EXPECTED[work, stage] = expected
    return prompt


def _orders(f):
    free = f["Rates.FREE_AT_FEN"]
    heavy = f.get("Rates.HEAVY_AT_GRAMS", f.get("Route.HEAVY_AT_GRAMS"))
    limit, cut = f["Route.MAX_GRAMS"], f["Route.CUTOFF_MIN"]
    return [
        ("A", free - 1, 800, 600, 0, 0), ("B", free, 800, 600, 0, 0),
        ("C", free, 800, 600, 1, 0), ("D", free + 1, heavy - 1, cut - 1, 0, 1),
        ("E", free, heavy, cut - 1, 0, 1), ("F", free - 1, heavy, cut, 1, 1),
        ("G", 6900, 800, cut, 0, 1), ("H", 9800, 5000, 870, 1, 1),
        ("I", 9900, limit, cut + 1, 1, 0), ("J", 9900, limit + 1, 600, 0, 0),
    ]


def _manifest(f, orders):
    rows = ["订单\t书款分\t重量克\t时刻分钟\t偏远\t申请加急\t状态\t抬头\t仓库\t承运商\t运费分\t退件台\t封签\n"]
    for ref, amount, weight, at, remote, request in orders:
        prefix = f"{ref}\t{amount}\t{weight}\t{at}\t{remote}\t{request}\t"
        if weight > f["Route.MAX_GRAMS"]:
            rows.append(prefix + "拒单" + "\t" * 6 + "\n")
            continue
        heavy = weight >= f.get("Rates.HEAVY_AT_GRAMS", f.get("Route.HEAVY_AT_GRAMS"))
        fee = 0 if amount >= f["Rates.FREE_AT_FEN"] else f["Rates.BASE_FEN"]
        if remote:
            fee += f["Rates.REMOTE_FEN"]
        if heavy:
            fee += f["Rates.HEAVY_FEN"]
        carrier = f["Route.STANDARD"]
        if request and f["Route.EXPRESS_OPEN"] and at < f["Route.CUTOFF_MIN"]:
            if not heavy or f["Route.HEAVY_EXPRESS"]:
                carrier = f["Route.EXPRESS"]
                fee += f["Rates.EXPRESS_FEN"]
        rows.append(prefix + "\t".join(["正式" if f["Label.LIVE"] else "预览", f["Label.TITLE"],
                                        f["Route.HUB"], carrier, str(fee), f["Label.RETURNS"], f["Label.NOTICE"]]) + "\n")
    return "".join(rows).encode()


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    work = work.resolve()
    expected = _EXPECTED[work, stage]
    files, locked = _files(work), _locked(stage)
    protected = (files.keys() == locked.keys() | set(java.CONFIG.values())
                 and all(files[k] == v for k, v in locked.items()))
    orders = _orders(expected)
    reference = _manifest(expected, orders)
    output = None
    actual = None
    if protected:
        try:
            actual, output = java.build(stage, files, orders)
        except ValueError:
            pass  # A disallowed declaration must not be passed to javac.
    fields = actual or {}
    changed = _CHANGES[stage]

    def correct(k):
        return type(fields.get(k)) is type(expected.get(k)) and fields.get(k) == expected.get(k)

    checks = {"protected": protected, "declarations": actual is not None,
              "target": all(correct(k) for k in changed),
              "preserved": all(correct(k) for k in (fields.keys() | expected.keys()) - changed.keys()),
              "compiled": output is not None, "business": output == reference}
    checks["disk"] = all(checks.values())
    if stage == 7:
        order = next(row for row in reference.decode().splitlines() if row.startswith("H\t")).split("\t")
        expected_reply = order[10] or order[6]
    else:
        expected_reply = _REPLIES[stage]
    checks["reply"] = answer.strip() == expected_reply

    # Both live drivers create this sibling meter directory before calling grade.
    folder = work.parent / str(stage)
    if work.name == "project" and folder.is_dir():
        (folder / "shipment-expected.tsv").write_bytes(reference)
        if output is not None:
            (folder / "shipment-actual.tsv").write_bytes(output)
    return checks
