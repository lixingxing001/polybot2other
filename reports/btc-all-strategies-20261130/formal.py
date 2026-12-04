"""Fund the four currently listed fixed-rule Paper wallets and preserve their execution engines."""
import gzip
import json
import sys
from unittest.mock import patch
from archive import Archive, HERE
import replay
from polybot2other.first_strong_execution import FirstStrongExecution
from polybot2other.optimized_fast import FastDecisionJournal

NAMES = {'MAIN': ('主账户', 300), 'MAIN_OPTIMIZED': ('主账户（优化版）', 100),
         'MAIN_OPTIMIZED_FAST': ('主账户（优化极速赚钱版）', 100),
         'MAIN_FIRST_STRONG': ('主账户·每局首个强信号', 0)}


class Strong(FirstStrongExecution, replay.RecordedExecution):
    pass


class AccountReplay(replay.Replay):
    def points(self, *args):
        return self.source.points(*args)


def run(key):
    archive = Archive()
    title, loss = NAMES[key]
    strong = key == 'MAIN_FIRST_STRONG'
    with patch.object(replay, 'RecordedExecution', Strong if strong else replay.RecordedExecution), \
         patch('polybot2other.first_strong_execution.BUDGET', 20.), \
         patch.object(FastDecisionJournal, 'record', lambda *args, **kwargs: None):
        wallet = AccountReplay(archive, 'MAIN' if strong else key, 20., loss, 1., initial_balance=1000.)
        result = wallet.run()
    result.update(key=key, name=title)
    with gzip.open(HERE / f'{key}.json.gz', 'wt') as out:
        json.dump(result, out, separators=(',', ':'))
    print(key, result['frames'], len(result['trades']), result['cash'], flush=True)


if __name__ == '__main__':
    run(sys.argv[1])
