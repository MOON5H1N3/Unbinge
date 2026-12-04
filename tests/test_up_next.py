"""The single Up Next list: picking, variety rules, days, page actions."""
from contextlib import closing
from datetime import timedelta

import app as unbinge
from test_section5_features import _fake_tvdb


def _setup(harness, monkeypatch, genres, pool=(), running=()):
    """pool: names added to the pool and the list, in order. running:
    [(name, days)] active shows, each with episodes left so they run on."""
    _fake_tvdb(monkeypatch, genres)
    monkeypatch.setattr(unbinge, 'tvdb_get_series_profile',
                        lambda i: ({'status': 'ended', 'year': 2020, 'runtime': 40, 'network': ''}, None))
    for name in pool:
        harness.make_show_in_pool(name, [(1, 1)])
        unbinge.add_to_up_next(name)
    ids = {}
    for n, (name, days) in enumerate(running):
        for ep in range(1, 30):
            harness.make_episode(harness.vault / name, name, 1, ep)
        ids[name] = harness.add_show(name, release_days=days)
        with closing(unbinge.get_db()) as conn:
            conn.execute(f"UPDATE {unbinge.TABLE_NAME} SET tvdb_id = ? WHERE id = ?", (n + 1, ids[name]))
            conn.commit()
        genres[f'ID{n + 1}'] = genres.get(name, ['drama'])
    return ids


def _finished(harness, name='Done', days='1'):
    sid = harness.add_show(name, release_days=days, completed_at=unbinge.now_local().isoformat())
    return sid


def _picked(sid):
    return [e['show_name'] for e in unbinge.get_queue_for_show(sid)]


def test_a_third_show_of_one_genre_is_passed_over_and_keeps_its_place(harness, monkeypatch):
    ids = _setup(harness, monkeypatch, {'A': ['crime'], 'B': ['crime'], 'More Crime': ['crime'], 'Laughs': ['comedy']},
                 pool=['More Crime', 'Laughs'], running=[('A', '0'), ('B', '2')])
    assert ids
    sid = _finished(harness)
    unbinge.run_auto_queue()
    assert _picked(sid) == ['Laughs']
    assert 'Skipped More Crime' in unbinge.get_queue_for_show(sid)[0]['note']
    assert [i['show_name'] for i in unbinge.get_up_next()] == ['More Crime', 'Laughs']


def test_top_choice_goes_anyway_when_everything_clashes(harness, monkeypatch):
    _setup(harness, monkeypatch, {'A': ['crime'], 'B': ['crime'], 'One': ['crime'], 'Two': ['crime']},
           pool=['One', 'Two'], running=[('A', '0'), ('B', '2')])
    sid = _finished(harness)
    unbinge.run_auto_queue()
    assert _picked(sid) == ['One']
    assert 'Everything on your list clashes' in unbinge.get_queue_for_show(sid)[0]['note']


def test_too_much_live_action_prefers_animation(harness, monkeypatch):
    _setup(harness, monkeypatch, {'A': ['x'], 'B': ['y'], 'C': ['z'], 'Live': ['q'], 'Toon': ['animation']},
           pool=['Live', 'Toon'], running=[('A', '0'), ('B', '1'), ('C', '2')])
    sid = _finished(harness)
    unbinge.run_auto_queue()
    assert _picked(sid) == ['Toon']


def test_day_goes_where_there_is_least_viewing_time(harness, monkeypatch):
    _setup(harness, monkeypatch, {'New': ['q']}, pool=['New'],
           running=[('A', '0'), ('B', '1'), ('C', '2'), ('D', '3'), ('E', '4'), ('F', '5')])
    sid = _finished(harness, days='0')
    unbinge.run_auto_queue()
    assert unbinge.get_queue_for_show(sid)[0]['release_days'] == '6'


def test_two_endings_never_get_the_same_show_or_day(harness, monkeypatch):
    _setup(harness, monkeypatch, {'First': ['q'], 'Second': ['r']}, pool=['First', 'Second'])
    a, b = _finished(harness, 'End A', '2'), _finished(harness, 'End B', '2')
    unbinge.run_auto_queue()
    assert _picked(a) == ['First'] and _picked(b) == ['Second']
    assert unbinge.get_queue_for_show(a)[0]['release_days'] != unbinge.get_queue_for_show(b)[0]['release_days']


def test_empty_list_asks_once_and_adds_nothing(harness, monkeypatch):
    sent = []
    monkeypatch.setattr(unbinge, 'send_notification', lambda event, message, **kw: sent.append(message))
    sid = _finished(harness)
    assert unbinge.run_auto_queue() == [] and unbinge.run_auto_queue() == []
    assert _picked(sid) == [] and len(sent) == 1


def test_undo_stays_empty_until_asked_and_swap_replaces(harness, client, monkeypatch):
    _setup(harness, monkeypatch, {'First': ['q'], 'Second': ['r']}, pool=['First', 'Second'])
    sid = _finished(harness)
    unbinge.run_auto_queue()
    assert client.post('/api/up-next/assign', json={'show_id': sid, 'name': 'Second'}).status_code == 200
    assert _picked(sid) == ['Second']
    client.post('/api/up-next/undo', json={'show_id': sid})
    unbinge.run_auto_queue()
    assert _picked(sid) == []
    assert client.get('/api/up-next').get_json()['slots'][0]['held']
    client.post('/api/up-next/resume', json={'show_id': sid})
    unbinge.run_auto_queue()
    assert _picked(sid) == ['First']


def test_reorder_remove_and_leaving_the_list_on_start(harness, client, monkeypatch):
    _setup(harness, monkeypatch, {}, pool=['First', 'Second', 'Third'])
    client.post('/api/up-next/move', json={'name': 'Third', 'direction': 'up'})
    assert [i['show_name'] for i in unbinge.get_up_next()] == ['First', 'Third', 'Second']
    client.post('/api/up-next/remove', json={'name': 'First'})
    ok, *_ = unbinge.promote_show_internal('Third', '0', 1)
    assert ok and [i['show_name'] for i in unbinge.get_up_next()] == ['Second']
    assert client.post('/api/up-next/add', json={'name': '../x'}).status_code == 400
    assert client.post('/api/up-next/add', json={'name': 'Missing'}).status_code == 400


def test_old_per_show_queues_move_to_the_list_in_end_order(harness, monkeypatch):
    ids = _setup(harness, monkeypatch, {}, running=[('Later', '0')])
    for name in ('For Later', 'For Done'):
        harness.make_show_in_pool(name, [(1, 1)])
    done = _finished(harness)
    with closing(unbinge.get_db()) as conn:
        for anchor, name in ((ids['Later'], 'For Later'), (done, 'For Done')):
            conn.execute(f"INSERT INTO {unbinge.QUEUE_TABLE} (show_name, trigger_type, trigger_show_id, release_days, "
                         f"episodes_per_drop, created_at) VALUES (?, 'after_show', ?, '0', 1, '2026-01-01')", (name, anchor))
        conn.commit()
    unbinge.set_setting('up_next_import_pending', '1')
    unbinge.import_legacy_queue()
    assert [i['show_name'] for i in unbinge.get_up_next()] == ['For Done', 'For Later']
    assert _picked(done) == ['For Done'] and _picked(ids['Later']) == []   # only the imminent one stays lined up


def test_a_finished_show_hands_over_on_the_nightly_run(harness, monkeypatch):
    _setup(harness, monkeypatch, {}, pool=['Next One'])
    sid = harness.add_show('Ending', release_days='0,1,2,3,4,5,6',
                           completed_at=(unbinge.now_local() - timedelta(days=30)).isoformat())
    for d in (harness.vault / 'Ending', harness.plex / 'Ending'):
        d.mkdir(parents=True, exist_ok=True)
    unbinge.run_drip_job()
    assert harness.get_show(sid) is None
    with closing(unbinge.get_db()) as conn:
        assert [r['show_name'] for r in conn.execute(f"SELECT show_name FROM {unbinge.TABLE_NAME}")] == ['Next One']


def test_pages_and_ideas_load(harness, client, monkeypatch):
    _setup(harness, monkeypatch, {'Idea': ['comedy']})
    harness.make_show_in_pool('Idea', [(1, 1)])
    _finished(harness)
    for url in ('/up-next', '/up-next/ideas'):
        assert client.get(url).status_code == 200
    data = client.get('/api/up-next/ideas').get_json()
    assert [i['name'] for i in data['ideas']] == ['Idea'] and data['gaps'][0]['ideas']
    assert client.get('/api/up-next/ideas?genre=crime').get_json()['ideas'] == []
    client.post('/api/up-next/add', json={'name': 'Idea'})
    assert client.get('/api/up-next/ideas').get_json()['ideas'] == []


def test_a_lopsided_mix_never_overrides_the_genre_rule(harness, monkeypatch):
    _setup(harness, monkeypatch, {'A': ['crime'], 'B': ['crime'], 'C': ['z'], 'More Crime': ['crime'], 'Laughs': ['comedy']},
           pool=['More Crime', 'Laughs'], running=[('A', '0'), ('B', '2'), ('C', '4')])
    sid = _finished(harness)
    unbinge.run_auto_queue()
    assert _picked(sid) == ['Laughs']
