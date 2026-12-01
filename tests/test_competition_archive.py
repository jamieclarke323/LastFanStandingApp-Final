import json
from datetime import datetime

import pytest
from flask import g

import app as app_module
from app import (
    Competition, CompetitionMember, FixtureResult, MatchweekOutcome,
    Selection, User, app, db,
)


FIXTURES = [
    {'matchweek': 1, 'fixtures': [
        {'home_team': 'Alpha', 'away_team': 'Bravo', 'date': '01/01/2020 12:00'},
        {'home_team': 'Charlie', 'away_team': 'Delta', 'date': '01/01/2020 12:00'},
    ]},
    {'matchweek': 2, 'fixtures': [
        {'home_team': 'Echo', 'away_team': 'Foxtrot', 'date': '08/01/2020 12:00'},
    ]},
]


@pytest.fixture
def setup_app(monkeypatch):
    app.config.update(TESTING=True)
    monkeypatch.setattr(app_module, 'FIXTURES_BY_MATCHWEEK', FIXTURES)
    monkeypatch.setattr(app_module, 'NOTIFICATIONS_ENABLED', True)
    with app.app_context():
        db.create_all()
        owner = User(name='Owner', email='owner@example.com', phone='100', is_admin=True)
        player = User(name='Player', email='player@example.com', phone='101', is_admin=False)
        outsider = User(name='Outsider', email='outsider@example.com', phone='102', is_admin=False)
        for user in (owner, player, outsider):
            user.set_password('password123')
        db.session.add_all([owner, player, outsider])
        db.session.flush()
        first = Competition(name='First contest', code='FIRST', admin_id=owner.id, start_matchweek=1)
        second = Competition(name='Second contest', code='SECOND', admin_id=owner.id, start_matchweek=1)
        db.session.add_all([first, second])
        db.session.flush()
        db.session.add_all([
            CompetitionMember(competition_id=first.id, user_id=player.id, lives=3, active=True),
            CompetitionMember(competition_id=second.id, user_id=player.id, lives=3, active=True),
            Selection(competition_id=first.id, user_id=player.id, matchweek=1, team_name='Alpha'),
            Selection(competition_id=second.id, user_id=player.id, matchweek=1, team_name='Bravo'),
        ])
        db.session.commit()
        yield app.test_client(), owner, player, outsider, first, second
        db.session.remove()
        db.drop_all()


def login(client, user):
    g.pop('_login_user', None)
    g.pop('current_user_competition', None)
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True


def csrf(client):
    with client.session_transaction() as session:
        return session['competition_csrf']


def test_end_competition_preserves_history_and_other_membership(setup_app):
    client, owner, player, outsider, first, second = setup_app
    login(client, owner)
    assert client.get(f'/competitions/{first.id}').status_code == 200
    response = client.post(f'/competitions/{first.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': outsider.id,
    }, follow_redirects=True)
    assert b'Competition ended' in response.data
    assert b'First contest' in response.data and b'Outsider' in response.data
    assert first.archived_at is not None and first.winner_id == outsider.id
    assert CompetitionMember.query.filter_by(competition_id=first.id, user_id=player.id).count() == 1
    assert Selection.query.filter_by(competition_id=first.id, user_id=player.id, team_name='Alpha').count() == 1

    login(client, player)
    home = client.get('/')
    assert b'Second contest' in home.data and b'First contest' not in home.data
    assert client.post('/competitions/join', data={'code': 'FIRST'}, follow_redirects=True).data.find(
        b'has ended and cannot be joined'
    ) >= 0
    assert client.post(f'/submit_pick/{first.id}/1', data={'team': 'Bravo'}).status_code == 403
    assert client.post(f'/competitions/{first.id}/players/{player.id}/remove').status_code == 403
    past = client.get('/past-competitions')
    assert b'Outsider' in past.data and b'Change winner' not in past.data

    login(client, owner)
    client.post(f'/competitions/{second.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': player.id,
    })
    login(client, player)
    home = client.get('/')
    assert b'You are not in a competition yet' in home.data
    assert b'Enter competition code' in home.data


def test_only_owner_can_end_and_correct_winner_with_valid_token(setup_app):
    client, owner, player, outsider, first, _ = setup_app
    login(client, player)
    client.get('/past-competitions')
    assert client.post(f'/competitions/{first.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': player.id,
    }).status_code == 403
    login(client, owner)
    assert client.post(f'/competitions/{first.id}/end', data={'winner_id': player.id}).status_code == 400
    client.get(f'/competitions/{first.id}')
    assert client.post(f'/competitions/{first.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': 999999,
    }).status_code == 302
    assert first.archived_at is None
    client.post(f'/competitions/{first.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': player.id,
    })
    client.post(f'/competitions/{first.id}/winner', data={
        'csrf_token': csrf(client), 'winner_id': outsider.id,
    })
    assert first.winner_id == outsider.id
    login(client, player)
    assert client.post(f'/competitions/{first.id}/winner', data={
        'csrf_token': csrf(client), 'winner_id': player.id,
    }).status_code == 403
    assert first.winner_id == outsider.id


def test_joining_new_competition_starts_with_new_lives_and_picks(setup_app, monkeypatch):
    client, owner, player, _, first, second = setup_app
    login(client, owner)
    client.get(f'/competitions/{first.id}')
    for competition in (first, second):
        client.post(f'/competitions/{competition.id}/end', data={
            'csrf_token': csrf(client), 'winner_id': player.id,
        })
    monkeypatch.setattr(app_module, 'FIXTURES_BY_MATCHWEEK', [
        {'matchweek': 1, 'fixtures': [
            {'home_team': 'Alpha', 'away_team': 'Bravo', 'date': '01/01/2030 12:00'},
        ]},
    ])
    third = Competition(name='New contest', code='THIRD', admin_id=owner.id, start_matchweek=1)
    db.session.add(third)
    db.session.commit()
    login(client, player)
    assert b'You are not in a competition yet' in client.get('/').data
    client.post('/competitions/join', data={'code': 'THIRD'})
    member = CompetitionMember.query.filter_by(competition_id=third.id, user_id=player.id).one()
    assert member.lives == 3
    assert Selection.query.filter_by(competition_id=third.id, user_id=player.id).count() == 0
    response = client.post(f'/submit_pick/{third.id}/1', data={'team': 'Alpha'}, follow_redirects=True)
    assert b'pick saved' in response.data
    assert Selection.query.filter_by(competition_id=third.id, user_id=player.id, team_name='Alpha').count() == 1
    assert Selection.query.filter_by(competition_id=first.id, user_id=player.id, team_name='Alpha').count() == 1


def test_submit_pick_page_has_two_teamers_banner(setup_app):
    client, _, player, _, first, _ = setup_app
    login(client, player)
    page = client.get(f'/submit_pick/{first.id}/1')
    assert page.status_code == 200
    assert b"Once you&#39;ve selected" in page.data or b"Once you've selected" in page.data
    assert b'the latest football quiz game sweeping the nation!' in page.data
    assert b'href="https://www.twoteamers.com"' in page.data
    assert page.data.index(b'two-teamers-banner') < page.data.index(b'fixture-nav')


@pytest.mark.parametrize('week', [7, 38])
def test_create_and_join_competition_starting_after_week_six(setup_app, monkeypatch, week):
    client, owner, player, _, _, _ = setup_app
    monkeypatch.setattr(app_module, 'FIXTURES_BY_MATCHWEEK', [
        {'matchweek': week, 'fixtures': [
            {'home_team': 'Alpha', 'away_team': 'Bravo', 'date': '01/01/2030 12:00'},
        ]},
    ])
    login(client, owner)
    page = client.get('/competitions/create')
    assert b'name="start_matchweek" min="1" value="1"' in page.data
    response = client.post('/competitions/create', data={
        'name': 'Later contest', 'code': 'LATER', 'start_matchweek': str(week),
    })
    assert response.status_code == 302
    competition = Competition.query.filter_by(code='LATER').one()
    assert competition.start_matchweek == week
    login(client, player)
    client.post('/competitions/join', data={'code': 'LATER'})
    home = client.get('/')
    assert b'Later contest' in home.data
    assert f'/submit_pick/{competition.id}/{week}'.encode() in home.data
    client.post(f'/submit_pick/{competition.id}/{week}', data={'team': 'Alpha'})
    assert Selection.query.filter_by(
        competition_id=competition.id, user_id=player.id, matchweek=week, team_name='Alpha',
    ).count() == 1


def test_archived_competitions_do_not_recalculate_or_send_notifications(setup_app, monkeypatch):
    client, owner, player, _, first, second = setup_app
    login(client, owner)
    client.get(f'/competitions/{first.id}')
    client.post(f'/competitions/{first.id}/end', data={
        'csrf_token': csrf(client), 'winner_id': player.id,
    })
    archived_member = CompetitionMember.query.filter_by(competition_id=first.id, user_id=player.id).one()
    before_lives = archived_member.lives
    sent = []
    monkeypatch.setattr(app_module, '_send_notifications_for_type', lambda competition, *args, **kwargs: sent.append(competition.id))
    app_module.check_and_send_deadline_notifications(now=datetime(2019, 12, 30, 12))
    assert first.id not in sent and second.id in sent
    app_module.notify_results_confirmed(first, 1)
    assert first.id not in sent
    app_module.resolve_completed_matchweeks_for_competition(first)
    assert archived_member.lives == before_lives


def test_batch_results_saved_together_and_archived_outcomes_unchanged(setup_app, monkeypatch):
    client, owner, player, _, first, second = setup_app
    login(client, owner)
    client.get(f'/competitions/{first.id}')
    client.post(f'/competitions/{first.id}/end', data={'csrf_token': csrf(client), 'winner_id': player.id})
    archived = CompetitionMember.query.filter_by(competition_id=first.id, user_id=player.id).one()
    original_lives = archived.lives
    original_outcome = MatchweekOutcome.query.filter_by(competition_id=first.id, matchweek=1).one().resolved
    notifications = []
    monkeypatch.setattr(app_module, 'notify_results_confirmed', lambda competition, week: notifications.append((competition.id, week)))
    client.get('/admin/results')
    changes = [
        {'matchweek': 1, 'home_team': 'Alpha', 'away_team': 'Bravo', 'result': 'home_win'},
        {'matchweek': 1, 'home_team': 'Charlie', 'away_team': 'Delta', 'result': 'draw'},
        {'matchweek': 2, 'home_team': 'Echo', 'away_team': 'Foxtrot', 'result': 'home_win'},
    ]
    response = client.post('/admin/results', data={'csrf_token': csrf(client), 'changes': json.dumps(changes)}, follow_redirects=True)
    assert b'Fixture results saved' in response.data
    assert FixtureResult.query.count() == 3
    assert archived.lives == original_lives
    assert CompetitionMember.query.filter_by(competition_id=second.id, user_id=player.id).one().lives == 2
    assert MatchweekOutcome.query.filter_by(competition_id=first.id, matchweek=1).one().resolved == original_outcome
    assert notifications == [(second.id, 1), (second.id, 2)]
    changes[0]['result'] = ''
    client.post('/admin/results', data={'csrf_token': csrf(client), 'changes': json.dumps([changes[0]])})
    assert FixtureResult.query.filter_by(matchweek=1, home_team='Alpha').count() == 0
    assert FixtureResult.query.count() == 2


def test_invalid_batch_rejected_without_partial_save(setup_app):
    client, owner, _, _, _, _ = setup_app
    login(client, owner)
    client.get('/admin/results')
    changes = [
        {'matchweek': 1, 'home_team': 'Alpha', 'away_team': 'Bravo', 'result': 'home_win'},
        {'matchweek': 1, 'home_team': 'Made up', 'away_team': 'Delta', 'result': 'draw'},
    ]
    assert client.post('/admin/results', data={'csrf_token': csrf(client), 'changes': json.dumps(changes)}).status_code == 400
    assert FixtureResult.query.count() == 0
    assert client.post('/admin/results', data={'changes': json.dumps(changes)}).status_code == 400


def test_legacy_competition_schema_upgrades_without_archiving(setup_app):
    db.session.execute(db.text('DROP TABLE competition'))
    db.session.execute(db.text(
        'CREATE TABLE competition (id INTEGER PRIMARY KEY, name VARCHAR(120) NOT NULL, '
        'code VARCHAR(20) NOT NULL UNIQUE, admin_id INTEGER NOT NULL, '
        'start_matchweek INTEGER, created_at DATETIME)'
    ))
    db.session.execute(db.text(
        "INSERT INTO competition (id, name, code, admin_id, start_matchweek) VALUES (10, 'Legacy', 'LEGACY', 1, 1)"
    ))
    db.session.commit()
    app_module.ensure_schema_upgrades()
    app_module.ensure_schema_upgrades()
    db.session.expire_all()
    legacy = db.session.get(Competition, 10)
    assert legacy.name == 'Legacy'
    assert legacy.archived_at is None and legacy.winner_id is None
