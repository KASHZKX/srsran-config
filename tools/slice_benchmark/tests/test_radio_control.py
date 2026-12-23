import io,json,os,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import redirect_stdout
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from slice_benchmark.radio_control import radio_start,radio_stop,manager_record,manager_alive

class Parameters(unittest.TestCase):
    def test_console_removed_and_simple_commands_parse(self):
        from slice_benchmark.cli import parser
        commands=parser()._subparsers._group_actions[0].choices
        self.assertNotIn('console',commands)
        self.assertEqual(parser().parse_args(['radio']).policy,'A')
        self.assertEqual(parser().parse_args(['trial','B','dl','0.15']).factor,.15)
        for name in ('radio-stop','radio-status','prepare','calibrate'):parser().parse_args([name])

    def test_batch_defaults_and_positionals(self):
        from slice_benchmark.cli import main
        for args,wanted in [(['batch'],('A','ul')),(['batch','B','dl','2'],('B','dl')),
                            (['batch','--policy','S','--direction','ul','--rounds','2'],('S','ul'))]:
            with tempfile.TemporaryDirectory() as tmp:
                config=Path(tmp)/'custom.json'
                config.write_text('{"batch_rounds": 2}')
                with patch.object(sys,'argv',['slice-benchmark','--config',str(config),*args]), \
                     patch('slice_benchmark.workflow.control_directory',return_value=Path(tmp)), \
                     patch('slice_benchmark.batch.run_batch',return_value=True) as run:
                    main()
                    self.assertEqual(run.call_args.args[4:6],wanted)
                    self.assertEqual(run.call_args.args[2]['batch_rounds'],2)

    def test_conflicting_experiment_argument_fails_before_starting_batch(self):
        from slice_benchmark.cli import main
        with patch.object(sys,'argv',['slice-benchmark','batch','A','ul','7']), \
             patch('slice_benchmark.batch.run_batch') as run, patch('sys.stderr',io.StringIO()) as error:
            with self.assertRaises(SystemExit):
                main()
            run.assert_not_called()
            self.assertIn('batch_rounds',error.getvalue())

    def test_owned_background_supervisor_start_status_and_stop(self):
        class FakeRadio:
            def __init__(self,repo,root,control,cfg,debug=False):self.root=Path(root);self.children={};self.run=None
            def acquire(self):pass
            def restart(self,policy):self.run=SimpleNamespace(name='fake-run',state={'pdu':{'embb':'10.60.0.1','urllc':'10.60.128.1'}})
            def close(self):(self.root/'closed').write_text('yes')
        with tempfile.TemporaryDirectory() as tmp,patch('slice_benchmark.radio_control.require_operator'),patch('slice_benchmark.radio_control.Radio',FakeRadio),redirect_stdout(io.StringIO()):
            p=Path(tmp);pid=None
            try:
                radio_start(p,p,{},p,'A')
                record=manager_record(p);pid=record['pid']
                self.assertTrue(manager_alive(record));self.assertEqual(record['phase'],'ready')
                with self.assertRaises(ValueError):radio_start(p,p,{},p,'B')
                radio_stop(p,p,{},p)
                self.assertEqual(manager_record(p)['phase'],'stopped')
                self.assertTrue((p/'closed').exists())
            finally:
                if pid:
                    try:os.waitpid(pid,0)
                    except ChildProcessError:pass

if __name__=='__main__':unittest.main()
