# -*- coding: utf-8 -*-
"""单文件、单判据的左右移评估（上线口径：真跑 analyze_file）。

用法：
    python tools/eval_lane_one.py data/mixed-20261203-182515/seg_01.00.bin xbase 1.0 2.6
    python tools/eval_lane_one.py data/mixed-20261203-182515/seg_01.00.bin ml 1.0 2.6
    python tools/eval_lane_one.py ... xbase 1.0 2.6 --flip
    python tools/eval_lane_one.py ... xbase 1.0 2.6 --exclude -45,-15

需要同目录下有 <name>.labels.jsonl 真值。
"""
import os, sys, json, argparse
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
sys.path.insert(0, os.path.join(ROOT, 'radar-pointcloud'))

import numpy as np
from radar_actions import ActionRecognizer, analyze_file
from radar_dsp import PointCloudProcessor
from compare_lane_models import evaluate, labels_of
import lane_model as lm


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('file')
    ap.add_argument('crit', choices=['xbase', 'ml', 'delta', 'drift'])
    ap.add_argument('lo', type=float)
    ap.add_argument('hi', type=float)
    ap.add_argument('--flip', action='store_true', help='左右镜像')
    ap.add_argument('--exclude', default=None, help='排除扇区 lo,hi（度）')
    ap.add_argument('--top-k', type=int, default=1)
    ap.add_argument('--min-pts', type=int, default=1)
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    path = args.file if os.path.isabs(args.file) else os.path.join(ROOT, args.file)
    model = os.path.join(ROOT, 'radar-pointcloud', 'models', 'lane_mlp.json')
    kw = {}
    if args.crit == 'ml':
        m = lm.LaneModel.from_file(model)
        kw = dict(lane_model=model, ml_thr=m.thr, ml_release=m.release)

    excl = None
    if args.exclude:
        a, b = args.exclude.split(',')
        excl = (float(a), float(b))

    rec = ActionRecognizer(band=(args.lo, args.hi), crit=args.crit,
                           top_k=args.top_k, min_pts=args.min_pts, **kw)
    proc = PointCloudProcessor(cfar_scale=2.6, min_snr=7.0, min_range=0.681, exclude_az=excl)
    recs, _ = analyze_file(path, processor=proc, recognizer=rec, board='1t2r')
    evs = []
    for r in recs:
        for e in r['events']:
            if e['name'] not in ('LANE_LEFT', 'LANE_RIGHT'):
                continue
            lab = 'LEFT' if e['name'] == 'LANE_LEFT' else 'RIGHT'
            if args.flip:
                lab = 'RIGHT' if lab == 'LEFT' else 'LEFT'
            evs.append((float(r['t']), lab))
    span = float(recs[-1]['t']) if recs else 0.0
    labs = labels_of(path)
    res = evaluate(evs, labs, span)
    n = res['hit']['LEFT'] + res['hit']['RIGHT']
    m = res['tot']['LEFT'] + res['tot']['RIGHT']
    lat = float(np.median(res['lat'])) if res['lat'] else None
    out = {
        'file': os.path.relpath(path, ROOT).replace('\\', '/'),
        'crit': args.crit, 'band': [args.lo, args.hi], 'flip': bool(args.flip),
        'exclude': list(excl) if excl else None,
        'hit': n, 'total': m, 'acc': round(100.0 * n / max(m, 1), 1),
        'left': [res['hit']['LEFT'], res['tot']['LEFT']],
        'right': [res['hit']['RIGHT'], res['tot']['RIGHT']],
        'latency_s': round(lat, 2) if lat is not None else None,
        'fp': res['fp'], 'fp_per_min': round(res['fp_per_min'], 1),
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print('%-42s %-6s band=%s flip=%d %2d/%-2d=%5.1f%% L %d/%d R %d/%d lat=%s fp=%.1f/min'
              % (out['file'], args.crit, out['band'], int(out['flip']), n, m, out['acc'],
                 out['left'][0], out['left'][1], out['right'][0], out['right'][1],
                 out['latency_s'], out['fp_per_min']))


if __name__ == '__main__':
    main()
