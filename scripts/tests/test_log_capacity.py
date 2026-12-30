import importlib.util
import json
from pathlib import Path
import unittest
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]/'log_capacity'

def load(name):
    spec=importlib.util.spec_from_file_location('capacity_'+name,ROOT/(name+'.py'))
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

runner=load('run')
emitter=load('emitter')

class CapacityAccountingTests(unittest.TestCase):
    def test_pagination_inclusive_boundary_and_tied_timestamps(self):
        source=[dict(timestamp=str(t),line=str(i)) for i,t in enumerate([1,2,2,3,4,5,7])]
        def fetch(start,end,limit):
            return [x for x in source if start<=int(x['timestamp'])<=end][:limit]
        self.assertEqual(runner.split_query(fetch,0,8,limit=4),source)

    def test_single_timestamp_limit_cannot_certify_completeness(self):
        with self.assertRaises(ValueError):
            runner.split_query(lambda *_:[dict(timestamp='1')]*4,1,2,limit=4)

    def test_duplicate_missing_changed_records_fail(self):
        expected=[dict(event_id='a',line='event_id=a body=x')]
        row=dict(line=expected[0]['line'])
        self.assertFalse(runner.account(expected,[row,row])['pass'])
        self.assertFalse(runner.account(expected,[])['pass'])
        self.assertFalse(runner.account(expected,[dict(line='event_id=a body=y')])['pass'])

    def test_count_overshoot_cannot_hide_missing_unique_input(self):
        with tempfile.TemporaryDirectory() as folder:
            exp=runner.Capacity.__new__(runner.Capacity)
            exp.out=Path(folder)
            exp.ledger=exp.out/'ledger'
            exp.ledger.mkdir()
            exp.started_ns=0
            exp.check_abort=lambda:None
            exp.phase_count=lambda _:3
            inputs=[dict(event_id='a',line='event_id=a body=x'),
                    dict(event_id='b',line='event_id=b body=x')]
            runner.write_gzip(exp.ledger/'backend-phase.jsonl.gz',inputs)
            exp.log_query=lambda *args,**kwargs:[dict(timestamp='1',line='event_id=a body=x')]
            with patch.object(runner.time,'monotonic',side_effect=[0,0,.1,.1]), patch.object(runner.time,'sleep'):
                result=exp.recover(['phase'],2,max_wait=.05)
            self.assertFalse(result['complete'])
            exact=json.loads((exp.out/'recovery-phase-exact.json').read_text())
            self.assertEqual(exact['missing_ids'],['b'])

    def test_fixed_size_text_json_and_unique_ledger_keys(self):
        for fmt in ('text','json'):
            keys=[]
            for seq in range(2):
                key,line=emitter.make_line('run','backend','load-200',seq,1798557756000000000,fmt,1024)
                self.assertEqual(len(line.encode()),1024)
                self.assertEqual(runner.b.event_id(line),key)
                keys.append(key)
                if fmt=='json':
                    self.assertEqual(json.loads(line)['phase'],'load-200')
            self.assertEqual(len(set(keys)),2)

if __name__=='__main__':
    unittest.main()
