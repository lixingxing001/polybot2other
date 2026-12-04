"""Cross-check the rebuilt exchange book at matching times against the prior independently frozen projection."""
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
from october import CACHE,SOURCE,HERE


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def verify():
    pairs={}
    for file in sorted(CACHE.glob('2026-10-*.gz')):
        for ln in gzip.open(file,'rt'):
            slug,t,up,down=json.loads(ln)
            if t%5000==0:
                pairs[slug,t]=(up,down)
    records=Counter()
    discrepancy=[]
    for ln in gzip.open(SOURCE/'direction-input.jsonl.gz','rt'):
        row=json.loads(ln)
        if row[0]!='q':
            continue
        _,slug,t,*rest=row
        pair=pairs.get((slug,t))
        records['archived_pair_frames']+=1
        if not pair or not all(pair):
            records['absent']+=1
            continue
        for old,new in zip(rest[-1],pair):
            same=old==new[:8]
            records['matched_sides' if same else 'discrepant_sides']+=1
            if not same and len(discrepancy)<2:
                discrepancy.append((slug,t,old,new[:8]))
    assert records['archived_pair_frames']>0 and records['matched_sides']==2*records['archived_pair_frames'],(records,discrepancy)
    manifest=json.loads((HERE.parent/'twap-r2/validation/october-full-source-manifest.json').read_bytes())
    source_files={}
    for key,hour in manifest.items():
        folder=SOURCE/key[:10]/key[11:13]
        for filename in ('official.json','oracle.csv.gz'):
            assert digest(folder/filename)==hour['files'][filename]
        source_files[folder.parent.name+'T'+folder.name]=digest(folder/'received-events.parquet')
    return {'october_L1_overlap':records,'october_reconstructed_parquet_sha256':source_files,
            'october_new_books_sha256':{p.name:digest(p) for p in sorted(CACHE.glob('2026-10-*.gz'))}}


if __name__=='__main__':
    out=verify()
    (HERE/'verification.json').write_text(json.dumps(out,indent=2)+'\n')
    print(out['october_L1_overlap'])
