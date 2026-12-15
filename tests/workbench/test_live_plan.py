import json
from workbench.progress import LivePlan


def test_plan_emits_only_complete_scoped_cards_before_planner_finishes():
    plan = LivePlan("req1")

    def send(text):
        for ch in text:
            plan.observe("response.output_text.delta", ch, lambda value: "secret" not in value)
        return plan.snapshot()

    plan.observe("reasoning", "never", lambda _: True)
    assert send('{"answer_items":[{"item_id":"a","question":"Q')["seq"] == 0
    first = send('} \\"好\\"？","private":"ignored"}')
    assert first["seq"] == 1 and "private" not in json.dumps(first)
    assert first["proposal"]["answer_items"][0]["question"] == 'Q} "好"？'
    second = send('],"question_trees":[{"answer_item_id":"a","root_id":"r","nodes":['
                  '{"id":"r","kind":"SPLIT","question":"根","child_ids":["n","x"]},'
                  '{"id":"n","kind":"LEAF","question":"子","evidence_ids":["e"]}')
    assert [n["id"] for n in second["proposal"]["question_trees"][0]["nodes"]] == ["r","n"]
    done = send(',{"id":"x","question":"secret"}]}],"evidence_needs":[{"id":"e","kind":"METRIC","purpose":"核验"}]}')
    assert "secret" not in json.dumps(done)
    assert done["proposal"]["evidence_needs"][0]["id"] == "e"
    assert done["seq"] == second["seq"] + 1
    assert first["proposal"]["question_trees"] == []
    plan.finish()
    assert plan.snapshot()["finished"] and first["requestId"] == "req1"
