"""The kinds of personal events the health log knows, and how to ask about them.

This is guidance for the assistant, returned by the event_kinds tool so every
chat that uses the connector asks the same follow-up questions. The log itself
accepts any kind: an unknown one is stored as given and treated like "other".

Add a kind or a field here; no data migration is needed, because details are
stored as given and unknown fields are kept.
"""

from __future__ import annotations

from typing import Any, Dict

# How the assistant should talk to the user when logging.
RULES = [
    "Ask the follow-up questions for the kind together, in one short message. "
    "The user may answer some and skip the rest.",
    "Never guess a field the user didn't give. Leave it out.",
    "Estimates (calories, macros, caffeine mg) go only in details keys that end "
    "in _estimate. Standard drinks are computed by the server from count, "
    "size_oz and abv_percent.",
    "Turn phrases like 'last night' or 'around 7' into exact local times, set "
    "precision ('about' for approximate times), and read the saved times back "
    "in your confirmation.",
    "Send a client_key on every save (any unique string for this entry, such "
    "as kind plus the time you resolved) so a retry never saves twice.",
    "Use status 'open' for something still going on (a symptom episode, travel) "
    "and close it later with update_event (end and status 'done').",
    "A date with no time is saved with precision 'day'. Ask for the time when "
    "it matters for sleep or symptoms.",
]

# Data that belongs in Garmin, not in this log, and the tool that writes it.
GARMIN_OWNED = {
    "weight": "add_weigh_in_with_timestamps (check get_daily_weigh_ins for that day first)",
    "workout the band missed": "create_manual_activity",
    "effort of a Garmin activity": "set_perceived_effort",
    "feel of a Garmin activity": "set_activity_feel",
    "terrain, load and notes on a Garmin activity": "set_activity_description",
    "water": "add_hydration_data",
    "blood pressure": "set_blood_pressure",
}

KINDS: Dict[str, Dict[str, Any]] = {
    "food": {
        "details": ["items (list of {name, amount, unit, how_cooked})", "servings",
                    "where (home, restaurant, ...)", "fullness_1_to_5",
                    "calories_estimate", "protein_g_estimate", "carbs_g_estimate",
                    "fat_g_estimate"],
        "ask": ["What exactly was in it?", "How much (plates, pieces, cups)?",
                "Any sides, sauces or dessert?", "When did you start and finish?",
                "How full were you, 1 to 5?"],
        "time": "start and end",
    },
    "alcohol": {
        "details": ["drink_type (beer, wine, spirit, cocktail)", "brand", "count",
                    "size_oz", "abv_percent", "with_food (true/false)",
                    "water_alongside"],
        "ask": ["What kind and brand?", "How many, and what size?",
                "When was the first and the last drink?",
                "With food or on an empty stomach?", "Any water alongside?"],
        "time": "start = first drink, end = last drink",
    },
    "caffeine": {
        "details": ["source (coffee, tea, soda, energy drink)", "size_oz", "mg_estimate"],
        "ask": ["What, and how big?"],
        "time": "start",
    },
    "substance": {
        "details": ["what (nicotine, cannabis, other)", "form", "amount"],
        "ask": ["What, how much, and when?"],
        "time": "start (and end if over a span)",
    },
    "supplement": {
        "details": ["name", "dose", "form"],
        "ask": ["Name and dose?"],
        "time": "start",
    },
    "medicine": {
        "details": ["name", "dose", "form", "reason (the user's words)"],
        "ask": ["Name, dose, and why?"],
        "time": "start",
    },
    "vaccine": {
        "details": ["name", "dose_number"],
        "ask": ["Which vaccine?"],
        "time": "start",
    },
    "sleep": {
        "details": ["in_bed", "lights_out", "woke", "got_up", "rested_1_to_5",
                    "before_bed (food, drink, screens, stress)"],
        "ask": ["What time was lights out?",
                "Any food, drink or screens in the last 2 hours?",
                "On waking: how rested, 1 to 5?"],
        "time": "start = lights out, end = got up. Garmin dates a night's sleep "
                "by the morning the user wakes.",
    },
    "nap": {
        "details": ["rested_1_to_5"],
        "ask": ["When did it start and end?", "How rested afterwards, 1 to 5?"],
        "time": "start and end",
    },
    "checkin": {
        "details": ["energy_1_to_10", "fatigue_1_to_10", "mood_1_to_10"],
        "ask": ["How's your energy, how tired are you, and how's your mood, each 1 to 10?"],
        "time": "start (one moment). Covers 'I'm extremely tired' without opening an episode.",
    },
    "symptom": {
        "details": ["symptoms (list of names)", "severity_0_to_10", "sick_contacts",
                    "suspected_cause (the user's words)"],
        "ask": ["What are you feeling, and how bad, 0 to 10?", "When did it start?",
                "Did you take your temperature, and how?", "Taken anything for it?",
                "Is anyone at home sick?"],
        "time": "an episode: start at onset, status 'open' until the user says it's "
                "over, then update_event with end and status 'done'. Save each "
                "temperature reading and each daily better/same/worse answer with "
                "log_measurement (metric 'temperature' or 'symptom_severity') and "
                "this event's id.",
    },
    "injury": {
        "details": ["where", "severity_0_to_10", "cause"],
        "ask": ["Where, how bad, since when, and from what?"],
        "time": "an episode, like symptom",
    },
    "environment": {
        "details": ["what (heat, cold, sauna, cold plunge, sun, altitude, smoke, "
                    "noise, stressful event, travel)", "place", "value", "unit",
                    "tz (for travel: the IANA zone while away, e.g. Europe/Rome)"],
        "ask": ["When, and for how long?", "Any number (temperature, altitude)?"],
        "time": "start and end. Travel is an open environment event with details.tz; "
                "times are read in that zone until it is closed.",
    },
    "lab_draw": {
        "details": ["lab", "panels", "fasting_hours", "hard_training_last_48h",
                    "report_drive_file_id", "report_drive_file_name", "report_date"],
        "ask": ["Fasting? How many hours?", "Which panels were ordered?",
                "A hard workout in the last 2 days?"],
        "time": "start = when the blood was drawn. Saved with status 'pending'. When "
                "results arrive: list_open_events to find the draw (ask which one if "
                "there are several), read each value back to the user, save each with "
                "log_measurement (event_id = the draw), then update_event with status "
                "'done' and the report's Drive file id and name. The PDF stays in the "
                "user's personal Google Drive; never store a share link.",
    },
    "other": {
        "details": ["anything useful"],
        "ask": ["Anything that would help later?"],
        "time": "start (and end if over a span)",
    },
}

DAY_FLAGS = (
    "Once a week, ask which days had no alcohol and no symptoms, and save each as "
    "log_measurement metric 'alcohol_free_day' or 'symptom_free_day', value_text "
    "'1', at = that date (precision day). Analysis only treats a day as alcohol-free "
    "when it is marked."
)


def guide() -> Dict[str, Any]:
    return {
        "rules": RULES,
        "kinds": KINDS,
        "kept_in_garmin_not_this_log": GARMIN_OWNED,
        "day_flags": DAY_FLAGS,
    }
