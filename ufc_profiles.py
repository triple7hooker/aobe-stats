"""
UFC fighter profiles — curated public-record data for AOBE Stats.

Randy's rule (locked Dec 12, 2026): a stats service sells stats, so
every bout carries the tale of the tape a bettor actually uses to
pick a winner — age, size, reach, record, key wins and losses, and
championship history. The paid API-MMA feed carries NONE of that
(it carries the in-fight numbers: strikes, takedowns, control time).
So profiles come from PUBLIC sources — UFC.com athlete pages,
Wikipedia, Tapology — researched by hand for each event, entered
here, and RE-CONFIRMED ON FIGHT DAY before the card is served as
current. No profile data is ever scraped live, guessed, or carried
over unchecked from a previous event.

HOW TO FILL THIS IN (the fight-day research pass):
  PROFILES maps event name (exactly as in app.UFC_EVENT["name"])
  -> fighter display name (exactly as on the card) -> profile dict.
  EVERY field is optional. A field you could not verify from a
  public source is LEFT OUT — the page renders a missing field as
  absent, never as a placeholder, a dash, or a zero. An honest
  partial profile beats a complete invented one.

  Profile fields:
    "age":           int, the fighter's age on fight day.
    "height":        display string as published, e.g. "5' 10\"".
    "weight":        display string as published, e.g. "155 lb".
    "reach":         display string as published, e.g. "74\"".
    "record":        {"wins": int, "losses": int,
                      "draws": int (optional),
                      "nc": int (optional, no-contests),
                      "ko_wins": int (optional),
                      "sub_wins": int (optional)}
                     Overall professional record; KO/submission win
                     counts only where the source states them.
    "key_wins":      [{"opponent": name, "method": "KO/TKO" (opt.)}]
                     The wins a bettor weighs: champions, ranked
                     names, title fights. Method only when the
                     source states it — never invented.
    "key_losses":    same shape as "key_wins".
    "past_titles":   [{"promotion": "UFC", "division": "Lightweight"}]
                     Renders "Former UFC Lightweight Champion".
    "current_title": {"promotion": "UFC", "division": "Heavyweight"}
                     or None/absent. Renders "Reigning UFC
                     Heavyweight Champion".

The UFC 335 entries below are the demonstration set: real facts
from the public record for fighters on tonight's card, each value
included only where it is well established (a fighter whose exact
record could not be stated with confidence carries no record line
at all). They are re-confirmed on fight day like any other event.
"""

PROFILES = {
    "UFC 335: Oliveira vs Lopes": {
        "Charles Oliveira": {
            "age": 36,
            "height": "5' 10\"",
            "weight": "155 lb",
            "reach": "74\"",
            "record": {"wins": 36, "losses": 10, "draws": 0, "nc": 1},
            "key_wins": [
                {"opponent": "Michael Chandler", "method": "KO/TKO"},
                {"opponent": "Dustin Poirier", "method": "Submission"},
                {"opponent": "Justin Gaethje", "method": "Submission"},
                {"opponent": "Beneil Dariush", "method": "KO/TKO"},
                {"opponent": "Mateusz Gamrot", "method": "Submission"},
            ],
            "key_losses": [
                {"opponent": "Ilia Topuria", "method": "KO/TKO"},
                {"opponent": "Islam Makhachev", "method": "Submission"},
                {"opponent": "Arman Tsarukyan", "method": "Decision"},
            ],
            "past_titles": [
                {"promotion": "UFC", "division": "Lightweight"},
            ],
        },
        "Diego Lopes": {
            "age": 31,
            "height": "5' 11\"",
            "weight": "145 lb",
            "key_wins": [
                {"opponent": "Jean Silva", "method": "KO/TKO"},
                {"opponent": "Brian Ortega", "method": "Decision"},
                {"opponent": "Dan Ige", "method": "Decision"},
            ],
            "key_losses": [
                {"opponent": "Alexander Volkanovski",
                 "method": "Decision"},
                {"opponent": "Movsar Evloev", "method": "Decision"},
            ],
        },
        "Alex Pereira": {
            "age": 39,
            "height": "6' 4\"",
            "weight": "205 lb",
            "reach": "79\"",
            "record": {"wins": 13, "losses": 3, "draws": 0},
            "key_wins": [
                {"opponent": "Israel Adesanya", "method": "KO/TKO"},
                {"opponent": "Magomed Ankalaev", "method": "KO/TKO"},
                {"opponent": "Jamahal Hill", "method": "KO/TKO"},
                {"opponent": "Jiri Prochazka", "method": "KO/TKO"},
            ],
            "key_losses": [
                {"opponent": "Magomed Ankalaev", "method": "Decision"},
                {"opponent": "Israel Adesanya", "method": "KO/TKO"},
            ],
            "past_titles": [
                {"promotion": "UFC", "division": "Middleweight"},
            ],
            "current_title": {"promotion": "UFC",
                              "division": "Light Heavyweight"},
        },
        "Sergei Pavlovich": {
            "age": 34,
            "height": "6' 3\"",
            "reach": "84\"",
            "key_wins": [
                {"opponent": "Curtis Blaydes", "method": "KO/TKO"},
            ],
            "key_losses": [
                {"opponent": "Tom Aspinall", "method": "KO/TKO"},
                {"opponent": "Alexander Volkov", "method": "Decision"},
            ],
        },
        "Brandon Moreno": {
            "age": 33,
            "height": "5' 7\"",
            "weight": "125 lb",
            "reach": "70\"",
            "key_wins": [
                {"opponent": "Deiveson Figueiredo",
                 "method": "Submission"},
                {"opponent": "Kai Kara-France", "method": "KO/TKO"},
            ],
            "key_losses": [
                {"opponent": "Alexandre Pantoja", "method": "Decision"},
                {"opponent": "Deiveson Figueiredo",
                 "method": "Decision"},
                {"opponent": "Brandon Royval", "method": "Decision"},
            ],
            "past_titles": [
                {"promotion": "UFC", "division": "Flyweight"},
            ],
        },
        "King Green": {
            "age": 39,
            "height": "5' 10\"",
            "weight": "155 lb",
            "reach": "71\"",
            "key_wins": [
                {"opponent": "Tony Ferguson", "method": "Submission"},
                {"opponent": "Grant Dawson", "method": "KO/TKO"},
                {"opponent": "Jim Miller", "method": "Decision"},
            ],
            "key_losses": [
                {"opponent": "Mauricio Ruffy", "method": "KO/TKO"},
                {"opponent": "Paddy Pimblett", "method": "Submission"},
                {"opponent": "Islam Makhachev", "method": "KO/TKO"},
            ],
        },
        "Jared Gordon": {
            "age": 38,
            "height": "5' 9\"",
            "weight": "155 lb",
            "key_wins": [
                {"opponent": "Mark Madsen", "method": "KO/TKO"},
            ],
            "key_losses": [
                {"opponent": "Paddy Pimblett", "method": "Decision"},
            ],
        },
    },
}


def profile_for(event_name, fighter_name):
    """The curated profile for one fighter at one event, or None.

    Exact display-name match against the card: a profile is only
    ever attached to the man it was researched for.
    """
    return PROFILES.get(event_name, {}).get(fighter_name)
