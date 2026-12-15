from personal_agent.runner import limit_notice


def test_limit_notice_tidies_claude_codes_message():
    assert limit_notice("You've hit your session limit · resets 2pm (America/New_York)") == (
        "Usage limit reached. Resets 2pm (America/New_York)."
    )
    assert limit_notice("You've hit your weekly limit") == "Usage limit reached."


def test_ordinary_text_is_not_a_limit_notice():
    assert limit_notice("I added a rate limit to the login route") is None
    assert limit_notice("x" * 300 + " hit your limit") is None
