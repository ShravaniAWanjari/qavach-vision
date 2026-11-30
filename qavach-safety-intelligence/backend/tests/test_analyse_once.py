"""DEMO: a camera on an uploaded video analyses it once, then plays on without detection until its set-up changes."""
from qavach import camera_runner, config, sources
from qavach.camera_runner import CameraRunner


def runner(source, rules, zones=None):
    r = CameraRunner.__new__(CameraRunner)
    r.camera = dict(id='CAM-1', zones=zones or [], source=source)
    r.rules, r.external = rules, False
    return r


UPLOAD = sources.Source('upload', upload_id='5a3b1e00000c')
RULES = [dict(id='R-22', condition='spill', durationSec=10, updatedAt=1, name='Spill')]


def test_only_uploaded_videos_are_analysed_once():
    assert runner(UPLOAD, RULES)._once_signature()
    assert runner(sources.Source('stream', url='rtsp://cam/1'), RULES)._once_signature() is None


def test_the_same_set_up_is_not_analysed_again_and_a_change_is(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ANALYSED_FILE', tmp_path / 'analysed.json')
    first = runner(UPLOAD, RULES)._once_signature()
    camera_runner._mark_analysed('CAM-1', first)
    assert camera_runner._analysed()['CAM-1'] == runner(UPLOAD, [dict(RULES[0], updatedAt=99, name='Renamed')])._once_signature()
    assert camera_runner._analysed()['CAM-1'] != runner(UPLOAD, [dict(RULES[0], durationSec=5)])._once_signature()      # a rule changed
    assert camera_runner._analysed()['CAM-1'] != runner(UPLOAD, RULES, zones=[dict(id='z', points=[[0, 0]])])._once_signature()


def test_it_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(config, '_ONCE_SET', 'off')
    assert runner(UPLOAD, RULES)._once_signature() is None
