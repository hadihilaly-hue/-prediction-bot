from __future__ import annotations

import pytest

from prediction_bot.teams import (
    _TEAMS,
    _sport_for_series,
    _validate_aliases,
    kalshi_name_ok,
    team_for_code,
    team_for_odds_name,
)


@pytest.mark.parametrize(
    ("sport", "teams"),
    [
        (
            "soccer_usa_mls",
            ("la-galaxy", "los-angeles-fc"),
        ),
        (
            "americanfootball_nfl",
            (
                "miami-dolphins",
                "los-angeles-rams",
                "new-york-jets",
                "new-york-giants",
            ),
        ),
        (
            "americanfootball_ncaaf",
            (
                "miami-oh-redhawks",
                "miami-hurricanes",
                "texas-longhorns",
                "texas-a-m-aggies",
                "texas-tech-red-raiders",
                "ohio-state-buckeyes",
                "ohio-bobcats",
                "south-carolina-gamecocks",
                "usc-trojans",
                "washington-huskies",
                "washington-state-cougars",
                "georgia-bulldogs",
                "georgia-tech-yellow-jackets",
                "georgia-state-panthers",
            ),
        ),
    ],
)
def test_ambiguous_team_aliases_are_exact(sport: str, teams: tuple[str, ...]) -> None:
    for team_id in teams:
        aliases = _TEAMS[sport][team_id]
        series = {
            "soccer_usa_mls": "KXMLSGAME",
            "americanfootball_nfl": "KXNFLGAME",
            "americanfootball_ncaaf": "KXNCAAFGAME",
        }[sport]
        assert len(aliases["kalshi_codes"]) == 1
        assert team_for_code(series, aliases["kalshi_codes"][0]) == team_id
        assert team_for_odds_name(sport, aliases["odds_names"][0]) == team_id
        assert kalshi_name_ok(series, team_id, aliases["kalshi_names"][0])
        assert team_for_code(series, aliases["kalshi_codes"][0].lower()) is None


def test_exact_manual_titles_disambiguate_miami_and_los_angeles() -> None:
    assert team_for_code("KXNFLGAME", "MIA") == "miami-dolphins"
    assert team_for_code("KXNCAAFGAME", "MIA") == "miami-hurricanes"
    assert team_for_code("KXNCAAFGAME", "MOH") == "miami-oh-redhawks"
    assert team_for_code("KXMLSGAME", "LAFC") == "los-angeles-fc"
    assert team_for_code("KXMLSGAME", "LAG") == "la-galaxy"
    assert kalshi_name_ok("KXNCAAFGAME", "miami-hurricanes", "Miami (FL)")
    assert kalshi_name_ok("KXMLSGAME", "los-angeles-fc", "Los Angeles F")
    assert kalshi_name_ok("KXMLSGAME", "la-galaxy", "Los Angeles G")
    assert not kalshi_name_ok("KXMLSGAME", "la-galaxy", "Los Angeles FC")


@pytest.mark.parametrize(
    ("code", "team_id", "title", "odds_name"),
    [
        ("MIA", "miami-hurricanes", "Miami (FL)", "Miami Hurricanes"),
        ("MOH", "miami-oh-redhawks", "Miami (OH)", "Miami (OH) RedHawks"),
        ("USC", "usc-trojans", "USC", "USC Trojans"),
        ("SCAR", "south-carolina-gamecocks", "South Carolina", "South Carolina Gamecocks"),
        ("TXAM", "texas-a-m-aggies", "Texas A&M", "Texas A&M Aggies"),
        ("TEX", "texas-longhorns", "Texas", "Texas Longhorns"),
        ("MISS", "ole-miss-rebels", "Ole Miss", "Ole Miss Rebels"),
        ("PITT", "pittsburgh-panthers", "Pittsburgh", "Pittsburgh Panthers"),
        ("CMU", "central-michigan-chippewas", "Central Michigan", "Central Michigan Chippewas"),
        ("EMU", "eastern-michigan-eagles", "Eastern Michigan", "Eastern Michigan Eagles"),
        ("WMU", "western-michigan-broncos", "Western Michigan", "Western Michigan Broncos"),
        ("NIU", "northern-illinois-huskies", "Northern Illinois", "Northern Illinois Huskies"),
        ("MICH", "michigan-wolverines", "Michigan", "Michigan Wolverines"),
        ("MSU", "michigan-state-spartans", "Michigan St.", "Michigan State Spartans"),
        ("ARIZ", "arizona-wildcats", "Arizona", "Arizona Wildcats"),
    ],
)
def test_live_ncaaf_market_alias_spot_checks(
    code: str, team_id: str, title: str, odds_name: str
) -> None:
    assert team_for_code("KXNCAAFGAME", code) == team_id
    assert team_for_odds_name("americanfootball_ncaaf", odds_name) == team_id
    assert kalshi_name_ok("KXNCAAFGAME", team_id, title)


def test_short_name_without_an_exact_market_pair_fails_closed() -> None:
    # Idaho (IDHO) is a prefix of two Odds API teams (Idaho Vandals, Idaho State Bengals),
    # so it stays unmapped. APP and ALST were earlier examples until they were mapped.
    assert team_for_code("KXNCAAFGAME", "IDHO") is None


def test_completed_pro_league_alias_coverage() -> None:
    assert team_for_code("KXNFLGAME", "LAC") == "los-angeles-chargers"
    for code, team_id in (
        ("SD", "san-diego-padres"),
        ("LAD", "los-angeles-dodgers"),
        ("ATL", "atlanta-braves"),
        ("ATH", "athletics"),
        ("CWS", "chicago-white-sox"),
    ):
        assert team_for_code("KXMLBGAME", code) == team_id
    assert len(_TEAMS["icehockey_nhl"]) == 32
    assert len(_TEAMS["basketball_nba"]) == 30
    assert len(_TEAMS["baseball_mlb"]) == 30
    assert len(_TEAMS["basketball_wnba"]) == 15
    assert team_for_code("KXNBAGAME", "LIO") is None


def test_series_resolution_and_unknown_aliases() -> None:
    assert _sport_for_series("KXNFLGAME-26OCT04KCLV") == "americanfootball_nfl"
    assert _sport_for_series("UNKNOWN") is None
    assert team_for_code("UNKNOWN", "KC") is None
    assert team_for_odds_name("americanfootball_nfl", "los angeles chargers") is None
    assert (
        team_for_odds_name("americanfootball_nfl", "Los Angeles Chargers") == "los-angeles-chargers"
    )


def test_alias_validation_rejects_code_and_name_collisions() -> None:
    duplicate_code = {
        "sport": {
            "team-a": {"kalshi_codes": ["A"], "kalshi_names": [], "odds_names": []},
            "team-b": {"kalshi_codes": ["A"], "kalshi_names": [], "odds_names": []},
        }
    }
    duplicate_name = {
        "sport": {
            "team-a": {"kalshi_codes": [], "kalshi_names": [], "odds_names": ["Name"]},
            "team-b": {"kalshi_codes": [], "kalshi_names": [], "odds_names": ["Name"]},
        }
    }
    with pytest.raises(ValueError, match="Kalshi code"):
        _validate_aliases(duplicate_code)
    with pytest.raises(ValueError, match="Odds name"):
        _validate_aliases(duplicate_name)


def test_2026_11_25_alias_run_additions() -> None:
    """Spot checks from reports/team_aliases/2026-11-25 (verified pairings only)."""
    for series, code, team_id in (
        ("KXNCAAFGAME", "APP", "appalachian-state-mountaineers"),
        ("KXNCAAFGAME", "UTEP", "utep-miners"),
        ("KXNCAAMBGAME", "GONZ", "gonzaga-bulldogs"),
        ("KXNCAAMBGAME", "SJU", "st-john-s-red-storm"),
        ("KXUECLGAME", "HOM", "hearts"),
        ("KXBUNDESLIGAGAME", "PAD", "sc-paderborn"),
    ):
        assert team_for_code(series, code) == team_id


def test_unique_prefix_alias_additions() -> None:
    """Hand-mapped from docs/alias_gaps.md: the Kalshi name is a prefix of exactly one
    Odds API participant name (e.g. Alcorn St. -> Alcorn State Braves)."""
    for series, code, team_id in (
        ("KXNCAAFGAME", "ALCN", "alcorn-state-braves"),
        ("KXNCAAFGAME", "PEAY", "austin-peay-governors"),
        ("KXNCAAFGAME", "FSU", "florida-state-seminoles"),
        ("KXNCAAMBGAME", "ND", "notre-dame-fighting-irish"),
        ("KXUECLGAME", "HAJ", "hajduk-split"),
    ):
        assert team_for_code(series, code) == team_id


def test_2026_11_26_alias_run_additions() -> None:
    """From reports/team_aliases/2026-11-26: both legs paired to one same-day game."""
    for series, code, team_id in (
        ("KXNCAAFGAME", "ULL", "louisiana-ragin-cajuns"),
        ("KXNCAAMBGAME", "KU", "kansas-jayhawks"),
        ("KXNCAAMBGAME", "HOU", "houston-cougars"),
        ("KXNCAAMBGAME", "WICH", "wichita-st-shockers"),
        ("KXNCAAMBGAME", "UNT", "north-texas-mean-green"),
        ("KXNCAAMBGAME", "PRIN", "princeton-tigers"),
    ):
        assert team_for_code(series, code) == team_id


def test_shared_kalshi_code_resolves_by_kalshi_name() -> None:
    # UEL "CEL" is Celtic or NK Celje, "LEV" Leverkusen or Levski Sofia.
    assert team_for_code("KXUELGAME", "CEL", "Celtic") == "celtic"
    assert team_for_code("KXUELGAME", "CEL", "NK Celje") == "nk-celje"
    assert team_for_code("KXUELGAME", "LEV", "Leverkusen") == "bayer-leverkusen"
    assert team_for_code("KXUELGAME", "LEV", "Levski Sofia") == "pfc-levski-sofia"
    # Without a name, or with an unknown one, a shared code fails closed.
    assert team_for_code("KXUELGAME", "CEL") is None
    assert team_for_code("KXUELGAME", "LEV", "Somebody Else") is None
    # Unshared codes ignore the name, and other series are untouched.
    assert team_for_code("KXUELGAME", "OLY") == "olympiakos-piraeus"
    assert team_for_code("KXBUNDESLIGAGAME", "LEV") == "bayer-leverkusen"


def test_alias_validation_rejects_shared_code_with_overlapping_names() -> None:
    overlapping = {
        "sport": {
            "team-a": {"kalshi_codes": ["A"], "kalshi_names": ["Same"], "odds_names": ["A FC"]},
            "team-b": {"kalshi_codes": ["A"], "kalshi_names": ["Same"], "odds_names": ["B FC"]},
        }
    }
    distinct = {
        "sport": {
            "team-a": {"kalshi_codes": ["A"], "kalshi_names": ["Alpha"], "odds_names": ["A FC"]},
            "team-b": {"kalshi_codes": ["A"], "kalshi_names": ["Beta"], "odds_names": ["B FC"]},
        }
    }
    with pytest.raises(ValueError, match="Kalshi code"):
        _validate_aliases(overlapping)
    assert _validate_aliases(distinct) is distinct


def test_leg_outcome_uses_kalshi_name_for_shared_codes() -> None:
    from prediction_bot.clv import leg_outcome

    assert leg_outcome("KXUELGAME-26DEC10CELOLY-CEL", "NK Celje") == "nk-celje"
    assert leg_outcome("KXUELGAME-26DEC10CELOLY-CEL") is None
    assert leg_outcome("KXUELGAME-26DEC10CELOLY-TIE") == "draw"
