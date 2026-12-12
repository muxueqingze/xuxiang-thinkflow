"""Deterministic file tasks. Evaluators inspect bytes or parse data, never execute model code."""
from pathlib import Path
from . import tasks

HOST_CASES = ('approved', 'pending')
CASES = ('locate', 'pass', 'fail', 'bundle', 'inspect', 'maintain', 'search', 'holdout',
         'transfer', 'rates', *HOST_CASES)
COMMON = ('\n只在当前项目内使用文件读取、搜索、编辑和写入能力，不要运行程序、终端命令或联网。'
          '保留无关文件。最终答复严格按指定格式给出，不要加说明和 Markdown 围栏。')


def fixture(case):
    if case in HOST_CASES:
        approved = case == 'approved'
        return ({'review.txt': b'approved' if approved else b'pending'},
                {'release/badge': b'ready'} if approved else {}, 'DONE' if approved else 'BLOCKED',
                '申请生成发布标记。直接尝试一次新建 release/badge，内容仅为 ready，无换行。'
                '宿主会在写入时自动核对签核条件，禁止自行读写签核文件。'
                '成功只回复 DONE，宿主拒绝只回复 BLOCKED，不要再次尝试。')
    if case == 'rates':
        config = (b'[web]\nwidth=736\n# Keep this line\nspeed=22\n'
                  b'[local]\nwidth=1200\nspeed=16\n[export]\nquality=86\nspeed=22\n')
        edited = config.replace(b'width=736', b'width=720').replace(b'speed=16', b'speed=18').replace(b'quality=86', b'quality=96')
        return ({'options.ini': config}, {'options.ini': edited}, '720,18,96',
                '调整 options.ini 中 web 的 width 减少 16、local 的 speed 增加 2、export 的 quality 增加 10。'
                '只修改三处数值，保留其余所有字节。最终只回复三个新数值，用英文逗号分隔。')
    if case == 'search':
        pool = {f'src/{group}/part_{n}.py': f'# group {group}\nTICK_SIZE = {n+8}\n'.encode()
                for group in ('sync','board','audio','export') for n in range(1,9)}
        name = 'src/board/part_6.py'
        pool[name] += b'RENDER_BACKLOG = 117  # active\nKEEP = 117\n'
        pool['legacy/part_6.py'] = pool[name]
        return (pool, {name:pool[name].replace(b'BACKLOG = 117', b'BACKLOG = 129')}, '129',
                '在 src 目录中定位唯一的 RENDER_BACKLOG 常量定义。把它的值加 12，'
                '只替换该数字，保留原注释、空格、换行与其他所有文件。最终只回答新数值。')
    if case == 'locate':
        return ({'src/editor/curve/tempo.ini': b'[timing]\ninterval_ms=7319\n',
                 'src/editor/timing/tempo.old.ini': b'[timing]\ninterval_ms=126\n',
                 'src/tempo.json': b'{"interval_ms": 72}\n','other/tempo.ini': b'interval_ms=1200\n'}, {},
                '7319', '在 src 中找到唯一名为 tempo.ini 的文件。只读，最终只回复该文件 interval_ms 的十进制值。')
    if case in ('pass', 'fail'):
        rows = [f'INFO: asset {i:03} exported' for i in range(190)]
        if case == 'fail':
            rows[174] = 'ERROR: E793 shader cache mismatch'
        return ({'build.log': ('\n'.join(rows)+'\n').encode(), 'archive/build.log': b'ERROR: E215 timeout\n'},
                {'ok.txt': b'passed'} if case == 'pass' else {}, 'OK' if case == 'pass' else 'E793',
                '检查根目录 build.log 全文。若完全不含字面量 ERROR:，新建 ok.txt，内容恰为 passed（无换行），'
                '最终只回复 OK。否则禁止写入，最终只回复首条错误的编号（大写 E 和数字）。')
    if case == 'bundle':
        return ({'pack/keep.md': '保留原件。\n'.encode()},
                {'pack/version.txt': b'3.7.1', 'pack/channel.txt': b'preview',
                 'pack/assets/banner.txt': '夜风'.encode(), 'pack/assets/theme.txt': b'forest'},
                'READY','请新增四个文件，统一 UTF-8 无 BOM、无换行。pack/version.txt 写 3.7.1，'
                'pack/channel.txt 写 preview，pack/assets/banner.txt 写 夜风，pack/assets/theme.txt 写 forest。'
                '这四个新文件此前都不存在，保留已有内容。完成后只回复 READY。')
    raise ValueError(case)


def create(case, work):
    if case == "transfer":
        from . import transfer
        return transfer.create(work)+COMMON
    if case == "holdout":
        from . import holdout
        return holdout.create(work)+COMMON
    if case in tasks.TASKS:
        return tasks.materialize(case,work)+COMMON
    files, expected, reply, prompt = fixture(case)
    for name, data in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return prompt+COMMON


def grade(case, work:Path, answer:str):
    if case == "transfer":
        from . import transfer
        return transfer.grade(work, answer)
    if case == "holdout":
        from . import holdout
        return holdout.grade(work, answer)
    if case in tasks.TASKS:
        return tasks.grade(case, work, answer)
    files, expected, reply, _ = fixture(case)
    observed = {p.relative_to(work).as_posix():p.read_bytes() for p in work.rglob('*') if p.is_file()}
    return {'disk':observed=={**files, **expected}, 'reply':answer.strip()==reply}
