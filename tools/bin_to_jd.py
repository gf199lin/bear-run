# -*- coding: utf-8 -*-
r"""segment_capture 的 bin + labels.jsonl → 1T2R 跳蹲训练用的 frames.npz。

为什么要这一步
--------------
`tools/train_jumpduck_1t2r.py` 只吃
`data/jumpduck_battery/<会话>/frames.npz`（z=(N,2,64,8) complex64 + label）。

2026-12-03 起左右移的采集改成 `segment_capture`（bin + labels.jsonl），
为了「今天采一次、后面不用再采」，跳蹲也一起采进同一份 bin。
两者同源：bin 解析出的 `pair[0] / pair[1]` 就是 (64,8) complex64，
拼起来正好是 frames.npz 要的 z。所以不需要为跳蹲再单独跑 vguide。

标签映射
--------
- JUMP → 'jump'，DUCK → 'duck'（训练只取这两类）
- LEFT → 'left'，RIGHT → 'right'（保留，训练时会被 np.isin 过滤掉）
- 段间（准备/停/静息）→ 'idle'

用法
----
    python tools/bin_to_jd.py --dir data/mixed-20261203-1900 \
        --out data/jumpduck_battery/alt-1203

只读 bin，只写 `<out>/frames.npz`。
"""
import argparse
import glob
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, os.path.join(ROOT, 'radar-pointcloud'))

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='gbk', errors='replace')

import numpy as np  # noqa: E402
import radar_source as rs  # noqa: E402

rs.sniff_board_from_file = lambda path, scan=262144: '1t2r'

ACT_MAP = {'LEFT': 'left', 'RIGHT': 'right', 'JUMP': 'jump', 'DUCK': 'duck'}


def load_bin(path, board='1t2r'):
    fp = rs.frame_period(board)
    parser, asm = rs.make_protocol(board)
    zs, ts = [], []
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            for rf in parser.feed(chunk):
                pair = asm.push(rf)
                if pair is None:
                    continue
                zs.append(np.stack([np.asarray(pair[0]), np.asarray(pair[1])], 0))
                ts.append(asm.frames * fp)
    if not zs:
        return None, None
    return np.stack(zs, 0).astype(np.complex64), np.asarray(ts, float)


def load_segments(labels_path):
    segs = []
    with io.open(labels_path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            o = json.loads(line)
            if '_meta' in o:
                continue
            act = o.get('action')
            if act not in ACT_MAP:
                continue
            f0, f1 = int(o['frame_start']), int(o['frame_end'])
            if f1 > f0:
                segs.append((f0, f1, ACT_MAP[act], act))
    segs.sort()
    return segs


def frame_labels(n, segs):
    lab = ['idle'] * n
    for f0, f1, name, _ in segs:
        for i in range(max(0, f0), min(n, f1)):
            lab[i] = name
    return np.asarray(lab)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description='bin + labels.jsonl -> 1T2R 跳蹲训练用 frames.npz')
    ap.add_argument('--dir', required=True,
                    help='segment_capture 的输出目录（含 seg_*.bin + .labels.jsonl）')
    ap.add_argument('--out', default=None,
                    help='会话输出目录；默认 <dir>/jd_session')
    ap.add_argument('--board', default='1t2r')
    a = ap.parse_args(argv)

    bins = sorted(glob.glob(os.path.join(a.dir, '*.bin')))
    if not bins:
        print('目录里没有 .bin：%s' % a.dir)
        return 1
    if len(bins) > 1:
        print('发现 %d 个 .bin。这个转换器只处理单文件会话（一次采集一个文件）。'
              % len(bins))
        for p in bins:
            print('  %s' % p)
        return 2
    bin_path = bins[0]
    labels_path = os.path.splitext(bin_path)[0] + '.labels.jsonl'
    if not os.path.isfile(labels_path):
        print('缺少同名 labels：%s' % labels_path)
        return 3

    print('读 %s' % os.path.relpath(bin_path, ROOT))
    z, t = load_bin(bin_path, a.board)
    if z is None:
        print('没有解析出任何帧')
        return 4
    if z.shape[1:] != (2, 64, 8):
        print('z 形状是 %s，不是 1T2R 的 (N,2,64,8)。检查 --board。' % (z.shape,))
        return 5

    segs = load_segments(labels_path)
    lab = frame_labels(len(t), segs)
    uniq, cnt = np.unique(lab, return_counts=True)
    dist = dict(zip(uniq.tolist(), cnt.tolist()))

    print('帧 %d  label 分布 %s' % (len(t), dist))
    n_jump = int((lab == 'jump').sum())
    n_duck = int((lab == 'duck').sum())
    print('跳 %d 帧（%.1f s）  蹲 %d 帧（%.1f s）  段 %d'
          % (n_jump, n_jump * 0.1295, n_duck, n_duck * 0.1295, len(segs)))
    if n_jump < 20 or n_duck < 20:
        print('!! 跳/蹲帧数太少（<20），训练会不稳。确认采集里带了 jump,duck。')

    out = a.out or os.path.join(a.dir, 'jd_session')
    os.makedirs(out, exist_ok=True)
    op = os.path.join(out, 'frames.npz')
    np.savez_compressed(op, z=z, t=t, label=lab)
    # 给人和给 train_jumpduck.py 的最小说明（1T2R 训练只用 npz）。
    meta = dict(
        created=__import__('time').strftime('%Y-%m-%d %H:%M:%S'),
        source=os.path.relpath(bin_path, ROOT).replace(os.sep, '/'),
        board=a.board, frame_period=0.1295, frames=int(len(t)),
        shape=list(z.shape[1:]), label_counts=dist,
        segments=[dict(action=act, name=name, frame_start=f0, frame_end=f1)
                  for f0, f1, name, act in segs],
        note='由 tools/bin_to_jd.py 从 segment_capture 产物转换；'
             'label 逐帧，段间为 idle',
    )
    with io.open(os.path.join(out, 'labels.json'), 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print('\n写出 %s' % os.path.relpath(op, ROOT))
    print('      %s' % os.path.relpath(os.path.join(out, 'labels.json'), ROOT))
    print('可直接训练：python tools/train_jumpduck_1t2r.py --perm 300')
    return 0


if __name__ == '__main__':
    sys.exit(main())
