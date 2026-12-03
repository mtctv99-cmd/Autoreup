from pathlib import Path
from unittest.mock import Mock

import psutil

from sever.control import process_manager as module


class FakeProcess:
    def __init__(self,pid,cwd):
        self.pid=pid
        self.info={"pid":pid,"cwd":str(cwd),"cmdline":["python","-m","sever.runtime","worker","recovery"]}
        self.terminate=Mock()
        self.kill=Mock()
        self.wait=Mock()
        self.environ=Mock(return_value={"SEVER_SESSION_TAG":module.SEVER_SESSION_TAG})
    def status(self): return psutil.STATUS_RUNNING
    def create_time(self): return self.pid
    def is_running(self): return False


def test_identical_workers_other_checkout_never_count_or_stop(tmp_path,monkeypatch):
    own=tmp_path/"own"; own.mkdir()
    other=tmp_path/"other";other.mkdir()
    monkeypatch.chdir(own)
    mine=FakeProcess(11001,own)
    foreign=FakeProcess(11002,other)
    monkeypatch.setattr(module.psutil,"process_iter",lambda attrs: iter([foreign,mine]))
    manager=module.ProcessWorkerManager()
    assert manager._external_worker_processes("recovery")==[mine]
    monkeypatch.setattr(module.os,"getpgid",lambda pid:999,raising=False)
    killpg=Mock()
    monkeypatch.setattr(module.os,"killpg",killpg,raising=False)
    assert manager._stop_external_worker("recovery") is True
    mine.terminate.assert_called_once()
    foreign.terminate.assert_not_called()
    killpg.assert_not_called()
    foreign.environ.assert_not_called()


def test_orphan_adoption_filters_checkout_before_environment(tmp_path,monkeypatch):
    mine=FakeProcess(11001,tmp_path)
    foreign=FakeProcess(11002,tmp_path/"other")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module.psutil,"process_iter",lambda attrs:iter([foreign,mine]))
    monkeypatch.setattr(module.time,"sleep",lambda _:None)
    monkeypatch.setattr(module.os,"getpgid",lambda pid:pid,raising=False)
    killpg=Mock()
    monkeypatch.setattr(module.os,"killpg",killpg,raising=False)
    assert module.adopt_orphan_workers()==1
    killpg.assert_called_once_with(mine.pid,module.signal.SIGTERM)
    foreign.environ.assert_not_called()
    foreign.terminate.assert_not_called()
    foreign.kill.assert_not_called()


def test_unreadable_cwd_is_not_proof_of_ownership(tmp_path):
    proc=FakeProcess(11001,tmp_path)
    proc.info.pop("cwd")
    proc.cwd=Mock(side_effect=psutil.AccessDenied(proc.pid))
    assert not module._same_project_process(proc,str(tmp_path))


def test_spawn_environment_labels_exact_checkout(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager=module.ProcessWorkerManager()
    assert manager._build_env()["SEVER_PROJECT_ROOT"]==str(tmp_path.resolve())
