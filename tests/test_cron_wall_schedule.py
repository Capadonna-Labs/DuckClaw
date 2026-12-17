"""Tests unitarios para /crons --timestamp (cron_wall_schedule)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from zoneinfo import ZoneInfo

import pytest

from duckclaw.runtime.scheduling.cron_wall_schedule import (
    CRON_WALL_V1,
    parse_cron_wall_tokens,
    wall_once_expired,
    wall_schedule_should_fire,
)


def test_parse_every_daily() -> None:
    spec, err = parse_cron_wall_tokens(["every", "09:30"])
    assert err is None and spec is not None
    assert spec["v"] == CRON_WALL_V1
    assert spec["kind"] == "every"
    assert spec["every_h"] == 9 and spec["every_mi"] == 30
    assert spec.get("weekdays") == []


def test_parse_every_weekdays_keyword() -> None:
    spec, err = parse_cron_wall_tokens(["every", "14:00", "weekdays"])
    assert err is None and spec is not None
    assert spec["weekdays"] == [0, 1, 2, 3, 4]


def test_parse_every_custom_days() -> None:
    spec, err = parse_cron_wall_tokens(["every", "08:00", "mon", "wed"])
    assert err is None and spec is not None
    assert spec["weekdays"] == [0, 2]


def test_wall_schedule_should_fire_every_matching_minute(monkeypatch: Any) -> None:
    tz = "America/Bogota"
    zi = ZoneInfo(tz)
    # Wednesday 2026-05-13 14:45 local — weekday() == 2
    t = datetime(2026, 5, 13, 14, 45, 0, tzinfo=zi).timestamp()
    spec = {"v": 1, "tz": tz, "kind": "every", "every_h": 14, "every_mi": 45, "weekdays": [2]}
    assert wall_schedule_should_fire(t, spec, 0.0, 45.0)
    assert not wall_schedule_should_fire(t, spec, t, 45.0)  # mismo minuto ya disparado


def test_wall_schedule_fires_a_missed_minute_within_grace() -> None:
    """A poll gap over 60 s skipped the exact minute and the cron never ran (/setups_moc, 17-dic)."""
    zi = ZoneInfo("America/New_York")
    spec = {"v": 1, "tz": "America/New_York", "kind": "every", "every_h": 14, "every_mi": 30, "weekdays": [0, 1, 2, 3]}
    slot = datetime(2026, 12, 17, 14, 30, tzinfo=zi).timestamp()  # Thursday
    yesterday = slot - 86400
    assert not wall_schedule_should_fire(slot - 30, spec, yesterday, 45.0)   # not yet
    assert wall_schedule_should_fire(slot + 75, spec, yesterday, 45.0)       # 14:31:15, missed minute
    assert not wall_schedule_should_fire(slot + 120, spec, slot + 75, 45.0)  # already ran this slot
    assert not wall_schedule_should_fire(slot + 600, spec, yesterday, 45.0)  # grace over
    assert not wall_schedule_should_fire(slot + 86400 + 60, spec, slot, 45.0)  # Friday not listed
    late = {**spec, "every_h": 23, "every_mi": 58, "weekdays": [3]}
    th_2358 = datetime(2026, 12, 17, 23, 58, tzinfo=zi).timestamp()
    assert wall_schedule_should_fire(th_2358 + 180, late, 0.0, 45.0)  # Friday 00:01, Thursday's slot
    once = {"v": 1, "tz": "America/New_York", "kind": "once", "once_y": 2026, "once_mo": 12,
            "once_d": 17, "once_h": 14, "once_mi": 30}
    assert wall_schedule_should_fire(slot + 90, once, 0.0, 45.0)
    assert not wall_once_expired(once, slot + 90)


def test_wall_once_expired_after_slot() -> None:
    tz = "America/Bogota"
    spec = {
        "v": 1,
        "tz": tz,
        "kind": "once",
        "once_y": 2026,
        "once_mo": 5,
        "once_d": 13,
        "once_h": 10,
        "once_mi": 0,
    }
    zi = ZoneInfo(tz)
    assert not wall_once_expired(spec, datetime(2026, 5, 13, 10, 5, 0, tzinfo=zi).timestamp())  # grace
    assert wall_once_expired(spec, datetime(2026, 5, 13, 10, 10, 0, tzinfo=zi).timestamp())


def test_execute_goals_timestamp_every_writes_spec(tmp_path: Path) -> None:
    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import (
        _GOALS_CRON_WALL_KEY,
        execute_goals,
        get_chat_state,
    )

    db_path = str(tmp_path / "ts.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_22_worker_id", "manager", "chat_22_goals", "[]"],
    )
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        out = execute_goals(db, 22, "--timestamp every 15:30 weekdays", tenant_id="default")
    assert "Programación por reloj" in (out or "")
    with DuckClaw(db_path, read_only=True) as db:
        raw = (get_chat_state(db, 22, _GOALS_CRON_WALL_KEY) or "").strip()
        import json

        j = json.loads(raw)[0]  # list of clock schedules (multi-cron)
        assert j.get("kind") == "every" and j.get("id") == "c1"
        assert j.get("weekdays") == [0, 1, 2, 3, 4]


def test_chat_id_from_wall_key() -> None:
    from duckclaw.graphs.on_the_fly_commands import chat_id_from_goals_cron_wall_key

    assert chat_id_from_goals_cron_wall_key("chat_99_goals_cron_wall") == "99"


def test_execute_goals_rm_wall_clears_spec(tmp_path: Path) -> None:
    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import (
        _GOALS_CRON_WALL_KEY,
        execute_goals,
        get_chat_state,
    )

    db_path = str(tmp_path / "rmw.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    wall_json = '{"v":1,"tz":"America/Bogota","kind":"every","every_h":9,"every_mi":0,"weekdays":[]}'
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_33_worker_id", "manager", "chat_33_goals", "[]"],
    )
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?)",
        ["chat_33_goals_cron_wall", wall_json],
    )
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        out = execute_goals(db, 33, "--rm wall", tenant_id="default")
    assert "eliminado" in (out or "").lower()
    with DuckClaw(db_path, read_only=True) as db:
        assert not (get_chat_state(db, 33, _GOALS_CRON_WALL_KEY) or "").strip()


def test_execute_goals_rm_delta_aliases_and_noop(tmp_path: Path) -> None:
    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import (
        _GOALS_DELTA_SECONDS_KEY,
        execute_goals,
        get_chat_state,
    )

    db_path = str(tmp_path / "rmd.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_44_worker_id", "manager", "chat_44_goals", "[]"],
    )
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        assert "intervalo activa" in execute_goals(db, 44, "--rm interval", tenant_id="default")
        execute_goals(db, 44, "--delta 2min", tenant_id="default")
        out_rm = execute_goals(db, 44, "--rm interval", tenant_id="default")
    assert "eliminada" in (out_rm or "").lower() or "eliminado" in (out_rm or "").lower()
    with DuckClaw(db_path, read_only=True) as db:
        assert (get_chat_state(db, 44, _GOALS_DELTA_SECONDS_KEY) or "0").strip() == "0"


def test_execute_goals_rm_unknown_id(tmp_path: Path) -> None:
    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import execute_goals

    db_path = str(tmp_path / "rmu.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_1_worker_id", "manager", "chat_1_goals", "[]"],
    )
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        out = execute_goals(db, 1, "--rm foobar", tenant_id="default")
    assert "desconocido" in (out or "").lower()


def test_execute_goals_timestamp_with_prompt_stores_it(tmp_path: Path) -> None:
    import json

    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import _GOALS_CRON_WALL_KEY, execute_goals, get_chat_state

    db_path = str(tmp_path / "tsp.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute("INSERT INTO agent_config (key, value) VALUES (?, ?)", ["chat_23_worker_id", "data_analyst"])
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        out = execute_goals(db, 23, '--timestamp every 09:00 weekdays --prompt "/weekly_digest"', tenant_id="default")
    assert "Enviará: /weekly_digest" in (out or "")
    with DuckClaw(db_path, read_only=True) as db:
        j = json.loads(get_chat_state(db, 23, _GOALS_CRON_WALL_KEY) or "[{}]")[0]
    assert j.get("prompt") == "/weekly_digest" and j.get("weekdays") == [0, 1, 2, 3, 4]


def test_expand_directive_skill_tenant_scope() -> None:
    import duckdb

    from duckclaw.directive_skills import expand_directive_skill

    con = duckdb.connect()
    con.execute("CREATE SCHEMA IF NOT EXISTS main")
    con.execute(
        "CREATE TABLE main.admin_skills (name TEXT, description TEXT, skill_type TEXT, "
        "tenant_id TEXT, visibility TEXT, owner_email TEXT, active BOOLEAN)"
    )
    con.execute(
        "INSERT INTO main.admin_skills VALUES ('weekly_digest','Resume la semana del equipo','directive','t1','private','a@x',true)"
    )
    msg, rest = expand_directive_skill(con, "/weekly_digest", tenant_id="t1")
    assert msg.startswith("[DIRECTIVA ACTIVA: /weekly_digest]") and rest == ""
    assert expand_directive_skill(con, "/weekly_digest", tenant_id="t2") == ("/weekly_digest", None)
    # Interactive actor: private skills of someone else stay hidden.
    assert expand_directive_skill(con, "/weekly_digest", tenant_id="t1", actor_email="b@x")[1] is None


def test_every_schedule_never_expires() -> None:
    """Recurring specs have no once_* fields; they used to read as expired and got deleted."""
    from duckclaw.runtime.scheduling.cron_wall_schedule import parse_cron_wall_tokens

    spec, _ = parse_cron_wall_tokens(["every", "09:00"])
    assert wall_once_expired(spec, 4_000_000_000.0) is False


def test_multiple_prompt_crons_per_chat(tmp_path: Path) -> None:
    """Several clock crons per chat: each gets an id, --rm removes one, --delta keeps them."""
    import json

    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import _GOALS_CRON_WALL_KEY, execute_goals, get_chat_state

    db_path = str(tmp_path / "multi.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    # Legacy single-spec value (before multi-cron) must survive as c1.
    legacy = {"v": 1, "tz": "America/Bogota", "kind": "every", "every_h": 9, "every_mi": 0,
              "weekdays": [6], "prompt": "/weekly_digest"}
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_24_worker_id", "data_analyst", "chat_24_goals_cron_wall", json.dumps(legacy)],
    )
    con.close()

    def items() -> list:
        with DuckClaw(db_path, read_only=True) as db:
            return json.loads(get_chat_state(db, 24, _GOALS_CRON_WALL_KEY) or "[]")

    with DuckClaw(db_path, read_only=False) as db:
        out = execute_goals(db, 24, '--timestamp once 2099-10-06T15:45 --prompt "Revisa pedidos pendientes"', tenant_id="t")
    assert "cron-id c2" in out
    assert [(i["id"], i["prompt"]) for i in items()] == [("c1", "/weekly_digest"), ("c2", "Revisa pedidos pendientes")]

    with DuckClaw(db_path, read_only=False) as db:
        execute_goals(db, 24, "--delta 4h", tenant_id="t")
    assert [i["id"] for i in items()] == ["c1", "c2"]  # interval review didn't wipe prompt crons

    with DuckClaw(db_path, read_only=False) as db:
        assert "Cron c1 eliminado" in execute_goals(db, 24, "--rm c1", tenant_id="t")
    assert [i["id"] for i in items()] == ["c2"]
    with DuckClaw(db_path, read_only=False) as db:
        listing = execute_goals(db, 24, "", tenant_id="t")
    assert "cron-id: c2" in listing and "Revisa pedidos pendientes" in listing


def test_prompt_clock_cron_keeps_the_interval_prompt(tmp_path: Path) -> None:
    """Adding a --timestamp --prompt cron must not overwrite the --delta meta: it holds the
    interval's own --prompt (an hourly /datos_alternativos), which used to be replaced by
    {"trigger": "goals_wall"}."""
    import json

    import duckdb

    from duckclaw import DuckClaw
    from duckclaw.graphs.on_the_fly_commands import _GOALS_DELTA_META_KEY, execute_goals, get_chat_state

    db_path = str(tmp_path / "keep.duckdb")
    con = duckdb.connect(db_path)
    con.execute(
        "CREATE TABLE agent_config (key VARCHAR PRIMARY KEY, value TEXT, "
        "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    meta = {"trigger": "goals_cli", "prompt": "/datos_alternativos"}
    con.execute(
        "INSERT INTO agent_config (key, value) VALUES (?, ?), (?, ?)",
        ["chat_25_worker_id", "data_analyst", f"chat_25_{_GOALS_DELTA_META_KEY}", json.dumps(meta)],
    )
    con.close()

    with DuckClaw(db_path, read_only=False) as db:
        execute_goals(db, 25, '--timestamp every 16:50 weekdays --prompt "/setups"', tenant_id="default")
    with DuckClaw(db_path, read_only=True) as db:
        assert json.loads(get_chat_state(db, 25, _GOALS_DELTA_META_KEY) or "{}") == meta
