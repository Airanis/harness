from airanis_harness.app import last_said


def test_last_said_is_the_persons_own_words():
    messages = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [{"type": "text", "text": "I have her consent"}, {"type": "image_url"}]}]
    assert last_said(messages) == "I have her consent"
    assert last_said([{"role": "assistant", "content": "hi"}]) == ""
