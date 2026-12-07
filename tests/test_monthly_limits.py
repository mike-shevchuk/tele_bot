import pandas as pd
from src.monthly_limits import apply_monthly_reset


def _df():
    # same shape as utils.get_reg_users(): indexed by id
    return pd.DataFrame({"id": [1, 2, 3], "use_memory": [0.0, 5.0, 0.0]}).set_index("id")


def test_skip_zero_notifies_only_users_who_used_memory():
    out, notify = apply_monthly_reset(_df(), skip_zero=True)
    assert notify == [2]
    assert (out["use_memory"] == 0).all()


def test_no_skip_notifies_everyone():
    out, notify = apply_monthly_reset(_df(), skip_zero=False)
    assert notify == [1, 2, 3]
    assert (out["use_memory"] == 0).all()


def test_input_frame_is_not_mutated():
    df = _df()
    apply_monthly_reset(df, skip_zero=True)
    assert df["use_memory"].tolist() == [0.0, 5.0, 0.0]
