"""dms_migrate.console_map_holds: a delta for a few users reuses the console's own map when it names them all."""
import dms_migrate


def _ids(path, users):
    path.write_text("source_email,target_email,entity_type\n" + "".join(f"{u}@a.x,{u}@b.x,user\n" for u in users))
    return str(path)


def test_a_subset_of_the_console_map_reuses_it(tmp_path):
    _ids(tmp_path / "identities-300u-abc.csv", [f"p{i:03d}" for i in range(300)])
    mine = _ids(tmp_path / "identities-ready-30u-def.csv", [f"p{i:03d}" for i in range(0, 300, 10)])
    shown = "upload data import maps dms-map-identities-300u-abc.csv processed"
    assert dms_migrate.console_map_holds(shown, mine) == 300


def test_a_user_outside_the_console_map_is_not_a_delta(tmp_path):
    _ids(tmp_path / "identities-3u-abc.csv", ["p001", "p002", "p003"])
    mine = _ids(tmp_path / "identities-2u-def.csv", ["p001", "p999"])
    assert dms_migrate.console_map_holds("dms-map-identities-3u-abc.csv", mine) is None


def test_an_unknown_console_map_is_not_a_delta(tmp_path):
    mine = _ids(tmp_path / "identities-2u-def.csv", ["p001"])
    assert dms_migrate.console_map_holds("dms-map-somebody-elses.csv", mine) is None
    assert dms_migrate.console_map_holds("", mine) is None
