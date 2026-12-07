"""Native prompt generations are shared by hook processes and never block a prompt."""

from omnigent.native.auto_retry import admit_prompt, get_snapshot, observe_turn


def test_each_prompt_starts_the_next_native_generation(tmp_path):
    first = admit_prompt(tmp_path, "child", turn_id="first-turn")
    second = admit_prompt(tmp_path, "child")
    assert (first.turn_id, first.native_generation) == ("first-turn", 1)
    assert second.native_generation == 2 and second.turn_id.startswith("native_prompt_")
    snapshot = get_snapshot(tmp_path, "child")
    assert (snapshot.turn_id, snapshot.generation, snapshot.idle) == (second.turn_id, 2, False)


def test_a_prompt_for_another_session_restarts_the_generation(tmp_path):
    admit_prompt(tmp_path, "child", turn_id="turn")
    other = admit_prompt(tmp_path, "other", turn_id="other-turn")
    assert other.native_generation == 1
    assert get_snapshot(tmp_path, "child").generation == 0


def test_terminal_marks_its_own_turn_idle(tmp_path):
    admit_prompt(tmp_path, "child", turn_id="turn")
    snapshot = observe_turn(tmp_path, "child", "turn", idle=True)
    assert snapshot.turn_id == "turn" and snapshot.idle is True and snapshot.generation == 1


def test_late_terminal_cannot_make_a_new_native_turn_idle(tmp_path):
    observe_turn(tmp_path, "child", "failed-turn", idle=True)
    admit_prompt(tmp_path, "child", turn_id="human-turn")
    observe_turn(tmp_path, "child", "failed-turn", idle=True)
    snapshot = get_snapshot(tmp_path, "child")
    assert snapshot.turn_id == "human-turn" and snapshot.idle is False
