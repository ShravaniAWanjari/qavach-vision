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
    assert camera_runner._analysed()['CAM-1']['sig'] == runner(UPLOAD, [dict(RULES[0], updatedAt=99, name='Renamed')])._once_signature()
    assert camera_runner._analysed()['CAM-1']['sig'] != runner(UPLOAD, [dict(RULES[0], durationSec=5)])._once_signature()      # a rule changed
    assert camera_runner._analysed()['CAM-1']['sig'] != runner(UPLOAD, RULES, zones=[dict(id='z', points=[[0, 0]])])._once_signature()


def test_it_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(config, '_ONCE_SET', 'off')
    assert runner(UPLOAD, RULES)._once_signature() is None


def test_one_vehicle_split_in_two_tracks_is_boxed_once():
    from qavach.camera_runner import _distinct
    boxes = [(100, 100, 200, 160, 0.85), (105, 102, 198, 158, 0.27), (400, 100, 500, 160, 0.7)]
    assert sorted(b[4] for b in _distinct(boxes)) == [0.7, 0.85]


def test_the_alerts_of_the_one_pass_are_kept_and_an_older_file_still_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ANALYSED_FILE', tmp_path / 'analysed.json')
    camera_runner._mark_analysed('CAM-1', 'abc', [dict(id='EV-1', ruleId='R-22', sample=True)])
    assert camera_runner._analysed()['CAM-1'] == dict(sig='abc', events=[dict(id='EV-1', ruleId='R-22', sample=True)])
    (tmp_path / 'analysed.json').write_text('{"CAM-2": "def"}')                 # saved before alerts were kept
    assert camera_runner._analysed()['CAM-2'] == dict(sig='def', events=[])


def test_an_alert_of_the_one_pass_is_marked_and_kept():
    r = runner(UPLOAD, RULES)
    sent = []
    r.emit, r._once_events = sent.append, []
    r._emit(dict(id='EV-1'))
    assert sent == [dict(id='EV-1', sample=True)] and r._once_events == [dict(id='EV-1', sample=True)]
    r._once_events = None                                                     # a live camera, or one already analysed
    r._emit(dict(id='EV-2'))
    assert sent[-1] == dict(id='EV-2')
