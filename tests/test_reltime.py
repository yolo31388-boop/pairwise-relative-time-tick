import pytest
import web.reltime as mod

CASES = [
    ("rel_global_clock", (1,)),
    ("rel_day_boundary", (1,)),
    ("rel_tz_normalize", (1,)),
    ("rel_throttle_compensate", (1,)),
    ("rel_entry_key", (1,)),
    ("rel_day_group", (1,)),
    ("load_reltime", (1,)),
    ("build_reltime", (1,)),
    ("render_reltime", (1,)),
    ("validate_reltime", (1,)),
    ("metrics_reltime", (1,)),
    ("audit_reltime", (1,)),
    ("fallback_reltime", (1,)),
    ("determinism_reltime", (1,)),
    ("replay_reltime", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
