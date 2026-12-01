import csv

import app as app_module


def test_fixture_csv_drives_fixture_list_and_matchweek_kickoffs(monkeypatch):
    with app_module.FIXTURES_CSV_PATH.open(newline='', encoding='utf-8-sig') as file:
        rows = list(csv.DictReader(file))

    fixtures_by_week = app_module.load_fixtures_from_csv()
    monkeypatch.setattr(app_module, 'FIXTURES_BY_MATCHWEEK', fixtures_by_week)
    loaded = {
        fixture['match_number']: (week['matchweek'], fixture)
        for week in fixtures_by_week
        for fixture in week['fixtures']
    }

    assert rows
    assert len(loaded) == len(rows)
    for row in rows:
        week, fixture = loaded[row['Match Number']]
        assert week == int(row['Round Number'])
        assert fixture['date'] == row['Date']
        assert fixture['home_team'] == row['Home Team']
        assert fixture['away_team'] == row['Away Team']
        assert fixture['location'] == row['Location']
        assert 'result' not in fixture

    for week in fixtures_by_week:
        dates = [app_module.parse_uk_kickoff_to_utc(fixture['date']) for fixture in week['fixtures']]
        assert all(date is not None for date in dates)
        assert app_module.get_matchweek_kickoff(week['matchweek']) == min(dates)
