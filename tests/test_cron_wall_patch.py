"""Clock-cron list edits are patches applied by the writer, so a stale read cannot undo them (1-dic: the heartbeat's
whole-list write of a list read before /crons --rm c3 brought c3 back and dropped the new c5)."""

import json

import duckdb

from duckclaw.runtime.scheduling.cron_wall_schedule import parse_cron_wall_tokens
from duckclaw.write_handlers.runtime import _apply_patch_cron_wall, patch_wall_json

WALL = json.dumps([{"v": 1, "kind": "every", "every_h": 9, "every_mi": 0, "prompt": p, "id": i} for i, p in (("c1", "/a"), ("c2", "/setups"), ("c3", "/setups_moc"))])


def ids(raw):
    return [i["id"] for i in json.loads(raw)] if raw else []


def test_heartbeat_stamp_after_rm_and_add_keeps_both_edits():
    raw = patch_wall_json(WALL, remove=["c3"])                                   # /crons --rm c3
    raw = patch_wall_json(raw, add=[{"v": 1, "kind": "every", "every_h": 14, "every_mi": 20, "prompt": "/setups_moc", "id": "c5"}])
    raw = patch_wall_json(raw, last_fire={"c2": 123.0, "c3": 456.0})             # heartbeat fired c2 and c3 from its old read
    assert ids(raw) == ["c1", "c2", "c5"]                                         # c3 stays gone, c5 stays
    assert json.loads(raw)[1]["last_fire"] == 123.0


def test_ids_follow_load_wall_items_and_collisions_move():
    raw = patch_wall_json(json.dumps([{"kind": "every"}, {"kind": "every", "id": "c1"}]), add=[{"kind": "once", "id": "c1"}])
    assert ids(raw) == ["c2", "c1", "c3"]   # the id-less item gets the first free id, the added c1 moves on
    assert patch_wall_json(raw, remove=["c1", "c2", "c3"]) == ""


def test_writer_handler_edits_the_stored_value():
    conn = duckdb.connect()
    conn.execute("CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    conn.execute("INSERT INTO agent_config (key, value) VALUES ('chat_x_goals_cron_wall', ?)", [WALL])
    _apply_patch_cron_wall(conn, {"key": "chat_x_goals_cron_wall", "remove": ["c3"], "last_fire": {"c1": 9.0}})
    assert ids(conn.execute("SELECT value FROM agent_config").fetchone()[0]) == ["c1", "c2"]


def test_tz_flag_sets_the_zone_of_the_clock_time():
    spec, err = parse_cron_wall_tokens(["every", "14:20", "lun", "mar", "mié", "jue"], tz="America/New_York")
    assert err is None and spec["tz"] == "America/New_York" and spec["weekdays"] == [0, 1, 2, 3]
    assert "Zona horaria desconocida" in parse_cron_wall_tokens(["every", "14:20"], tz="Nueva_York")[1]
